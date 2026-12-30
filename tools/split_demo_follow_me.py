"""AST-based lossless splitter for examples/demo_follow_me.py (~785 KB).

Automatically chooses the safest lossless strategy:
  1. If a single class exceeds 200 KB, splits its methods into balanced Mixin
     modules (<175 KB each) with shared header in demo_follow_me_shared.py.
  2. Otherwise, splits top-level AST blocks into balanced <175 KB part files
     and loads them in order from examples/demo_follow_me.py into the shared
     module namespace (preserving 100% of globals, cross-calls, and tracebacks).
"""
from __future__ import annotations

import ast
import py_compile
from pathlib import Path

TARGET_MAX_BYTES = 175 * 1024


def _node_start_line(node: ast.AST) -> int:
    lines = [node.lineno]
    for dec in getattr(node, "decorator_list", ()) or ():
        lines.append(dec.lineno)
    return min(lines)


def _split_giant_class(
    src_path: Path, lines: list[str], cls_node: ast.ClassDef
) -> list[Path]:
    cls_name = cls_node.name
    cls_start = _node_start_line(cls_node)
    cls_end = cls_node.end_lineno

    prefix_lines = lines[: cls_start - 1]
    suffix_lines = lines[cls_end:]

    shared_path = src_path.parent / "demo_follow_me_shared.py"
    shared_path.write_text("".join(prefix_lines), encoding="utf-8")

    body = cls_node.body
    first_item_start = _node_start_line(body[0])
    class_header_lines = lines[cls_start - 1 : first_item_start - 1]

    chunks: list[tuple[bool, str]] = []
    cursor = first_item_start - 1
    for item in body:
        end_idx = item.end_lineno
        chunk_text = "".join(lines[cursor:end_idx])
        cursor = end_idx
        is_method = isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        is_dunder = is_method and item.name.startswith("__") and item.name.endswith("__")
        chunks.append((is_method and not is_dunder, chunk_text))
    if cursor < cls_end:
        chunks.append((False, "".join(lines[cursor:cls_end])))

    mixins: list[list[str]] = []
    cur_bucket: list[str] = []
    cur_bytes = 0
    kept_chunks: list[str] = []
    keep_budget = 120 * 1024
    kept_bytes = sum(len(s.encode("utf-8")) for s in class_header_lines)

    for can_move, chunk_text in chunks:
        b = len(chunk_text.encode("utf-8"))
        if not can_move:
            kept_chunks.append(chunk_text)
            kept_bytes += b
            continue
        if kept_bytes + b <= keep_budget and not mixins and not cur_bucket:
            kept_chunks.append(chunk_text)
            kept_bytes += b
            continue
        if cur_bucket and cur_bytes + b > TARGET_MAX_BYTES:
            mixins.append(cur_bucket)
            cur_bucket = []
            cur_bytes = 0
        cur_bucket.append(chunk_text)
        cur_bytes += b
    if cur_bucket:
        mixins.append(cur_bucket)

    mixin_imports: list[str] = []
    mixin_names: list[str] = []
    generated: list[Path] = [shared_path]

    for idx, bucket in enumerate(mixins, start=1):
        mod_name = f"demo_follow_me_part{idx}"
        m_cls = f"{cls_name}Part{idx}Mixin"
        mixin_names.append(m_cls)
        mixin_imports.append(f"from {mod_name} import {m_cls}\n")
        p = src_path.parent / f"{mod_name}.py"
        p.write_text(
            "# -*- coding: utf-8 -*-\n"
            "from __future__ import annotations\n\n"
            "from demo_follow_me_shared import *  # noqa: F401,F403\n\n\n"
            f"class {m_cls}:\n"
            + "".join(bucket),
            encoding="utf-8",
        )
        generated.append(p)

    header_text = "".join(class_header_lines)
    sig_with_paren = f"class {cls_name}("
    sig_no_paren = f"class {cls_name}:"
    if sig_with_paren in header_text:
        pos = header_text.find(sig_with_paren) + len(sig_with_paren)
        new_header = header_text[:pos] + ", ".join(mixin_names) + ", " + header_text[pos:]
    elif sig_no_paren in header_text:
        new_header = header_text.replace(
            sig_no_paren, f"class {cls_name}({', '.join(mixin_names)}):", 1
        )
    else:
        raise RuntimeError(f"Could not rewrite class header for {cls_name}")

    src_path.write_text(
        "# -*- coding: utf-8 -*-\n"
        "from __future__ import annotations\n\n"
        "import os, sys\n"
        "_THIS_DIR = os.path.dirname(os.path.abspath(__file__))\n"
        "if _THIS_DIR not in sys.path:\n"
        "    sys.path.insert(0, _THIS_DIR)\n"
        "from demo_follow_me_shared import *  # noqa: F401,F403\n"
        + "".join(mixin_imports)
        + "\n\n"
        + new_header
        + "".join(kept_chunks)
        + "".join(suffix_lines),
        encoding="utf-8",
    )
    generated.append(src_path)
    return generated


def _split_top_level(src_path: Path, lines: list[str], tree: ast.Module) -> list[Path]:
    body = tree.body
    if not body:
        raise RuntimeError("examples/demo_follow_me.py is empty")

    # Keep leading __future__ imports and module docstring in every part or entry
    future_lines: list[str] = []
    chunks: list[str] = []
    cursor = 0
    for node in body:
        end_idx = node.end_lineno
        chunk = "".join(lines[cursor:end_idx])
        cursor = end_idx
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            future_lines.append(chunk)
        else:
            chunks.append(chunk)
    if cursor < len(lines):
        chunks.append("".join(lines[cursor:]))

    future_header = "".join(future_lines)
    buckets: list[list[str]] = []
    cur: list[str] = []
    cur_bytes = 0
    for chunk in chunks:
        b = len(chunk.encode("utf-8"))
        if cur and cur_bytes + b > TARGET_MAX_BYTES:
            buckets.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(chunk)
        cur_bytes += b
    if cur:
        buckets.append(cur)

    generated: list[Path] = []
    part_names: list[str] = []
    for idx, bucket in enumerate(buckets, start=1):
        name = f"demo_follow_me_part{idx}.py"
        part_names.append(name)
        p = src_path.parent / name
        content = future_header + "".join(bucket)
        p.write_text(content, encoding="utf-8")
        generated.append(p)

    loader_lines = [
        "# -*- coding: utf-8 -*-\n",
        '"""Entry point for demo_follow_me (losslessly split into <200 KB parts)."""\n\n',
        future_header,
        "from pathlib import Path as _Path\n\n",
        "_BASE_DIR = _Path(__file__).resolve().parent\n",
        f"_PARTS = {part_names!r}\n\n",
        "for _part_name in _PARTS:\n",
        "    _part_path = _BASE_DIR / _part_name\n",
        '    exec(compile(_part_path.read_text(encoding="utf-8"), str(_part_path), "exec"), globals())\n',
    ]
    src_path.write_text("".join(loader_lines), encoding="utf-8")
    generated.append(src_path)
    return generated


def main() -> None:
    src_path = Path("examples/demo_follow_me.py")
    text = src_path.read_text(encoding="utf-8")
    if len(text.encode("utf-8")) < 200 * 1024:
        print("examples/demo_follow_me.py is already <200 KB; skipping.")
        return
    lines = text.splitlines(keepends=True)
    tree = ast.parse(text)

    giant_cls = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            start = _node_start_line(node)
            size = sum(len(l.encode("utf-8")) for l in lines[start - 1 : node.end_lineno])
            if size > 200 * 1024:
                giant_cls = node
                break

    if giant_cls is not None:
        generated = _split_giant_class(src_path, lines, giant_cls)
    else:
        generated = _split_top_level(src_path, lines, tree)

    for p in generated:
        py_compile.compile(str(p), doraise=True)
        print(f"{p}: {p.stat().st_size / 1024:.1f} KB [syntax OK]")


if __name__ == "__main__":
    main()
