"""Lossless splitter runner for refactor/split-monoliths (run 2)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _run_main_window_split() -> None:
    if Path("app/main_window_shared.py").exists():
        print("app/main_window.py already split; skipping.")
        return
    subprocess.run([sys.executable, "tools/split_main_window.py"], check=True)
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        check=True,
    )
    files = [
        "app/main_window.py",
        "app/main_window_shared.py",
        *[str(p) for p in sorted(Path("app").glob("main_window_part*.py"))],
    ]
    subprocess.run(["git", "add", *files], check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if diff.returncode != 0:
        subprocess.run(
            ["git", "commit", "-m", "refactor: split app/main_window.py into <200KB mixin modules"],
            check=True,
        )
        subprocess.run(["git", "push", "origin", "refactor/split-monoliths"], check=True)


def main() -> None:
    if not Path("examples/fullmap_patrol_fsm.py").exists():
        raise RuntimeError("examples/fullmap_patrol_fsm.py missing")
    _run_main_window_split()


if __name__ == "__main__":
    main()
