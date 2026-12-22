"""冻结（PyInstaller）前后的资源路径解析。

两种运行形态
------------
* 源码运行：所有资源都在 outputs/ 下，即本文件的上两级目录；
* 打包运行：有两套目录需要区分
  - **程序目录** = exe 所在目录，用户可以往这里放模型 / 脚本 / 配置文件，可写；
  - **资源目录** = PyInstaller 的解包目录 ``sys._MEIPASS``，只读，随程序分发。

查找顺序统一为「程序目录优先、资源目录兜底」：用户把 ``models/yolov8n.pt``
放在 exe 旁边就能覆盖内置模型，不需要重新打包。
"""

from __future__ import annotations

import os
import sys


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> str:
    """程序目录：冻结时是 exe 所在目录，源码运行时是 outputs/。"""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def bundle_dir() -> str:
    """资源目录：冻结时是 _MEIPASS，源码运行时与程序目录相同。"""
    return getattr(sys, "_MEIPASS", app_dir())


def search_dirs() -> list[str]:
    """按优先级返回要搜索的根目录（去重）。"""
    first = app_dir()
    out = [first]
    second = bundle_dir()
    if os.path.normcase(second) != os.path.normcase(first):
        out.append(second)
    return out


def resource(*parts: str) -> str:
    """返回第一个存在的路径；都不存在时返回程序目录下的路径（便于报错/新建）。"""
    for base in search_dirs():
        path = os.path.join(base, *parts)
        if os.path.exists(path):
            return path
    return os.path.join(app_dir(), *parts)


def resource_dirs(*parts: str) -> list[str]:
    """返回所有存在的同级目录（程序目录在前），用于枚举模型 / 脚本。"""
    seen: set[str] = set()
    out: list[str] = []
    for base in search_dirs():
        path = os.path.join(base, *parts)
        key = os.path.normcase(path)
        if os.path.isdir(path) and key not in seen:
            seen.add(key)
            out.append(path)
    return out
