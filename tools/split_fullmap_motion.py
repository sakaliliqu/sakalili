"""Lossless splitter runner for refactor/split-monoliths (run 3: demo_follow_me)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _run_demo_follow_me_split() -> None:
    if Path("examples/demo_follow_me_part1.py").exists():
        print("examples/demo_follow_me.py already split; skipping.")
        return
    subprocess.run([sys.executable, "tools/split_demo_follow_me.py"], check=True)
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        check=True,
    )
    files = [
        "examples/demo_follow_me.py",
        *[str(p) for p in sorted(Path("examples").glob("demo_follow_me_*.py"))],
    ]
    subprocess.run(["git", "add", *files], check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if diff.returncode != 0:
        subprocess.run(
            ["git", "commit", "-m", "refactor: split examples/demo_follow_me.py into <200KB modules"],
            check=True,
        )
        subprocess.run(["git", "push", "origin", "refactor/split-monoliths"], check=True)


def main() -> None:
    _run_demo_follow_me_split()


if __name__ == "__main__":
    main()
