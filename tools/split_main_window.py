"""AST-based lossless splitter for app/main_window.py.

Splits app/main_window.py (~553 KB) into <200 KB modules while preserving:
  - Exact source lines, comments, and decorators for every method
  - Zero circular imports (shared imports/helpers in app/main_window_shared.py)
  - 100% backward-compatible app.main_window.MainWindow & module exports
"""
from __future__ import annotations

import ast
import py_compile
from pathlib import Path

TARGET_MAX_BYTES = 175 * 1024  # keep each generated file comfortably under 200 KB


def _node_start_line(node: ast.AST) -> int:
    lines = [node.lineno]
    for dec in getattr(node, "decorator_list", ()) or ():
        lines.append(dec.lineno)
    return min(lines)


def main() -> None:
    src_path = Path("app/main_window.py")
    text = src_path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    tree = ast.parse(text)

    mw_node = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MainWindow":
            mw_node = node
            break
    if mw_node is None:
        raise RuntimeError("MainWindow class not found in app/main_window.py")

    mw_start = _node_start_line(mw_node)  # 1-based
    mw_end = mw_node.end_lineno           # 1-based inclusive

    # 1. Extract shared header (everything before MainWindow) + trailer (after MainWindow)
    prefix_lines = lines[: mw_start - 1]
    suffix_lines = lines[mw_end:]

    shared_path = Path("app/main_window_shared.py")
    shared_content = (
        "# -*- coding: utf-8 -*-\n"
        '"""Shared imports, constants, and helper definitions for MainWindow modules."""\n\n'
        + "".join(prefix_lines)
    )
    shared_path.write_text(shared_content, encoding="utf-8")

    # 2. Slice MainWindow body items (preserving leading comments between items)
    body = mw_node.body
    if not body:
        raise RuntimeError("MainWindow body is empty")

    first_item_start = _node_start_line(body[0])
    # Class header lines from `class MainWindow(...):` up to first body item
    class_header_lines = lines[mw_start - 1 : first_item_start - 1]

    chunks: list[tuple[bool, str]] = []  # (can_move_to_mixin, source_text)
    cursor = first_item_start - 1        # 0-based index
    for item in body:
        end_idx = item.end_lineno        # 0-based exclusive
        chunk_text = "".join(lines[cursor:end_idx])
        cursor = end_idx
        is_method = isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        is_dunder = is_method and item.name.startswith("__") and item.name.endswith("__")
        # Keep class attributes, docstring, and dunder methods (__init__, etc.) on MainWindow
        can_move = is_method and not is_dunder
        chunks.append((can_move, chunk_text))
    if cursor < mw_end:
        chunks.append((False, "".join(lines[cursor:mw_end])))

    # 3. Partition movable methods into balanced Mixin files (< TARGET_MAX_BYTES each)
    mixins: list[list[str]] = []
    cur_bucket: list[str] = []
    cur_bytes = 0
    kept_chunks: list[str] = []

    # Keep ~120 KB of core/early methods in MainWindow, move the rest into Mixins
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

    # 4. Write Mixin files
    mixin_imports: list[str] = []
    mixin_names: list[str] = []
    generated_files: list[Path] = [shared_path]

    for idx, bucket in enumerate(mixins, start=1):
        mod_name = f"main_window_part{idx}"
        cls_name = f"MainWindowPart{idx}Mixin"
        mixin_names.append(cls_name)
        mixin_imports.append(f"from .{mod_name} import {cls_name}\n")

        mixin_path = Path(f"app/{mod_name}.py")
        mixin_content = (
            "# -*- coding: utf-8 -*-\n"
            f'"""MainWindow Mixin Part {idx} (losslessly split from app/main_window.py)."""\n\n'
            "from __future__ import annotations\n\n"
            "from .main_window_shared import *  # noqa: F401,F403\n\n\n"
            f"class {cls_name}:\n"
            + "".join(bucket)
        )
        mixin_path.write_text(mixin_content, encoding="utf-8")
        generated_files.append(mixin_path)

    # 5. Rewrite class MainWindow(...) header to inherit from the new Mixins
    header_text = "".join(class_header_lines)
    target_sig = "class MainWindow("
    pos = header_text.find(target_sig)
    if pos == -1:
        raise RuntimeError("Could not locate 'class MainWindow(' in class header")
    insert_at = pos + len(target_sig)
    bases_prefix = ", ".join(mixin_names) + ", "
    new_header_text = header_text[:insert_at] + bases_prefix + header_text[insert_at:]

    new_main_content = (
        "# -*- coding: utf-8 -*-\n"
        '"""MainWindow entry module (reassembled from Mixin parts)."""\n\n'
        "from __future__ import annotations\n\n"
        "from .main_window_shared import *  # noqa: F401,F403\n"
        + "".join(mixin_imports)
        + "\n\n"
        + new_header_text
        + "".join(kept_chunks)
        + "".join(suffix_lines)
    )
    src_path.write_text(new_main_content, encoding="utf-8")
    generated_files.append(src_path)

    # 6. Verify syntax of all generated files
    for p in generated_files:
        py_compile.compile(str(p), doraise=True)
        print(f"{p}: {p.stat().st_size / 1024:.1f} KB [syntax OK]")


if __name__ == "__main__":
    main()
