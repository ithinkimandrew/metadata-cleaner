"""Path helpers shared by the CLI and GUI."""
from __future__ import annotations

import os
import stat

_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def path_key(p: str) -> str:
    """Case/sep-normalised identity key for a path."""
    return os.path.normcase(os.path.abspath(p))


def _is_reparse_point(p: str) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def clean_arg(raw) -> str:
    """Normalise a raw argv/IPC path (stray quotes, whitespace) to absolute."""
    p = str(raw).strip()
    # "%1" on a path ending in a backslash can leave a dangling quote
    p = p.strip('"').strip()
    if len(p) == 2 and p[1] == ":" and p[0].isalpha():
        p += "\\"  # bare drive "C:" would otherwise resolve to the drive's CWD
    return os.path.abspath(p) if p else ""


def expand_paths(paths) -> tuple[list[str], list[str]]:
    """Expand folders recursively into files (no symlink/junction following).

    Returns ``(files, missing)``; files are de-duplicated preserving order.
    """
    files: list[str] = []
    missing: list[str] = []
    seen: set[str] = set()

    def add(f: str) -> None:
        k = path_key(f)
        if k not in seen:
            seen.add(k)
            files.append(os.path.abspath(f))

    for raw in paths:
        p = clean_arg(raw)
        if not p:
            continue
        if os.path.isdir(p):
            for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
                dirnames[:] = sorted(
                    (d for d in dirnames if not _is_reparse_point(os.path.join(dirpath, d))),
                    key=str.lower,
                )
                for name in sorted(filenames, key=str.lower):
                    add(os.path.join(dirpath, name))
        elif os.path.isfile(p):
            add(p)
        else:
            missing.append(p)
    return files, missing
