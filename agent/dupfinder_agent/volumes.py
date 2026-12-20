# SPDX-License-Identifier: Apache-2.0
"""Stable drive identity.

USB drives:   a marker file `.dupfinder/volume.json` at the drive root holds a UUID and the
              friendly name, so the drive is recognised whatever letter Windows gives it.
              If the drive is read-only, a UUID is derived from serial + label + capacity.
Fixed drives: the UUID is kept in the agent's config folder, keyed by the volume serial
              (writing to C:\\ would need admin rights).
"""

from __future__ import annotations

import json
import os
import socket
import uuid as uuidlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import winapi
from .config import config_dir

MARKER_DIR = ".dupfinder"
MARKER_FILE = "volume.json"
NAMESPACE = uuidlib.UUID("6f1c3c1e-5d0b-4d6e-9a53-2f1f0b0d5c11")


@dataclass
class Volume:
    uuid: str
    name: str
    kind: str  # "fixed" | "removable"
    root: str  # where it's mounted now, e.g. "E:\\"
    serial: str | None = None
    label: str | None = None
    total_bytes: int | None = None
    marker_writable: bool = True

    def payload(self) -> dict:
        return {
            "uuid": self.uuid,
            "name": self.name,
            "kind": self.kind,
            "serial": self.serial,
            "label": self.label,
            "host": socket.gethostname(),
            "total_bytes": self.total_bytes,
            "mount_point": self.root,
        }


def _marker_path(root: str) -> Path:
    return Path(root) / MARKER_DIR / MARKER_FILE


def read_marker(root: str) -> dict | None:
    try:
        data = json.loads(_marker_path(root).read_text(encoding="utf-8"))
        uuidlib.UUID(data["uuid"])
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_marker(root: str, volume_uuid: str, name: str) -> bool:
    path = _marker_path(root)
    try:
        path.parent.mkdir(exist_ok=True)
        winapi.hide(str(path.parent))
        existing = read_marker(root) or {}
        data = {
            "app": "dupfinder",
            "format": 1,
            "uuid": volume_uuid,
            "name": name,
            "created_at": existing.get("created_at")
            or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def default_usb_name(label: str | None, serial: str | None) -> str:
    if label:
        return label
    return f"USB-{serial}" if serial else "USB drive"


def identify_marked(
    root: str,
    kind: str = "removable",
    serial: str | None = None,
    label: str | None = None,
    total_bytes: int | None = None,
    name: str | None = None,
) -> Volume:
    """Identify a drive (or any folder treated as a drive) by its marker file, creating it if needed."""
    marker = read_marker(root)
    if marker:
        return Volume(
            marker["uuid"], marker.get("name") or name or "USB drive", kind, root, serial, label, total_bytes
        )
    new_name = name or default_usb_name(label, serial)
    new_uuid = str(uuidlib.uuid4())
    if write_marker(root, new_uuid, new_name):
        return Volume(new_uuid, new_name, kind, root, serial, label, total_bytes)
    # Read-only media: fall back to a deterministic ID.
    derived = str(uuidlib.uuid5(NAMESPACE, f"{serial}|{label}|{total_bytes}"))
    return Volume(derived, new_name, kind, root, serial, label, total_bytes, marker_writable=False)


def identify_drive(drive: winapi.DriveInfo) -> Volume:
    if drive.is_portable:
        return identify_marked(drive.root, "removable", drive.serial, drive.label, drive.total_bytes)
    return identify_fixed(drive.root, drive.serial, drive.label, drive.total_bytes)


def _fixed_registry() -> Path:
    return config_dir() / "fixed_volumes.json"


def identify_fixed(root: str, serial: str | None, label: str | None, total: int | None) -> Volume:
    reg_path = _fixed_registry()
    try:
        registry = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        registry = {}
    key = serial or f"{socket.gethostname()}:{root}"
    entry = registry.get(key)
    if entry is None:
        letter = root.rstrip("\\/") or root
        entry = {"uuid": str(uuidlib.uuid4()), "name": f"{socket.gethostname()} {letter}"}
        registry[key] = entry
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        reg_path.write_text(json.dumps(registry, indent=2), encoding="utf-8")
    return Volume(entry["uuid"], entry["name"], "fixed", root, serial, label, total)


def fixed_volume_for_path(folder: str) -> tuple[Volume, str]:
    """Return the fixed volume containing `folder` and the folder path relative to its root."""
    folder = os.path.abspath(folder)
    if winapi.IS_WINDOWS:  # pragma: no cover
        drive_letter, _ = os.path.splitdrive(folder)
        info = winapi.drive_for_letter(drive_letter)
        if info is None:
            raise ValueError(f"Drive {drive_letter} is not available")
        root = info.root
        volume = identify_drive(info)
    else:
        root = "/"
        volume = identify_fixed(root, None, None, None)
    rel = os.path.relpath(folder, root).replace(os.sep, "/")
    return volume, "" if rel == "." else rel
