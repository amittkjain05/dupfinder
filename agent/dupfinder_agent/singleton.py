# SPDX-License-Identifier: Apache-2.0
"""Make sure only one `dupfinder-agent watch` runs per user, so scans never run twice."""

from __future__ import annotations

import os
from pathlib import Path


class AlreadyRunning(RuntimeError):
    pass


class _Lock:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(path, "a+")  # noqa: SIM115 - held for the process lifetime
        try:
            if os.name == "nt":  # pragma: no cover
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.fh.close()
            raise AlreadyRunning from exc

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.fh.close()  # closing the file releases the lock


def single_instance(path: Path) -> _Lock:
    return _Lock(path)
