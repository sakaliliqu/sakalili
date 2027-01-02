"""YOLO 检测封装。

ultralytics 采用延迟导入: 没装 ultralytics / 没有模型文件时界面照常启动，
只是点击"识别"时给出明确提示，而不是启动直接崩溃。
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
import time
from dataclasses import dataclass

# PyTorch/OpenMP 空闲线程默认自旋等待，5fps 实时识别时多核长时间满载。
# 改成被动等待后实测（同图连续 15 帧）：CPU 由 ~300-430% 降到 ~75%，
# 单帧推理反而略快（~200ms），因此必须写在 import torch 之前。
os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")
os.environ.setdefault("KMP_BLOCKTIME", "0")


class DetectorUnavailable(Exception):
    """缺少 ultralytics 或模型文件不可用。"""


@dataclass
class Detection:
    cls_id: int
    name: str
    conf: float
    xyxy: tuple[float, float, float, float]
    # 分域检测：产出这条结果的区域名与屏幕矩形；display_xyxy 是换算回外层预览
    # 图的坐标（只用于界面画框），默认与 xyxy 相同。
    zone: str | None = None
    region: tuple[int, int, int, int] | None = None
    display_xyxy: tuple[float, float, float, float] | None = None
    cv_star: float | None = None
    cv_name: float | None = None
    cv_hat: float | None = None

    @property
    def x1(self) -> float:
        return self.xyxy[0]

    @property
    def y1(self) -> float:
        return self.xyxy[1]

    @property
    def x2(self) -> float:
        return self.xyxy[2]

    @property
    def y2(self) -> float:
        return self.xyxy[3]


def summarize(detections: list[Detection]) -> list[dict]:
    """按类别统计数量与最高置信度，按数量降序。"""
    stats: dict[int, dict] = {}
    for det in detections:
        item = stats.setdefault(det.cls_id, {
            "cls_id": det.cls_id, "name": det.name, "count": 0, "max_conf": 0.0,
        })
        item["count"] += 1
        item["max_conf"] = max(item["max_conf"], det.conf)
    return sorted(stats.values(), key=lambda d: (-d["count"], d["name"]))


_FAST_IMGSZ = 640          # 快路径固定输入边长
_FAST_TAG = "ts_v3"        # P0: Pascal(GTX1060) 强制 FP32 后递增
_FAST_TAG_ONNX = "onnx_v3" # P0: Pascal(GTX1060) 强制 FP32 后递增


class YoloDetector:
    """持有一个已加载的 YOLO 模型，predict 在调用线程里同步执行。

    .pt 模型在 CUDA 设备上会额外尝试建立快路径：优先导出 FP16 ONNX 走
    ONNX Runtime CUDA EP（IO Binding 复用 GPU 缓冲），不可用时回退 FP16
    TorchScript(+CUDA Graph)，都不可用再回退 ultralytics 原 predict。
    快路径跳过每帧的 predictor/loader/后处理封装，只做 resize→推理→NMS。
    """

    def __init__(self) -> None:
        self._model = None
        self.path = ""
        self.device: str | None = "cpu"
        self.names: dict[int, str] = {}
        self.load_seconds = 0.0
        # —— CUDA 快路径状态（None = 未启用，回退 ultralytics 原推理）——
        self._fast_kind: str | None = None  # "ort"（ONNX Runtime）/ "ts"（TorchScript）
        self._ort = None              # ONNX Runtime 会话、IO Binding 与静态缓冲
        self._fast_ts = None          # torch.jit.ScriptModule（FP16/FP32）
        self._fast_graph = None       # CUDA Graph（None 时每次普通 TS 前向）
        self._fast_static_in = None   # (1,640,640,3) uint8 CUDA 静态输入
        self._fast_static_out = None  # Graph 捕获的静态输出 tensor
        self._fast_dev = None         # torch.device("cuda:N")
        self._fast_half = True
        self._fast_cuda = None
        self._note = ""               # 供上层记一次的说明（启用/回退原因）

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def pop_note(self) -> str:
        """取出自上次调用以来的快路径说明（没有则返回空串）。"""
        note, self._note = self._note, ""
        return note

    def load(self, path: str, device: str | None = "cpu") -> None:
        path = str(path)
        if not os.path.isfile(path) and not path.endswith(".pt"):
            raise DetectorUnavailable(f"模型文件不存在: {path}")
        try:
            from ultralytics import YOLO  # noqa: WPS433  延迟导入
        except Exception as exc:  # ImportError 或依赖缺失
            raise DetectorUnavailable(
                "未安装 ultralytics，无法进行 YOLO 识别。\n"
                "请执行: pip install ultralytics\n"
                f"原始错误: {type(exc).__name__}: {exc}"
            ) from exc

        t0 = time.time()
        try:
            model = YOLO(path)
        except Exception as exc:
            raise DetectorUnavailable(f"模型加载失败: {type(exc).__name__}: {exc}") from exc
        names = getattr(model, "names", None) or {}
        if isinstance(names, (list, tuple)):
            names = {i: n for i, n in enumerate(names)}
        self._model = model
        self.names = dict(names)
        self.path = path
        self.device = device
        self.load_seconds = time.time() - t0
        self._clear_fast_path()
        self._init_fast_path(path, device)

    def set_device(self, device: str | None) -> None:
        """更新推理设备；设备变化时同步重建/关闭 CUDA 快路径。"""
        if device == self.device:
            return
        self.device = device
        if self._model is not None:
            self._init_fast_path(self.path, device)

    # ------------------------------------------------------------------ #
    # CUDA 快路径（ONNX Runtime 优先，TorchScript+CUDA Graph 兜底）
    # ------------------------------------------------------------------ #
    def _clear_fast_path(self) -> None:
        self._fast_kind = None
        self._ort = None
        self._fast_ts = None
        self._fast_graph = None
        self._fast_static_in = None
        self._fast_static_out = None
        self._fast_dev = None
        self._fast_half = True
        self._fast_cuda = None

    @staticmethod
    def _gpu_supports_fast_fp16(cuda_idx: int | None) -> bool:
        """仅 Volta/Turing+ (CC >= 7.0, 含 Tensor Core) 启用 FP16；Pascal(GTX 1060, CC 6.1) 强制 FP32。"""
        if cuda_idx is None:
            return False
        try:
            import torch
            major, _minor = torch.cuda.get_device_capability(int(cuda_idx))
            return int(major) >= 7
        except Exception:
            return False

    @staticmethod
    def _cuda_index(device, torch):
        """把界面/配置里的设备写法换算成 CUDA 序号；非 GPU 返回 None。"""
        if not torch.cuda.is_available():
            return None
        txt = str(device if device is not None else "").strip().lower()
        if txt in ("", "none", "auto"):
            return 0
        if txt == "cpu" or txt.startswith("mps"):
            return None
        if txt.startswith("cuda:"):
            txt = txt.split(":", 1)[1]
        elif txt == "cuda":
            txt = "0"
        try:
            idx = int(txt)
        except (TypeError, ValueError):
            return None
        return idx if idx >= 0 else None

    @staticmethod
    def _ts_cache_paths(path: str, tag: str) -> tuple[str, str]:
        st = os.stat(path)
        src = (f"{os.path.abspath(path)}|{int(st.st_size)}|{int(st.st_mtime_ns)}|"
               f"{_FAST_IMGSZ}|{_FAST_TAG}|{tag}")
        key = hashlib.sha1(src.encode("utf-8", "ignore")).hexdigest()[:16]
        cache_dir = os.path.join(tempfile.gettempdir(), "ysd_ts_cache")
        return cache_dir, os.path.join(cache_dir, f"ts_{key}_{_FAST_IMGSZ}.torchscript")

    def _ensure_torchscript(self, path: str, cuda_idx: int) -> tuple[str, bool]:
        """返回 (TorchScript 文件路径, 是否 FP16)。命中缓存则直接复用。"""
        allow_fp16 = self._gpu_supports_fast_fp16(cuda_idx)
        cache_dir, ts16 = self._ts_cache_paths(path, "ts16")
        if allow_fp16 and os.path.isfile(ts16) and os.path.getsize(ts16) > 0:
            return ts16, True
        _, ts32 = self._ts_cache_paths(path, "ts32")
        if os.path.isfile(ts32) and os.path.getsize(ts32) > 0:
            return ts32, False
        from ultralytics import YOLO

        os.makedirs(cache_dir, exist_ok=True)
        last_exc: Exception | None = None
        plans = ((True, ts16), (False, ts32)) if allow_fp16 else ((False, ts32),)
        for use_half, ts_path in plans:
            exp_dir = tempfile.mkdtemp(prefix="exp_", dir=cache_dir)
            try:
                # ultralytics 导出内部用 ts.save(路径)，含中文路径会失败；
                # 先复制到缓存目录（通常是 ASCII 的 %TEMP%）里导出再拿结果。
                pt_copy = os.path.join(exp_dir, "model.pt")
                shutil.copy2(path, pt_copy)
                exp_model = YOLO(pt_copy)
                kwargs = {"format": "torchscript", "imgsz": _FAST_IMGSZ,
                          "device": int(cuda_idx)}
                if use_half:
                    kwargs["half"] = True
                out = str(exp_model.export(**kwargs))
                if not os.path.isfile(out):
                    cand = os.path.join(exp_dir, "model.torchscript")
                    if os.path.isfile(cand):
                        out = cand
                if not os.path.isfile(out) or os.path.getsize(out) <= 0:
                    raise RuntimeError("TorchScript 导出未生成文件")
                try:
                    os.replace(out, ts_path)
                except OSError:
                    shutil.copy2(out, ts_path)
                return ts_path, use_half
            except Exception as exc:  # FP16 不支持时自动再试 FP32
                last_exc = exc
            finally:
                shutil.rmtree(exp_dir, ignore_errors=True)
        raise last_exc if last_exc is not None else RuntimeError("TorchScript 导出失败")

    @staticmethod
    def _load_torchscript(ts_path: str, torch, cuda_idx: int):
        dev = f"cuda:{int(cuda_idx)}"
        try:
            mod = torch.jit.load(ts_path, map_location=dev)
        except Exception:
            # Windows 下 torch.jit.load 对非 ASCII 路径可能 fopen 失败
            with open(ts_path, "rb") as fh:
                data = fh.read()
            mod = torch.jit.load(io.BytesIO(data), map_location=dev)
        return mod.eval()

    def _capture_graph(self, mod, torch, half: bool):
        """预热后在静态 640 输入上捕获 CUDA Graph，返回 (静态输入, graph, 静态输出)。"""
        dev = self._fast_dev
        dtype = torch.float16 if half else torch.float32
        static_in = torch.zeros((1, _FAST_IMGSZ, _FAST_IMGSZ, 3),
                                dtype=torch.uint8, device=dev)
        with torch.cuda.device(dev):
            stream = torch.cuda.Stream(device=dev)
            stream.wait_stream(torch.cuda.current_stream(dev))
            with torch.cuda.stream(stream):
                for _ in range(3):
                    x = (static_in.permute(0, 3, 1, 2).to(dtype)
                         .div_(255.0).contiguous())
                    with torch.inference_mode():
                        y = mod(x)
                    del x, y
            torch.cuda.current_stream(dev).wait_stream(stream)
            torch.cuda.synchronize(dev)
            graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(graph):
                gx = (static_in.permute(0, 3, 1, 2).to(dtype)
                      .div_(255.0).contiguous())
                with torch.inference_mode():
                    gy = mod(gx)
            torch.cuda.synchronize(dev)
        return static_in, graph, gy

    def _init_fast_path(self, path: str, device: str | None) -> None:
        """尝试建立硬件加速快路径：
        1) CUDA 可用且请求 GPU：ONNX Runtime CUDA → TorchScript+CUDA Graph；
        2) 无 CUDA 且未显式指定 cpu：ONNX Runtime DirectML（DmlExecutionProvider）；
        3) 支持直接加载 .onnx 与 .pt 模型；全部不可用时回退 ultralytics 原推理。"""
        if self._model is None:
            return
        ext = os.path.splitext(str(path).lower())[1]
        if ext not in (".pt", ".onnx"):
            self._clear_fast_path()
            self._note = "[识别] 非 .pt/.onnx 模型，使用 ultralytics 原推理"
            return
        dev_str = str(device or "").strip().lower()
        if dev_str.startswith("cpu"):
            self._clear_fast_path()
            self._note = "[识别] YOLO 使用 CPU 推理"
            return
        torch = None
        try:
            import torch as _torch
            torch = _torch
        except Exception:
            torch = None
        cuda_err: str | None = None
        idx = self._cuda_index(device, torch) if torch is not None else None
        if idx is not None and idx < torch.cuda.device_count():
            if self._fast_kind in ("ort", "ts") and self._fast_cuda == idx:
                return  # 同一块 GPU 上快路径已就绪
            self._clear_fast_path()
            ort_err = self._init_ort_path(path, idx, torch)
            if ort_err is None:
                return
            if ext == ".pt":
                ts_err = self._init_ts_path(path, idx, torch)
                if ts_err is None:
                    self._note = (f"{self._note}（ONNX Runtime 不可用，已回退 TorchScript："
                                  f"{ort_err[:120]}）")
                    return
                self._note = (f"[识别] 未启用 YOLO 加速（ONNX Runtime: {ort_err[:120]}；"
                              f"TorchScript: {ts_err[:120]}），使用 ultralytics 原推理")
                return
            cuda_err = ort_err
            self._note = f"[识别] ONNX CUDA 不可用（{ort_err[:120]}），尝试 DirectML/原推理"
        # P3-H1: 无 CUDA 时尝试 ONNX Runtime DirectML（AMD/Intel 显卡或 CPU 版 torch 均可加速）
        if self._fast_kind == "ort_dml":
            return
        self._clear_fast_path()
        dml_err = self._init_ort_dml_path(path)
        if dml_err is None:
            return
        cuda_reason = f"CUDA: {cuda_err[:120]}" if cuda_err else "CUDA 不可用"
        self._note = (f"[识别] YOLO 使用 ultralytics 原推理（{cuda_reason}；"
                      f"DirectML: {dml_err[:100]}）")

    def _init_ts_path(self, path: str, idx: int, torch) -> str | None:
        """TorchScript+CUDA Graph 兜底快路径；成功返回 None，失败返回原因。"""
        try:
            ts_path, half = self._ensure_torchscript(path, idx)
            self._fast_dev = torch.device(f"cuda:{idx}")
            with torch.cuda.device(self._fast_dev):
                mod = self._load_torchscript(ts_path, torch, idx)
                mode = "CUDA Graph"
                try:
                    static_in, graph, static_out = self._capture_graph(mod, torch, half)
                    self._fast_graph = graph
                    self._fast_static_in = static_in
                    self._fast_static_out = static_out
                except Exception:
                    # 个别驱动/环境下 Graph 捕获失败：退化成普通 TS 前向
                    self._fast_graph = None
                    self._fast_static_in = None
                    self._fast_static_out = None
                    mode = "TorchScript"
                    dtype = torch.float16 if half else torch.float32
                    with torch.inference_mode():
                        x = torch.zeros((1, 3, _FAST_IMGSZ, _FAST_IMGSZ),
                                        dtype=dtype, device=self._fast_dev)
                        mod(x)
                    torch.cuda.synchronize(self._fast_dev)
            self._fast_ts = mod
            self._fast_half = bool(half)
            self._fast_cuda = idx
            self._fast_kind = "ts"
            self._note = (f"[识别] YOLO 加速已启用：TorchScript"
                          f"{'+FP16' if half else ''}+{mode}（imgsz={_FAST_IMGSZ}）")
            return None
        except Exception as exc:
            self._clear_fast_path()
            return f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _onnx_cache_paths(path: str, tag: str) -> tuple[str, str]:
        st = os.stat(path)
        src = (f"{os.path.abspath(path)}|{int(st.st_size)}|{int(st.st_mtime_ns)}|"
               f"{_FAST_IMGSZ}|{_FAST_TAG_ONNX}|{tag}")
        key = hashlib.sha1(src.encode("utf-8", "ignore")).hexdigest()[:16]
        cache_dir = os.path.join(tempfile.gettempdir(), "ysd_onnx_cache")
        return cache_dir, os.path.join(cache_dir, f"onnx_{key}_{_FAST_IMGSZ}.onnx")

    def _ensure_onnx(self, path: str, cuda_idx: int | None) -> tuple[str, bool]:
        """返回 (ONNX 文件路径, 是否 FP16)；直接加载 .onnx 或按需导出（优先 FP16，失败再试 FP32）。"""
        if str(path).lower().endswith(".onnx") and os.path.isfile(path):
            return path, False
        allow_fp16 = self._gpu_supports_fast_fp16(cuda_idx)
        cache_dir, f16 = self._onnx_cache_paths(path, "fp16")
        if allow_fp16 and os.path.isfile(f16) and os.path.getsize(f16) > 0:
            return f16, True
        _, f32 = self._onnx_cache_paths(path, "fp32")
        if os.path.isfile(f32) and os.path.getsize(f32) > 0:
            return f32, False
        from ultralytics import YOLO

        os.makedirs(cache_dir, exist_ok=True)
        last_exc: Exception | None = None
        plans = ((True, f16), (False, f32)) if allow_fp16 else ((False, f32),)
        for use_half, dst in plans:
            exp_dir = tempfile.mkdtemp(prefix="exp_", dir=cache_dir)
            try:
                # 导出在缓存目录（通常是 ASCII 的 %TEMP%）进行，规避中文路径问题
                pt_copy = os.path.join(exp_dir, "model.pt")
                shutil.copy2(path, pt_copy)
                exp_model = YOLO(pt_copy)
                kwargs = {"format": "onnx", "imgsz": _FAST_IMGSZ,
                          "device": (int(cuda_idx) if cuda_idx is not None else "cpu"),
                          "opset": 17, "simplify": False}
                if use_half:
                    kwargs["half"] = True
                out = str(exp_model.export(**kwargs))
                if not os.path.isfile(out):
                    cand = os.path.join(exp_dir, "model.onnx")
                    if os.path.isfile(cand):
                        out = cand
                if not os.path.isfile(out) or os.path.getsize(out) <= 0:
                    raise RuntimeError("ONNX 导出未生成文件")
                try:
                    os.replace(out, dst)
                except OSError:
                    shutil.copy2(out, dst)
                return dst, use_half
            except Exception as exc:
                last_exc = exc
            finally:
                shutil.rmtree(exp_dir, ignore_errors=True)
        raise last_exc if last_exc is not None else RuntimeError("ONNX 导出失败")

    @staticmethod
    def _parse_ort_names(sess) -> dict[int, str]:
        """从 ONNX Session metadata 中解析 ultralytics 写入的类别映射 names。"""
        import ast

        try:
            meta = sess.get_modelmeta()
            raw = (getattr(meta, "custom_metadata_map", None) or {}).get("names")
            if not raw:
                return {}
            parsed = ast.literal_eval(str(raw))
            if isinstance(parsed, dict):
                return {int(k): str(v) for k, v in parsed.items()}
            if isinstance(parsed, (list, tuple)):
                return {int(i): str(v) for i, v in enumerate(parsed)}
        except Exception:
            pass
        return {}

    @staticmethod
    def _validate_ort_static_io(sess):
        """校验 ONNX 模型输入兼容 (1,3,640,640) 并确定具体输出形状。

        支持静态形状与常见动态导出（如 ['batch', 3, 'height', 'width']）：
        输入校验兼容后，若输出含动态轴则用 640×640 零张量试跑一次探测真实输出形状。
        """
        import numpy as np

        inp = sess.get_inputs()[0]
        out_meta = sess.get_outputs()[0]
        expected_in = (1, 3, _FAST_IMGSZ, _FAST_IMGSZ)
        in_shape = tuple(inp.shape)
        if len(in_shape) != 4:
            raise RuntimeError(
                f"ONNX 输入维度 {in_shape} 非 4D，跳过快路径")
        for dim, exp in zip(in_shape, expected_in):
            if isinstance(dim, int) and dim > 0 and dim != exp:
                raise RuntimeError(
                    f"ONNX 输入形状 {in_shape} 与 {expected_in} 不兼容，跳过快路径")
        out_shape = tuple(out_meta.shape)
        if all(isinstance(d, int) and d > 0 for d in out_shape):
            resolved_out = tuple(int(d) for d in out_shape)
        else:
            np_dtype = np.float16 if "float16" in str(inp.type) else np.float32
            dummy = np.zeros(expected_in, dtype=np_dtype)
            probed = sess.run([out_meta.name], {inp.name: dummy})[0]
            resolved_out = tuple(int(d) for d in probed.shape)
            if not resolved_out or any(d <= 0 for d in resolved_out):
                raise RuntimeError(
                    f"ONNX 动态输出探测形状无效 {resolved_out}，跳过快路径")
        if (len(resolved_out) != 3 or resolved_out[0] != 1
                or resolved_out[1] < 5 or resolved_out[2] < 16):
            raise RuntimeError(
                f"ONNX 输出形状 {resolved_out} 非标准 3D 原始头 (1, C>=5, N>=16)，跳过快路径")
        return inp, out_meta, resolved_out

    def _init_ort_dml_path(self, path: str) -> str | None:
        """ONNX Runtime DirectML 路径（AMD/Intel 显卡及无 CUDA PyTorch 回退）；成功返回 None。"""
        try:
            import numpy as np
            import onnxruntime as ort

            avail = set(ort.get_available_providers() or ())
            if "DmlExecutionProvider" not in avail:
                return "未安装 onnxruntime-directml"
            onnx_path, _ = self._ensure_onnx(path, None)
            so = ort.SessionOptions()
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            so.intra_op_num_threads = 1
            so.inter_op_num_threads = 1
            so.log_severity_level = 3
            sess = ort.InferenceSession(
                onnx_path, sess_options=so,
                providers=["DmlExecutionProvider", "CPUExecutionProvider"])
            providers = sess.get_providers()
            if "DmlExecutionProvider" not in providers:
                raise RuntimeError(f"DmlExecutionProvider 未生效（实际 {providers}）")
            inp, _, _ = self._validate_ort_static_io(sess)
            if not self.names:
                parsed_names = self._parse_ort_names(sess)
                if parsed_names:
                    self.names = parsed_names
            np_dtype = np.float16 if "float16" in str(inp.type) else np.float32
            self._ort = {"sess": sess, "inp_name": inp.name, "np_dtype": np_dtype}
            self._fast_dev = None
            self._fast_half = (np_dtype == np.float16)
            self._fast_cuda = None
            self._fast_kind = "ort_dml"
            self._note = (f"[识别] YOLO 加速已启用：ONNX Runtime DirectML"
                          f"{'+FP16' if self._fast_half else ''}（imgsz={_FAST_IMGSZ}）")
            return None
        except Exception as exc:
            self._clear_fast_path()
            return f"{type(exc).__name__}: {exc}"

    def _init_ort_path(self, path: str, idx: int, torch) -> str | None:
        """ONNX Runtime CUDA 路径（FP16/FP32 + IO Binding 复用 GPU 缓冲）；
        成功返回 None，失败返回原因字符串。"""
        try:
            import numpy as np
            import onnxruntime as ort

            onnx_path, _ = self._ensure_onnx(path, idx)
            so = ort.SessionOptions()
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            so.intra_op_num_threads = 1
            so.inter_op_num_threads = 1
            so.log_severity_level = 3
            sess = ort.InferenceSession(
                onnx_path, sess_options=so,
                providers=[("CUDAExecutionProvider", {"device_id": int(idx)}),
                           "CPUExecutionProvider"])
            providers = sess.get_providers()
            if "CUDAExecutionProvider" not in providers:
                raise RuntimeError(f"CUDAExecutionProvider 未生效（实际 {providers}）")
            inp, out_meta, out_shape = self._validate_ort_static_io(sess)
            if not self.names:
                parsed_names = self._parse_ort_names(sess)
                if parsed_names:
                    self.names = parsed_names
            in_half = "float16" in str(inp.type)
            in_np_dtype = np.float16 if in_half else np.float32
            in_torch_dtype = torch.float16 if in_half else torch.float32
            out_half = "float16" in str(out_meta.type)
            out_np_dtype = np.float16 if out_half else np.float32
            out_torch_dtype = torch.float16 if out_half else torch.float32
            half = bool(in_half or out_half)
            dev = torch.device(f"cuda:{idx}")
            static_u8 = torch.zeros((1, _FAST_IMGSZ, _FAST_IMGSZ, 3),
                                    dtype=torch.uint8, device=dev)
            x = torch.zeros((1, 3, _FAST_IMGSZ, _FAST_IMGSZ),
                            dtype=in_torch_dtype, device=dev)
            out_t = torch.zeros(list(out_shape),
                                dtype=out_torch_dtype, device=dev)
            io = sess.io_binding()
            io.bind_input(name=inp.name, device_type="cuda", device_id=int(idx),
                          element_type=in_np_dtype, shape=tuple(x.shape),
                          buffer_ptr=x.data_ptr())
            io.bind_output(name=out_meta.name, device_type="cuda", device_id=int(idx),
                           element_type=out_np_dtype, shape=tuple(out_t.shape),
                           buffer_ptr=out_t.data_ptr())
            self._ort = {"sess": sess, "io": io, "static_u8": static_u8,
                         "x": x, "out": out_t}
            self._fast_dev = dev
            self._fast_half = half
            self._fast_cuda = idx
            self._fast_kind = "ort"
            self._note = (f"[识别] YOLO 加速已启用：ONNX Runtime CUDA"
                          f"{'+FP16' if half else ''}（imgsz={_FAST_IMGSZ}）")
            if half and not self._gpu_supports_fast_fp16(idx):
                self._note += "｜⚠️ 检测到 Pascal/旧架构显卡运行外部 FP16 ONNX，可能严重降速，建议改载 .pt 自动导出 FP32 或重导 FP32 ONNX"
            return None
        except Exception as exc:
            self._clear_fast_path()
            return f"{type(exc).__name__}: {exc}"

    def predict(self, image_bgr, conf: float = 0.25, iou: float = 0.45,
                imgsz: int | None = None,
                classes: list[int] | None = None) -> tuple[list[Detection], dict]:
        """image_bgr: HxWx3 的 BGR/RGB numpy 数组 (ultralytics 默认按 BGR 处理视频流)。

        imgsz:   推理输入尺寸（None = 模型默认 640）。分域检测时小块用小尺寸，
                 等效上采样足够且更快。
        classes: 只保留这些类别的 id（None = 不限制）。分域检测时每块只跑自己的类。
        """
        if self._model is None:
            raise DetectorUnavailable("尚未加载模型")
        t0 = time.perf_counter()
        kwargs = {"conf": float(conf), "iou": float(iou),
                  "device": self.device, "verbose": False}
        if imgsz:
            kwargs["imgsz"] = int(imgsz)
        if classes:
            kwargs["classes"] = [int(c) for c in classes]

        # —— 阶段 1：GPU 推理（wall time ≈ GPU 时间 + 预处理/后处理）——
        results = self._model.predict(source=image_bgr, **kwargs)
        t2 = time.perf_counter()

        # —— 阶段 2：GPU tensor → CPU 标量，遍历 boxes ——
        infer_ms = (t2 - t0) * 1000.0
        detections: list[Detection] = []
        if results:
            res = results[0]
            names = getattr(res, "names", None) or self.names
            boxes = getattr(res, "boxes", None)
            if boxes is not None:
                # 先整体拉到 CPU，避免循环里每个 box.item() 都触发 GPU→CPU 同步
                try:
                    xyxy_cpu = boxes.xyxy.cpu().numpy()
                    conf_cpu = boxes.conf.cpu().numpy()
                    cls_cpu = boxes.cls.cpu().numpy()
                    for i in range(len(boxes)):
                        detections.append(Detection(
                            cls_id=int(cls_cpu[i]),
                            name=str(names.get(int(cls_cpu[i]), int(cls_cpu[i]))),
                            conf=float(conf_cpu[i]),
                            xyxy=(float(xyxy_cpu[i][0]), float(xyxy_cpu[i][1]),
                                  float(xyxy_cpu[i][2]), float(xyxy_cpu[i][3])),
                        ))
                except Exception:
                    # 兜底：旧版 ultralytics 可能没有 cpu() 接口
                    for box in boxes:
                        cls_id = int(box.cls.item())
                        detections.append(Detection(
                            cls_id=cls_id,
                            name=str(names.get(cls_id, cls_id)),
                            conf=float(box.conf.item()),
                            xyxy=tuple(float(v) for v in box.xyxy[0].tolist()),
                        ))
            if names:
                self.names = dict(names) if isinstance(names, dict) else self.names
        t4 = time.perf_counter()

        speed = {"infer_ms": infer_ms, "total_ms": (t4 - t0) * 1000.0}
        return detections, speed

    def predict_rgb(self, image_rgb, conf: float = 0.25, iou: float = 0.45,
                    imgsz: int | None = None,
                    classes: list[int] | None = None) -> tuple[list[Detection], dict]:
        """RGB 帧推理入口：<=640 输入（含 512 小窗与 outer_zoom）且快路径可用时走
        ONNX Runtime(CUDA/DirectML) / TorchScript 快路径，否则转 BGR 回退原 predict。"""
        if self._model is None:
            raise DetectorUnavailable("尚未加载模型")
        if (self._fast_kind is not None
                and (imgsz is None or int(imgsz) <= _FAST_IMGSZ)):
            try:
                return self._predict_fast_frame(
                    image_rgb, conf, iou, classes, target_sz=imgsz)
            except Exception as exc:
                self._clear_fast_path()
                self._note = (f"[识别] YOLO 加速运行异常，已回退 ultralytics 原推理："
                              f"{type(exc).__name__}: {exc}")
        import cv2

        bgr = image_rgb
        if image_rgb is not None and getattr(image_rgb, "ndim", 0) == 3:
            bgr = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2BGR)
        return self.predict(bgr, conf, iou, imgsz=imgsz, classes=classes)

    def _predict_fast_frame(self, image_rgb, conf: float, iou: float,
                            classes: list[int] | None,
                            target_sz: int | None = None) -> tuple[list[Detection], dict]:
        """按当前快路径类型分发（ORT CUDA / ORT DirectML / TS）。"""
        if self._fast_kind == "ort":
            return self._predict_ort(image_rgb, conf, iou, classes, target_sz=target_sz)
        if self._fast_kind == "ort_dml":
            return self._predict_ort_dml(image_rgb, conf, iou, classes, target_sz=target_sz)
        return self._predict_ts(image_rgb, conf, iou, classes, target_sz=target_sz)

    @staticmethod
    def _letterbox(image_rgb, target_sz: int | None = None):
        """把 RGB 帧按 target_sz（<=640）缩放后居中填充进固定 640×640（填充 114）。"""
        import cv2
        import numpy as np

        img = image_rgb
        if not img.flags["C_CONTIGUOUS"]:
            img = np.ascontiguousarray(img)
        h, w = int(img.shape[0]), int(img.shape[1])
        eff = _FAST_IMGSZ if target_sz is None else min(_FAST_IMGSZ, max(32, int(target_sz)))
        # 与 ultralytics LetterBox 相同的缩放/居中填充算法（先按 eff 等效缩放，再居中填满 640）
        r = min(eff / float(w), eff / float(h))
        nw = max(int(round(w * r)), 1)
        nh = max(int(round(h * r)), 1)
        resized = img if (nw, nh) == (w, h) else cv2.resize(
            img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        pad_w = (_FAST_IMGSZ - nw) / 2.0
        pad_h = (_FAST_IMGSZ - nh) / 2.0
        left = int(round(pad_w - 0.1))
        right = int(round(pad_w + 0.1))
        top = int(round(pad_h - 0.1))
        bottom = int(round(pad_h + 0.1))
        right += _FAST_IMGSZ - nw - left - right
        bottom += _FAST_IMGSZ - nh - top - bottom
        if left or right or top or bottom:
            canvas = cv2.copyMakeBorder(resized, top, bottom, left, right,
                                        cv2.BORDER_CONSTANT, value=(114, 114, 114))
        else:
            canvas = resized
        if not canvas.flags["C_CONTIGUOUS"]:
            canvas = np.ascontiguousarray(canvas)
        return canvas, r, left, top, h, w

    def _postprocess(self, out, conf: float, iou: float, classes: list[int] | None,
                     h: int, w: int, r: float, left: int, top: int) -> list[Detection]:
        """快路径共用后处理：NMS + 坐标还原到原帧 + 转 Detection。"""
        import torch
        from ultralytics.utils import nms as unms
        from ultralytics.utils import ops as uops

        classes_arg = [int(c) for c in classes] if classes else None
        nms_out = unms.non_max_suppression(
            out, float(conf), float(iou), classes_arg, False,
            max_det=300, nc=0)
        detections: list[Detection] = []
        if nms_out:
            pb = nms_out[0]
            if pb is not None and len(pb):
                boxes = uops.scale_boxes(
                    (_FAST_IMGSZ, _FAST_IMGSZ), pb[:, :4].float().clone(),
                    (h, w), ratio_pad=((r, r), (left, top)))
                rows = torch.cat(
                    (boxes, pb[:, 4:6].float()), dim=1).detach().cpu().numpy()
                for row in rows:
                    cls_id = int(row[5])
                    detections.append(Detection(
                        cls_id=cls_id,
                        name=str(self.names.get(cls_id, cls_id)),
                        conf=float(row[4]),
                        xyxy=(float(row[0]), float(row[1]),
                              float(row[2]), float(row[3])),
                    ))
        return detections

    def _predict_ort(self, image_rgb, conf: float, iou: float,
                     classes: list[int] | None,
                     target_sz: int | None = None) -> tuple[list[Detection], dict]:
        """ONNX Runtime CUDA 单帧：letterbox→GPU 归一化→IO Binding 推理→NMS。"""
        import torch

        t0 = time.perf_counter()
        st = self._ort
        canvas, r, left, top, h, w = self._letterbox(image_rgb, target_sz=target_sz)
        # 复用绑定的 GPU 缓冲：uint8 → GPU 原地归一化成 NCHW（不换 buffer 指针）
        st["static_u8"].copy_(torch.from_numpy(canvas).unsqueeze(0))
        st["x"].copy_(st["static_u8"].permute(0, 3, 1, 2))
        st["x"].div_(255.0)
        torch.cuda.current_stream(self._fast_dev).synchronize()
        st["sess"].run_with_iobinding(st["io"])
        st["io"].synchronize_outputs()
        out_t = st["out"].float() if st["out"].dtype == torch.float16 else st["out"]
        detections = self._postprocess(out_t, conf, iou, classes,
                                       h, w, r, left, top)
        ms = (time.perf_counter() - t0) * 1000.0
        return detections, {"infer_ms": ms, "total_ms": ms}

    def _predict_ort_dml(self, image_rgb, conf: float, iou: float,
                         classes: list[int] | None,
                         target_sz: int | None = None) -> tuple[list[Detection], dict]:
        """ONNX Runtime DirectML 单帧：纯 numpy 输入免绑 CUDA tensor→NMS。"""
        import numpy as np
        import torch

        t0 = time.perf_counter()
        st = self._ort
        canvas, r, left, top, h, w = self._letterbox(image_rgb, target_sz=target_sz)
        x_np = np.ascontiguousarray(
            canvas.transpose(2, 0, 1)[None].astype(st["np_dtype"]) / 255.0
        )
        out_np = st["sess"].run(None, {st["inp_name"]: x_np})[0]
        out_t = torch.from_numpy(out_np)
        if out_t.dtype == torch.float16:
            out_t = out_t.float()
        detections = self._postprocess(
            out_t, conf, iou, classes, h, w, r, left, top)
        ms = (time.perf_counter() - t0) * 1000.0
        return detections, {"infer_ms": ms, "total_ms": ms}

    def _predict_ts(self, image_rgb, conf: float, iou: float,
                    classes: list[int] | None,
                    target_sz: int | None = None) -> tuple[list[Detection], dict]:
        """TorchScript 兜底单帧：letterbox→CUDA Graph/TS 前向→NMS。"""
        import torch

        t0 = time.perf_counter()
        canvas, r, left, top, h, w = self._letterbox(image_rgb, target_sz=target_sz)
        if self._fast_graph is not None:
            with torch.cuda.device(self._fast_dev):
                self._fast_static_in.copy_(torch.from_numpy(canvas).unsqueeze(0))
                self._fast_graph.replay()
            out = self._fast_static_out
        else:
            dtype = torch.float16 if self._fast_half else torch.float32
            x = (torch.from_numpy(canvas).to(self._fast_dev)
                 .permute(2, 0, 1).unsqueeze(0).to(dtype)
                 .div_(255.0).contiguous())
            with torch.inference_mode():
                out = self._fast_ts(x)
        detections = self._postprocess(out, conf, iou, classes,
                                       h, w, r, left, top)
        ms = (time.perf_counter() - t0) * 1000.0
        return detections, {"infer_ms": ms, "total_ms": ms}

    def warmup(self, imgsz: int | None = None) -> float:
        """加载后或切换设备后跑一次推理预热（CUDA/DirectML 上下文与算子选择），返回耗时 ms。"""
        if self._model is None:
            return 0.0
        t0 = time.perf_counter()
        fast_done = False
        if (self._fast_kind is not None
                and (imgsz is None or int(imgsz) <= _FAST_IMGSZ)):
            try:
                import numpy as np  # noqa: WPS433  仅预热用，延迟导入

                dummy = np.zeros((360, 640, 3), dtype=np.uint8)
                self._predict_fast_frame(dummy, 0.25, 0.45, None, target_sz=imgsz)
                fast_done = True
            except Exception as exc:
                self._clear_fast_path()
                self._note = (f"[识别] YOLO 加速预热失败，回退 ultralytics："
                              f"{type(exc).__name__}: {exc}")
        if fast_done and self.names:
            return (time.perf_counter() - t0) * 1000.0
        try:
            import numpy as np  # noqa: WPS433  仅预热用，延迟导入

            dummy = np.zeros((480, 640, 3), dtype=np.uint8)
            kwargs = {"verbose": False}
            if self.device:
                kwargs["device"] = self.device
            if imgsz:
                kwargs["imgsz"] = int(imgsz)
            res = self._model.predict(source=dummy, **kwargs)
            if not self.names and res:
                names = getattr(res[0], "names", None) or getattr(self._model, "names", None)
                if isinstance(names, dict) and names:
                    self.names = dict(names)
        except Exception:
            if not fast_done:
                return 0.0
        return (time.perf_counter() - t0) * 1000.0


def default_model_candidates() -> list[str]:
    """按优先级返回本地可用的模型路径候选。

    打包后同时看 exe 旁边的 models/ 和内置 resources/models/，同名的以外层为准。
    P3-S2: 自定义业务权重优先于通用预训练 yolov8n.pt，避免「默认」按钮误加载 COCO 模型。
    """
    from .paths import resource_dirs

    out: list[str] = []
    seen: set[str] = set()
    for models_dir in resource_dirs("models"):
        for name in sorted(os.listdir(models_dir)):
            if not name.lower().endswith((".pt", ".onnx", ".engine")):
                continue
            key = name.lower()
            if key in seen:
                continue          # 外层同名文件优先，忽略内置副本
            seen.add(key)
            out.append(os.path.join(models_dir, name))
    # P3-S2: 自定义业务模型（非 yolo* 通用预训练底模）排最前，yolov8n* 排最后作兜底
    out.sort(key=lambda p: (
        2 if os.path.basename(p).lower().startswith("yolov8n") else
        1 if os.path.basename(p).lower().startswith("yolo") else 0,
        os.path.basename(p).lower(),
    ))
    return out
