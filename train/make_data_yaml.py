"""按类别名生成 YOLO 的 data.yaml。

用法（在 outputs 目录下执行，用同一个 venv 解释器）：

    python train/make_data_yaml.py --classes person helmet
   cd E:\w11\自动\2026-11-16\yolo-screen-detector\outputs
     "E:\w11\自动\2026-11-16\yolo-screen-detector\work\.venv\Scripts\python.exe"  train/make_data_yaml.py --classes 0:person 1:helmet --root train/dataset --out train/data.yaml

    # Windows 反斜杠路径可以直接传，不会被当成转义字符
    ..\work\.venv\Scripts\python.exe train\make_data_yaml.py --classes 0:me 1:T 2:monster 3:jc --root train\dataset --out train\data.yaml

    cd "E:\w11\自动\2026-11-16\yolo-screen-detector\outputs"
..\work\.venv\Scripts\python.exetrain\make_data_yaml.py --classes me T monster jc
类别编号默认按给出顺序从 0 开始；也可以用 `编号:名称` 显式指定编号。
生成后会顺便统计 images/train、images/val、labels/train、labels/val 的文件数，
目录不存在时会提示（但仍然会生成 yaml，方便先建配置再补数据）。
"""

from __future__ import annotations

import argparse
import os
import sys

IMG_EXTS = (".jpg", ".jpeg", ".png", ".bmp", ".webp")


def _clean_path(value: str) -> str:
    """去掉命令行路径首尾空白/成对引号并规范分隔符（反斜杠不会被当转义）。"""
    text = str(value).strip().strip('"').strip("'")
    return os.path.normpath(os.path.expanduser(text)) if text else text


def parse_classes(items: list[str]) -> list[tuple[int, str]]:
    out: dict[int, str] = {}
    for item in items:
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            idx, name = item.split(":", 1)
            idx, name = idx.strip(), name.strip()
            if not idx.isdigit():
                raise SystemExit(f"类别编号必须是数字: {item!r}")
            out[int(idx)] = name
        else:
            out[len(out)] = item
    if not out:
        raise SystemExit("至少要给一个类别名")
    expected = list(range(len(out)))
    if sorted(out) != expected:
        raise SystemExit(f"类别编号必须是 0..{len(out) - 1} 连续整数，当前是 {sorted(out)}")
    return [(i, out[i]) for i in expected]


def count_files(folder: str, exts: tuple[str, ...]) -> int:
    if not os.path.isdir(folder):
        return -1
    n = 0
    for name in os.listdir(folder):
        if name.lower().endswith(exts):
            n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="生成 YOLO data.yaml")
    parser.add_argument("--classes", nargs="+", required=True,
                        help="类别名列表，如 person helmet；也支持 0:person 1:helmet")
    parser.add_argument("--root", default=os.path.join(here, "dataset"),
                        help="数据集根目录（默认 train/dataset）")
    parser.add_argument("--out", default=os.path.join(here, "data.yaml"),
                        help="输出的 yaml 路径（默认 train/data.yaml）")
    parser.add_argument("--train", default="images/train", help="训练图片子目录")
    parser.add_argument("--val", default="images/val", help="验证图片子目录")
    parser.add_argument("--relative", action="store_true",
                        help="path 写相对 yaml 的路径，而不是绝对路径")
    args = parser.parse_args(argv)

    classes = parse_classes(args.classes)
    root = os.path.abspath(_clean_path(args.root))
    out_path = os.path.abspath(_clean_path(args.out))
    if args.relative:
        root = os.path.relpath(root, os.path.dirname(out_path))

    lines = [
        "# 由 train/make_data_yaml.py 生成",
        f"path: {root}",
        f"train: {args.train}",
        f"val: {args.val}",
        "",
        "names:",
    ]
    lines += [f"  {idx}: {name}" for idx, name in classes]
    text = "\n".join(lines) + "\n"

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(text)

    print(f"已生成 {out_path}")
    print(f"类别数: {len(classes)}")
    for idx, name in classes:
        print(f"  {idx}: {name}")

    print("\n数据统计:")
    for sub, exts in (
        ("images/train", IMG_EXTS), ("images/val", IMG_EXTS),
        ("labels/train", (".txt",)), ("labels/val", (".txt",)),
    ):
        folder = os.path.join(root, sub)
        n = count_files(folder, exts)
        if n < 0:
            print(f"  {sub:14s} 目录不存在: {folder}")
        else:
            print(f"  {sub:14s} {n} 个文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
