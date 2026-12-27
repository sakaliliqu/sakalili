"""Lossless splitter runner for refactor/split-monoliths (Phase 2: semantic main_window)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> None:
    if Path("app/main_window_ui.py").exists():
        print("app/main_window.py already semantically split; skipping.")
        return
    subprocess.run([sys.executable, "tools/semantic_split_main_window.py"], check=True)
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        check=True,
    )
    old_parts = sorted(Path("app").glob("main_window_part*.py"))
    if old_parts:
        subprocess.run(["git", "rm", "-f", *[str(p) for p in old_parts]], check=True)
    new_files = sorted(Path("app").glob("main_window*.py"))
    subprocess.run(["git", "add", *[str(p) for p in new_files]], check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if diff.returncode != 0:
        subprocess.run(
            ["git", "commit", "-m", "refactor: semantically split app/main_window.py into ui/capture/minimap/script/io mixins"],
            check=True,
        )
        subprocess.run(["git", "push", "origin", "refactor/split-monoliths"], check=True)


if __name__ == "__main__":
    main()
