"""Seed a task workspace from an existing project folder.

The copy is deliberately narrow: regular files only, symlinks are skipped
rather than followed, every ``.git`` directory is left behind, and anything
inside the harness data directory is excluded so a task can never copy the
store, its endpoint record or another task's workspace into itself. A project
that is too large is refused instead of copied.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

MAX_PROJECT_FILES = 2000
MAX_PROJECT_BYTES = 20 * 1024 * 1024
SKIP_DIRS = {".git"}
SKIP_FILES = {".git"}


class ProjectError(RuntimeError):
    pass


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def prepare_project(source: str | Path, data_dir: str | Path) -> str:
    """Validate a project folder and return its resolved path."""
    text = str(source or "").strip()
    if not text:
        raise ProjectError("the project folder is empty")
    path = Path(text).expanduser()
    try:
        path = path.resolve(strict=True)
    except OSError as exc:
        raise ProjectError(f"project folder not found: {path}") from exc
    if not path.is_dir():
        raise ProjectError(f"project is not a folder: {path}")
    data = Path(data_dir).expanduser().resolve()
    if _inside(path, data):
        raise ProjectError(
            "the project folder is inside the harness data directory; "
            "point at your own code instead"
        )
    return str(path)


def seed_workspace(
    root: str | Path,
    source: str | Path,
    *,
    data_dir: str | Path,
    max_files: int = MAX_PROJECT_FILES,
    max_bytes: int = MAX_PROJECT_BYTES,
) -> dict:
    """Copy a project folder into an empty task workspace.

    Returns a report (``source``, ``files``, ``bytes``, ``skipped``) that the
    task event log and result can show. Nothing outside the source folder is
    read: symlinks are skipped, never followed.
    """
    resolved = Path(prepare_project(source, data_dir))
    data = Path(data_dir).expanduser().resolve()
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)

    files = 0
    total = 0
    skipped = 0
    for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
        current = Path(dirpath)
        keep = []
        for name in sorted(dirnames):
            child = current / name
            if name in SKIP_DIRS or child.is_symlink():
                skipped += 1
                continue
            try:
                child_resolved = child.resolve()
            except OSError:
                skipped += 1
                continue
            if _inside(child_resolved, data):
                skipped += 1
                continue
            keep.append(name)
        dirnames[:] = keep

        for name in sorted(filenames):
            path = current / name
            if name in SKIP_FILES or path.is_symlink() or not path.is_file():
                skipped += 1
                continue
            try:
                target_stat = path.stat()
                if _inside(path.resolve(), data):
                    skipped += 1
                    continue
            except OSError:
                skipped += 1
                continue
            if files + 1 > max_files or total + target_stat.st_size > max_bytes:
                raise ProjectError(
                    f"the project is larger than one task may copy "
                    f"({max_files} files, {max_bytes // (1024 * 1024)} MB); "
                    "point at a smaller folder"
                )
            target = root / path.relative_to(resolved)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
            except OSError as exc:
                raise ProjectError(
                    f"could not copy {path.relative_to(resolved)}: {exc}"
                ) from exc
            files += 1
            total += target_stat.st_size

    return {
        "source": str(resolved),
        "files": files,
        "bytes": total,
        "skipped": skipped,
    }
