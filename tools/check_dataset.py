r"""数据集体检：检查标注格式、越界、类别编号、图片/标注是否配对。

用法（在 outputs 目录下）：
 C:\Users\ASUS\Desktop\AAAII\自动\2026-11-16\yolo-screen-detector\outputs
    ..\work\.venv\Scripts\python.exe tools/check_dataset.py --data train/data.yaml
    python tools\check_dataset.py --root train\dataset --classes person helmet

Windows 反斜杠路径可以直接传，不会被当成转义字符。

检查项：
  1. images/train、images/val 里每张图片是否有同名 .txt 标注（没有会被当作"纯背景"样本）；
  2. 每行标注必须是 5 个数字: cls cx cy w h；
  3. cx cy w h 必须落在 (0,1) 内，且 w/h > 0（YOLO 用的是归一化中心点+宽高）；
  4. 类别编号必须是 0..N-1 的整数，且 N 等于 data.yaml 里的类别数；
  5. labels 目录里是否有找不到对应图片的"孤儿"标注。

有 ERROR 时进程返回 1，方便接 CI 或训练前自检。
"""

from __future__ import annotations

import argparse
import os
import sys

IMG_EXTS = (".jpg", ".jpeg", ".png", ".bmp", ".webp")
MAX_SHOW = 8


def _clean_path(value: str) -> str:
    """去掉命令行路径首尾空白/成对引号并规范分隔符（反斜杠不会被当转义）。"""
    text = str(value).strip().strip('"').strip("'")
    return os.path.normpath(os.path.expanduser(text)) if text else text


def _simple_yaml(path: str) -> dict:
    """不依赖 PyYAML 的极简解析：只认 path/train/val/test 与 names 块。

    环境里可能没有 PyYAML（ultralytics 新版已不自带），此时至少要把类别数读出来，
    否则类别编号越界检查会被跳过。
    """
    cfg: dict = {"names": {}}
    in_names = False
    with open(path, "r", encoding="utf-8-sig") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("names:"):
                rest = stripped.split(":", 1)[1].strip()
                if rest.startswith("[") and rest.endswith("]"):
                    items = [x.strip().strip("'\"") for x in rest[1:-1].split(",") if x.strip()]
                    cfg["names"] = {i: n for i, n in enumerate(items)}
                    in_names = False
                else:
                    in_names = True
                continue
            if in_names:
                if ":" in stripped:
                    key, value = stripped.split(":", 1)
                    if key.strip().isdigit():
                        cfg["names"][int(key.strip())] = value.strip().strip("'\"")
                        continue
                in_names = False
            if ":" in line:
                key, value = line.split(":", 1)
                key = key.strip()
                if key in ("path", "train", "val", "test"):
                    cfg[key] = value.strip().strip("'\"")
    return cfg


def load_yaml(path: str) -> dict:
    try:
        import yaml
    except Exception:
        return _simple_yaml(path)
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _extract_class_names(names_obj) -> list[str]:
    if isinstance(names_obj, dict):
        return [str(v) for _, v in sorted(names_obj.items(), key=lambda kv: int(kv[0]))]
    if isinstance(names_obj, (list, tuple)):
        return [str(v) for v in names_obj]
    return []


def resolve_dirs(args) -> tuple[str, str, int, list[str]]:
    if args.data:
        data_path = _clean_path(args.data)
        cfg = load_yaml(data_path)
        root = cfg.get("path") or os.path.dirname(os.path.abspath(data_path))
        if not os.path.isabs(root):
            root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(data_path)), root))
        names_list = _extract_class_names(cfg.get("names") or {})
        nc = len(names_list)
        return root, str(cfg.get("val") or "images/val"), nc, names_list
    root = os.path.abspath(_clean_path(args.root))
    names_list = [str(c) for c in (args.classes or [])]
    return root, "images/val", len(names_list), names_list


def check_split(images_dir: str, labels_dir: str, nc: int, split: str) -> tuple[list[str], list[str], dict[int, int]]:
    errors: list[str] = []
    warnings: list[str] = []
    counts: dict[int, int] = {}

    if not os.path.isdir(images_dir):
        warnings.append(f"[{split}] 图片目录不存在: {images_dir}")
        return errors, warnings, counts

    images = [n for n in sorted(os.listdir(images_dir)) if n.lower().endswith(IMG_EXTS)]
    if not images:
        warnings.append(f"[{split}] 没有图片: {images_dir}")
    label_files = set()
    if os.path.isdir(labels_dir):
        label_files = {n for n in os.listdir(labels_dir) if n.lower().endswith(".txt")}

    for name in images:
        stem = os.path.splitext(name)[0]
        label = os.path.join(labels_dir, stem + ".txt")
        if not os.path.isfile(label):
            warnings.append(f"[{split}] 无标注（按纯背景计）: {name}")
            continue
        with open(label, "r", encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) != 5:
                    errors.append(f"[{split}] {name}:{lineno} 字段数={len(parts)}，应为 5 (cls cx cy w h)")
                    continue
                try:
                    cls = int(float(parts[0]))
                    cx, cy, w, h = (float(v) for v in parts[1:])
                except ValueError:
                    errors.append(f"[{split}] {name}:{lineno} 不是数字: {line!r}")
                    continue
                if cls < 0 or (nc and cls >= nc):
                    errors.append(f"[{split}] {name}:{lineno} 类别编号 {cls} 超出 0..{nc - 1}")
                # P3-S1：允许贴边/满宽框（0<=cx,cy<=1 且 0<w,h<=1），同时校验框体四角不越出 [0,1]
                if not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0):
                    errors.append(f"[{split}] {name}:{lineno} 中心点越界: {line!r}")
                if not (0.0 < w <= 1.0 and 0.0 < h <= 1.0):
                    errors.append(f"[{split}] {name}:{lineno} 宽高越界（须满足 0 < w,h <= 1）: {line!r}")
                elif (cx - w / 2.0 < -1e-4 or cx + w / 2.0 > 1.0001
                      or cy - h / 2.0 < -1e-4 or cy + h / 2.0 > 1.0001):
                    errors.append(f"[{split}] {name}:{lineno} 框体边缘越出图像 [0,1]: {line!r}")
                counts[cls] = counts.get(cls, 0) + 1

    stems = {os.path.splitext(n)[0] for n in images}
    orphans = sorted(label_files - {s + ".txt" for s in stems})
    for name in orphans[:MAX_SHOW]:
        warnings.append(f"[{split}] 标注没有对应图片: {name}")
    if len(orphans) > MAX_SHOW:
        warnings.append(f"[{split}] 另有 {len(orphans) - MAX_SHOW} 个孤儿标注未列出")

    return errors, warnings, counts


def _has_directional_classes(class_names: list[str]) -> list[str]:
    found = []
    for n in class_names:
        low = str(n or "").strip().lower()
        if low.startswith("realme_") or low.endswith(("_l", "_r", "_m", "_left", "_right")):
            found.append(str(n))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YOLO 数据集体检")
    parser.add_argument("--data", default="", help="data.yaml 路径（推荐）")
    parser.add_argument("--root", default="", help="数据集根目录（不提供 --data 时使用）")
    parser.add_argument("--classes", nargs="*", default=[], help="类别名列表（配合 --root 判断编号上限）")
    args = parser.parse_args(argv)
    if not args.data and not args.root:
        parser.error("需要 --data 或 --root")

    root, val_rel, nc, class_names = resolve_dirs(args)
    print(f"数据集根目录: {root}")
    print(f"类别数: {nc or '未知'}")
    dir_classes = _has_directional_classes(class_names)
    if dir_classes:
        print(
            f"提示: 检测到带方向语义类别 {dir_classes}，"
            "训练时务必保持 fliplr=0.0（train/train.py 已默认关闭水平翻转）。"
        )

    total_errors = 0
    for split in ("train", "val"):
        images_dir = os.path.join(root, "images", split)
        labels_dir = os.path.join(root, "labels", split)
        errors, warnings, counts = check_split(images_dir, labels_dir, nc, split)
        n_img = len([n for n in os.listdir(images_dir) if n.lower().endswith(IMG_EXTS)]) \
            if os.path.isdir(images_dir) else 0
        print(f"\n== {split} == 图片 {n_img} 张，标注框 {sum(counts.values())} 个")
        for cls in sorted(counts):
            print(f"  类别 {cls}: {counts[cls]} 个框")
        for msg in warnings[:MAX_SHOW]:
            print("  WARN ", msg)
        if len(warnings) > MAX_SHOW:
            print(f"  WARN  另有 {len(warnings) - MAX_SHOW} 条警告未列出")
        for msg in errors[:MAX_SHOW]:
            print("  ERROR", msg)
        if len(errors) > MAX_SHOW:
            print(f"  ERROR 另有 {len(errors) - MAX_SHOW} 条错误未列出")
        total_errors += len(errors)

    print("\n结果:", "通过" if total_errors == 0 else f"{total_errors} 处错误，请先修复再训练")
    return 0 if total_errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
