"""本机项目目录校验与只读浏览:强制绝对路径且存在目录,realpath 规范化去重。"""

import os
from pathlib import Path


def validate_local_dir(path: str) -> str:
    """校验单个目录路径:非空、绝对路径(不展开 ~)、磁盘上确实是目录;返回 realpath。"""
    raw = path.strip()
    if not raw:
        raise ValueError("directory path must not be empty")
    if not os.path.isabs(raw):
        raise ValueError(f"directory path must be absolute: {raw}")
    if not os.path.isdir(raw):
        raise ValueError(f"directory does not exist: {raw}")
    return os.path.realpath(raw)


def validate_local_dirs(paths: list[str]) -> list[str]:
    """批量校验并规范化,保序去重。"""
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        norm = validate_local_dir(p)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def list_directories(path: str | None = None, show_hidden: bool = False) -> dict:
    """列出指定绝对目录下的直接子目录;path 为空默认返回 Home,无权限目录跳过。"""
    target = validate_local_dir(path) if path else os.path.realpath(str(Path.home()))
    cur = Path(target)
    parent = str(cur.parent) if cur.parent != cur else None
    dirs: list[dict[str, str]] = []
    try:
        with os.scandir(cur) as it:
            for entry in it:
                if not show_hidden and entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                dirs.append({"name": entry.name, "path": os.path.join(target, entry.name)})
    except PermissionError as e:
        raise ValueError(f"permission denied: {target}") from e
    dirs.sort(key=lambda d: d["name"].lower())
    return {"current": target, "parent": parent, "directories": dirs}
