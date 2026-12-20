# SPDX-License-Identifier: Apache-2.0
"""Small file-system helpers shared by the scanner and the folder browser."""

from __future__ import annotations

import os

FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _attributes(entry: os.DirEntry) -> int:
    # On Windows, scandir already has the attributes cached, so this costs no extra disk access.
    return getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)


def is_link(entry: os.DirEntry) -> bool:
    """Symlink or Windows junction (e.g. 'C:\\Documents and Settings', 'Documents\\My Music').

    Junctions point at folders that exist elsewhere, so following them would count files twice
    (or loop), and Windows denies listing most of the built-in ones.
    `DirEntry.is_symlink()` doesn't see junctions before Python 3.12, hence the attribute check.
    """
    if entry.is_symlink():
        return True
    if hasattr(entry, "is_junction") and entry.is_junction():
        return True
    return bool(_attributes(entry) & FILE_ATTRIBUTE_REPARSE_POINT)


def is_hidden(entry: os.DirEntry) -> bool:
    """Hidden in Windows Explorer (e.g. AppData, ProgramData, System Volume Information)."""
    return bool(_attributes(entry) & (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM))


def friendly_os_error(exc: OSError) -> str:
    """A message for the web UI instead of '[WinError 5] Access is denied: ...'."""
    if isinstance(exc, PermissionError):
        return "No access: Windows protects this folder (or it belongs to another user)."
    if isinstance(exc, FileNotFoundError):
        return "This folder doesn't exist any more."
    if isinstance(exc, NotADirectoryError):
        return "This is not a folder."
    return f"Can't open this folder ({exc.strerror or exc})."
