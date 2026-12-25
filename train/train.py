r"""用 ultralytics 微调 YOLO 检测模型（默认从 yolov8n.pt 开始）。

典型用法（在 outputs 目录下，用同一个 venv 解释器）：

    # CPU 小数据集推荐参数
    python train/train.py --data train/data.yaml --epochs 40 --imgsz 320 --batch 4 --device cpu
c:\Users\ASUS\Desktop\AAAII\自动\2026-11-16\yolo-screen-detector\work\.venv\Scripts\python.exe train\train.py --data train\data.yaml --epochs 40 --imgsz 320 --batch 4 --device cpu --workers 0 --copy-to models\mydata3.pt

    # Windows 绝对路径也可以直接写（反斜杠不会被当成转义字符）
    <venv>\Scripts\python.exe train\train.py --data C:\Users\me\data\data.yaml --epochs 40 --imgsz 320 --batch 4 --device cpu --workers 0 --copy-to models\mydata.pt

    # 有 GPU 时
    python train/train.py --data train/data.yaml --epochs 100 --imgsz 640 --batch 16 --device 0

    # 训练完顺手复制到 models/（程序里「选择模型…」就能选到）
    python train/train.py --data train/data.yaml --epochs 40 --imgsz 320 --batch 4 \
        --copy-to models/helmet_20261117.pt
cd /d E:\w11\自动\2026-11-16\yolo-screen-detector\outputs
..\work\.venv\Scripts\python.exe tools\check_dataset.py --data train\data.yaml
& "E:\w11\自动\2026-11-16\yolo-screen-detector\work\.venv\Scripts\python.exe" -c "from ultralytics.cfg import entrypoint; entrypoint()" detect train model="E:\w11\自动\2026-11-16\yolo-screen-detector\outputs\models\mydata5.pt" data="E:\w11\自动\2026-11-16\yolo-screen-detector\outputs\train\data.yaml" imgsz=320 epochs=60 batch=8 lr0=0.001 lrf=0.01 patience=15 device=cpu workers=2 rect=False scale=0.5 fliplr=0.0 flipud=0.0 degrees=0.0 project="E:\w11\自动\2026-11-16\yolo-screen-detector\outputs\train\runs" name=mydata6

..\work\.venv\Scripts\python.exe train\train.py --data train\data.yaml --weights models\mydata5.pt --epochs 40 --imgsz 320 --batch 4 --device cpu --workers 0 --patience 15 --name best --copy-to models\best.pt
..\work\.venv\Scripts\python.exe train\train.py --data train\data.yaml --epochs 40 --imgsz 320 --batch 4 --device cpu --workers 0 --copy-to models\mydata5.pt


产物：
    train/runs/<name>/weights/best.pt   （最佳权重，用它接入程序）
    train/runs/<name>/weights/last.pt   （最后一轮，续训用）
    train/runs/<name>/results.csv       （逐轮 loss / mAP）
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUTS = os.path.dirname(HERE)

CPU_TIPS = """\
[CPU 训练建议]
  * imgsz 用 320~416，先用小图把流程跑通，再考虑放大；
  * batch 用 2~8（太大内存/速度都会崩）；
  * 数据集很小（几十~几百张）时 epochs 20~60 通常够，配合 --patience 10 早停；
  * 类别越少、图片越少，收敛越快；只有 1~2 类时不要用 yolov8m/l 这种大模型；
  * --workers 用 0~2（Windows 上多进程 DataLoader 容易卡住）；
  * 纯 CPU 训练 yolov8n 大约每张图每轮 0.1~0.5 秒（320 输入），
    1000 张图 × 100 轮可能需要数小时；大模型（yolov8s 以上）会慢数倍，不建议在 CPU 上练。
"""


def _clean_path(value: str) -> str:
    """清理命令行传入的路径：去掉首尾空白和成对引号，统一成系统分隔符。

    Python 本身不会对 sys.argv 里的反斜杠做转义，这里只是兼容
    「把带引号的 C:\\Users\\... 整段粘进来」的情况，并让相对/绝对路径都规范化。
    """
    text = str(value).strip().strip('"').strip("'")
    return os.path.normpath(os.path.expanduser(text)) if text else text


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YOLOv8 自定义数据集微调")
    parser.add_argument("--data", default=os.path.join(HERE, "data.yaml"),
                        help="data.yaml 路径（默认 train/data.yaml）")
    parser.add_argument("--weights", default=os.path.join(OUTPUTS, "models", "yolov8n.pt"),
                        help="预训练权重，默认 outputs/models/yolov8n.pt")
    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--device", default="", help="cpu / 0 / 0,1；留空自动选择")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--patience", type=int, default=15, help="多少轮没提升就早停，0 表示不早停")
    parser.add_argument("--project", default=os.path.join(HERE, "runs"), help="训练输出根目录")
    parser.add_argument("--name", default="train", help="本次训练的子目录名")
    parser.add_argument("--resume", action="store_true", help="从上次中断处续训")
    parser.add_argument("--amp", action="store_true", default=None,
                        help="显式开启混合精度（GPU 默认已开启，CPU 自动关闭）")
    parser.add_argument("--no-amp", action="store_true",
                        help="强制关闭混合精度（排查 NaN 时使用）")
    parser.add_argument("--fliplr", type=float, default=0.0,
                        help="水平翻转概率（默认 0.0：严禁翻转保护 realme 左右朝向与 UI 文字）")
    parser.add_argument("--flipud", type=float, default=0.0,
                        help="垂直翻转概率（默认 0.0：2D 横版游戏无上下颠倒视角）")
    parser.add_argument("--degrees", type=float, default=0.0,
                        help="随机旋转角度（默认 0.0：像素横版无旋转视角）")
    parser.add_argument("--copy-to", default="",
                        help="训练完成后把 best.pt 复制到该路径，如 models/helmet_20261117.pt")
    return parser.parse_args(argv)


def pick_device(requested: str) -> tuple[str, bool]:
    """返回 (device, 是否 CPU)。"""
    try:
        import torch
        cuda = torch.cuda.is_available()
    except Exception:
        cuda = False
    if requested:
        return requested, requested.lower().startswith("cpu")
    return ("0", False) if cuda else ("cpu", True)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    data_path = os.path.abspath(_clean_path(args.data))
    if not os.path.isfile(data_path):
        raise SystemExit(
            f"找不到数据配置: {data_path}\n"
            "先准备数据集，再用 train/make_data_yaml.py 生成 data.yaml。"
        )
    weights = _clean_path(args.weights)
    if not os.path.isfile(weights) and not os.path.isabs(weights):
        raise SystemExit(f"找不到预训练权重: {weights}")
    if not os.path.isfile(weights):
        raise SystemExit(
            f"找不到预训练权重: {weights}\n"
            "可以把 yolov8n.pt 放到 outputs/models/ 下，或用 --weights 指定其它 .pt。"
        )

    device, is_cpu = pick_device(args.device)
    project = os.path.abspath(_clean_path(args.project))
    copy_to = _clean_path(args.copy_to)
    amp_enabled = False if (is_cpu or args.no_amp) else True
    print(f"数据配置: {data_path}")
    print(f"预训练权重: {weights}")
    print(f"device={device}  epochs={args.epochs}  imgsz={args.imgsz}  batch={args.batch}  "
          f"amp={amp_enabled}  fliplr={args.fliplr}  flipud={args.flipud}  degrees={args.degrees}")
    if is_cpu:
        print(CPU_TIPS)
        if args.amp:
            print("[提示] CPU 上不支持 AMP，已自动关闭 --amp")

    from ultralytics import YOLO  # 延迟导入，避免没装依赖时 --help 也跑不起来

    model = YOLO(weights)
    model.train(
        data=data_path,
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch,
        device=device,
        workers=args.workers,
        patience=args.patience,
        project=project,
        name=args.name,
        exist_ok=True,
        amp=amp_enabled,
        fliplr=float(args.fliplr),
        flipud=float(args.flipud),
        degrees=float(args.degrees),
        resume=args.resume,
        seed=0,
        plots=True,
    )

    save_dir = str(getattr(model.trainer, "save_dir", os.path.join(project, args.name)))
    best = os.path.join(save_dir, "weights", "best.pt")
    metrics = getattr(model.trainer, "metrics", None) or {}
    print("\n===== 训练结束 =====")
    print(f"输出目录: {save_dir}")
    if metrics:
        for key in ("metrics/precision(B)", "metrics/recall(B)",
                    "metrics/mAP50(B)", "metrics/mAP50-95(B)"):
            if key in metrics:
                print(f"{key}: {float(metrics[key]):.4f}")
    if os.path.isfile(best):
        print(f"最佳权重: {best}")
        if copy_to:
            dst = copy_to if os.path.isabs(copy_to) else os.path.join(OUTPUTS, copy_to)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(best, dst)
            print(f"已复制到: {dst}")
            print("打开程序 →「3 · 模型与识别」→「选择模型…」选中它即可。")
    else:
        print("没有找到 best.pt，训练可能失败，请检查上面的日志。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
