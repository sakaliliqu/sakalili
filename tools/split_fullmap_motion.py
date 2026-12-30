"""Lossless splitter runner for refactor/split-monoliths (Phase 2: semantic demo_follow_me)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> None:
    if Path("examples/demo_follow_me_core.py").exists():
        print("examples/demo_follow_me.py already semantically split; skipping.")
        return
    subprocess.run([sys.executable, "tools/semantic_split_demo_follow_me.py"], check=True)
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        check=True,
    )
    old_parts = sorted(Path("examples").glob("demo_follow_me_part*.py"))
    if old_parts:
        subprocess.run(["git", "rm", "-f", *[str(p) for p in old_parts]], check=True)
    new_files = sorted(Path("examples").glob("demo_follow_me*.py"))
    subprocess.run(["git", "add", *[str(p) for p in new_files]], check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if diff.returncode != 0:
        subprocess.run(
            ["git", "commit", "-m", "refactor: semantically split examples/demo_follow_me.py into feature modules"],
            check=True,
        )
        subprocess.run(["git", "push", "origin", "refactor/split-monoliths"], check=True)


if __name__ == "__main__":
    main()
