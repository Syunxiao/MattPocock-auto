"""Canonical source inventory used by coordinator and evidence captures."""
from __future__ import annotations
import hashlib
import os
from pathlib import Path

IGNORED_DIRECTORIES = {'.git', '.auto-development', 'node_modules', '__pycache__', '.next', 'coverage', 'test-results'}
IGNORED_SUFFIXES = {'.pyc', '.log', '.tsbuildinfo'}

def source_snapshot(root: Path) -> dict[str, str]:
    root = root.resolve()
    result: dict[str, str] = {}
    for directory, directories, files in os.walk(root, followlinks=False):
        base = Path(directory)
        directories[:] = sorted(name for name in directories if name not in IGNORED_DIRECTORIES and not (base / name).is_symlink())
        for name in sorted(files):
            file = base / name
            if file.is_symlink() or file.suffix in IGNORED_SUFFIXES:
                continue
            result[file.relative_to(root).as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
    return dict(sorted(result.items()))
