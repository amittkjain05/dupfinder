# SPDX-License-Identifier: Apache-2.0
"""Safe deletion: duplicate copies are *moved* into a DupFinder trash folder on the same drive.

Safety rules, checked immediately before every move:
  * the drive is connected and really is the drive we think it is (marker UUID for USB drives);
  * the copy the user chose to KEEP is reachable right now and still has the expected content;
  * the copy to delete still has the expected size and content (full BLAKE3 hash);
  * the server accepted "in_progress" together with the planned trash path. If the user
    cancelled meanwhile, the server refuses and the file is not touched.

A move within one drive is a rename, which never copies data. If the drive is unplugged
half-way, the item stays "in_progress" with its planned trash path. When the drive comes
back, `reconcile` looks at both locations and finishes or resets the item:

    original   trash copy   ->  result
    missing    present          trashed   (the move had completed)
    present    missing          retried   (the move never happened)
    present    present          retried with a new trash name (the trash copy is left alone)
    missing    missing          missing   (someone removed it outside DupFinder)

Every move is also appended to `.dupfinder/trash/journal.jsonl` on that drive, so files can
be traced (and restored by hand) even without the server.

Recycle Bin fallback: the trash folder always lives at the drive root (`X:\\.dupfinder\\trash`).
If it can't be created there (e.g. C:\\ without admin rights), the copy goes to the Windows
Recycle Bin instead, on PC and USB drives alike. The item is then "recycled" and is restored
from the Recycle Bin, not from DupFinder. Drives without a Recycle Bin (USB sticks, SD cards)
would delete permanently, so there nothing is deleted and the item fails with an explanation.
For an interrupted Recycle Bin move the planned trash path is the marker `recycle-bin:`:
original missing -> recycled, original present -> retried.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from . import hashing, winapi
from .client import Conflict, ServerClient, ServerError
from .volumes import MARKER_DIR, Volume, read_marker

log = logging.getLogger(__name__)

TRASH = "trash"
RECYCLE = "recycle-bin:"  # trash_path value meaning "sent to the Windows Recycle Bin"


class UnsafePath(ValueError):
    """A path from the server that would point outside the drive (or outside the trash)."""


def to_abs(root: str, rel: str) -> str:
    """Drive-relative '/'-separated path -> absolute path, refusing anything outside `root`.

    Paths come from the server, so a compromised server or paired PC must not be able to make
    this agent touch files outside the drive (e.g. '../../Windows' or 'D:/other').
    """
    parts = rel.split("/")
    if any(part == ".." for part in parts):
        raise UnsafePath(f"Refusing path with '..': {rel!r}")
    base = os.path.abspath(root)
    path = os.path.abspath(os.path.join(base, *parts))
    try:
        inside = os.path.commonpath([base, path]) == base
    except ValueError:  # different drives on Windows
        inside = False
    if not inside:
        raise UnsafePath(f"Refusing path outside the drive: {rel!r}")
    return path


def trash_abs(root: str, trash_rel: str) -> str:
    """Like to_abs, but the path must be inside the drive's DupFinder trash folder."""
    if not trash_rel.startswith(f"{MARKER_DIR}/{TRASH}/"):
        raise UnsafePath(f"Refusing trash path outside {MARKER_DIR}/{TRASH}: {trash_rel!r}")
    return to_abs(root, trash_rel)


class Locator:
    """Finds where a drive is mounted right now, verifying USB drives by their marker."""

    def __init__(self, mounted: dict[str, Volume]):
        self.mounted = mounted

    def root(self, uuid: str, kind: str, mount_point: str | None = None) -> str | None:
        # Only drives connected to THIS PC count. (A drive of another PC may have the same
        # letter here, e.g. C:\, so its last mount point must not be trusted.)
        vol = self.mounted.get(uuid)
        candidate = vol.root if vol else None
        if not candidate or not os.path.isdir(candidate):
            return None
        if kind == "removable":
            marker = read_marker(candidate)
            if not marker or marker.get("uuid") != uuid:
                return None  # a different stick now has that drive letter
        return candidate


@dataclass
class Outcome:
    status: str  # what we reported, or "skipped"
    message: str | None = None


def _file_matches(path: str, size: int, full_hash: str) -> tuple[bool, str]:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False, "missing"
    if st.st_size != size:
        return False, "its size changed"
    if hashing.full_hash(path) != full_hash:
        return False, "its content changed"
    return True, "ok"


def _trash_base(root: str) -> str:
    """The DupFinder trash lives at the drive root. Raises OSError if it can't be created there."""
    marker_dir = to_abs(root, MARKER_DIR)
    os.makedirs(os.path.join(marker_dir, TRASH), exist_ok=True)
    winapi.hide(marker_dir)
    return MARKER_DIR


def plan_trash_path(root: str, item: dict, attempt: int = 0) -> str:
    """Relative path inside the drive, e.g. '.dupfinder/trash/42/photo.jpg'."""
    base = _trash_base(root)
    folder = str(item["id"]) if attempt == 0 else f"{item['id']}-{attempt}"
    name = item["path"].rsplit("/", 1)[-1]
    return f"{base}/{TRASH}/{folder}/{name}"


def journal(root: str, trash_rel: str, entry: dict) -> None:
    trash_dir = to_abs(root, trash_rel.split(f"/{TRASH}/")[0] + f"/{TRASH}")
    entry = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    try:
        with open(os.path.join(trash_dir, "journal.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError as exc:
        log.warning("Could not write trash journal: %s", exc)


class Deleter:
    def __init__(self, client: ServerClient, locator: Locator):
        self.client = client
        self.locator = locator

    def _report(self, item: dict, status: str, **fields) -> Outcome:
        try:
            self.client.update_item(item["id"], status, **fields)
        except Conflict as exc:
            log.info("Item %s: server refused %s (%s)", item["id"], status, exc)
            return Outcome("skipped", str(exc))
        return Outcome(status, fields.get("message"))

    # -------------------------------------------------------------- delete
    def process(self, item: dict) -> Outcome:
        if item["status"] in ("restore_pending",):
            return self.restore(item)
        if item["status"] in ("purge_pending",):
            return self.purge(item)

        root = self.locator.root(item["volume_uuid"], item["volume_kind"])
        if root is None:
            return Outcome("skipped", "drive not connected")
        src = to_abs(root, item["path"])
        attempt = 0

        if item.get("trash_path") == RECYCLE:
            # An earlier attempt was sending it to the Recycle Bin when it was interrupted.
            if not os.path.exists(src):
                return self._report(
                    item, "recycled", message="Completed after the drive was reconnected (in the Recycle Bin)"
                )
        elif item.get("trash_path"):
            # A previous attempt may have been interrupted: check where the file is.
            dst = trash_abs(root, item["trash_path"])
            src_there, dst_there = os.path.exists(src), os.path.exists(dst)
            if not src_there and dst_there:
                journal(root, item["trash_path"], {"id": item["id"], "action": "move-confirmed"})
                return self._report(item, "trashed", message="Completed after the drive was reconnected")
            if not src_there and not dst_there:
                return self._report(item, "missing", message="The file was removed outside DupFinder")
            if src_there and dst_there:
                attempt = 1 + int(time.time()) % 1000  # keep the earlier trash copy untouched

        # The copy we keep must be reachable and intact *now*.
        keep_root = self.locator.root(
            item["keep_volume_uuid"], item["keep_volume_kind"], item.get("keep_mount_point")
        )
        if keep_root is not None:
            ok, why = _file_matches(to_abs(keep_root, item["keep_path"]), item["size"], item["full_hash"])
            if not ok:
                return self._report(item, "failed", message=f"Not deleted: the copy you keep is {why}")
        elif not item.get("keep_verified"):
            # The kept copy is on a drive this PC can't see (unplugged, or on another PC). The PC
            # that has it must confirm it's intact first (see verify_keep).
            where = item.get("keep_host") or "the other PC"
            msg = (
                f"Waiting for {where} to confirm the copy you keep "
                "(its agent must be running and the drive connected)"
            )
            if item["status"] == "in_progress" or item.get("message") != msg:
                self._report(item, "pending", message=msg)
            return Outcome("skipped", msg)

        ok, why = _file_matches(src, item["size"], item["full_hash"])
        if not ok:
            status = "missing" if why == "missing" else "failed"
            return self._report(item, status, message=f"Not deleted: the file is {why} since the scan")

        try:
            trash_rel = plan_trash_path(root, item, attempt)
        except OSError as exc:
            return self._recycle(item, root, src, exc)
        # Record the plan first; the server refuses if the user cancelled meanwhile.
        if self._report(item, "in_progress", trash_path=trash_rel).status != "in_progress":
            return Outcome("skipped", "cancelled")
        journal(
            root,
            trash_rel,
            {
                "id": item["id"],
                "action": "move",
                "from": item["path"],
                "to": trash_rel,
                "hash": item["full_hash"],
            },
        )
        dst = to_abs(root, trash_rel)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)  # same drive: a rename, never a copy
        except OSError as exc:
            if os.path.exists(src) and not os.path.exists(dst):
                return self._report(item, "pending", message=f"Interrupted, will retry: {exc}")
            log.warning("Move of %s interrupted (%s); will check again on reconnect", src, exc)
            return Outcome("skipped", str(exc))
        try:
            return self._report(item, "trashed", trash_path=trash_rel)
        except ServerError as exc:
            # Moved, but the server didn't hear about it: reconcile fixes this next time.
            log.warning("Moved %s but could not report it: %s", src, exc)
            return Outcome("skipped", str(exc))

    def _recycle(self, item: dict, root: str, src: str, why: OSError) -> Outcome:
        """Fallback when the drive-root trash folder can't be created: use the Windows Recycle Bin."""
        if not winapi.recycle_bin_available(root):
            return self._report(
                item,
                "failed",
                message=(
                    f"Not deleted: couldn't create the DupFinder trash folder at the root of {root} ({why}), "
                    "and this drive has no Windows Recycle Bin, so deleting would be permanent."
                ),
            )
        if self._report(item, "in_progress", trash_path=RECYCLE).status != "in_progress":
            return Outcome("skipped", "cancelled")
        try:
            winapi.recycle(src)
        except OSError as exc:
            if os.path.exists(src):
                return self._report(item, "pending", message=f"Recycle Bin move failed, will retry: {exc}")
            log.warning("Recycling %s interrupted (%s); will check again on reconnect", src, exc)
            return Outcome("skipped", str(exc))
        log.info("Moved %s to the Recycle Bin (trash folder not available: %s)", src, why)
        try:
            return self._report(item, "recycled", message="Moved to the Windows Recycle Bin")
        except ServerError as exc:
            log.warning("Recycled %s but could not report it: %s", src, exc)
            return Outcome("skipped", str(exc))

    def verify_keep(self, item: dict) -> Outcome:
        """Another PC wants to delete its copy; the kept copy is on one of OUR drives: check it."""
        root = self.locator.root(item["keep_volume_uuid"], item["keep_volume_kind"])
        if root is None:
            return Outcome("skipped", "kept copy's drive not connected here")
        ok, why = _file_matches(to_abs(root, item["keep_path"]), item["size"], item["full_hash"])
        self.client.keep_check(item["id"], ok, None if ok else f"is {why}")
        return Outcome("verified" if ok else "failed", why)

    # -------------------------------------------------------------- restore / purge
    def restore(self, item: dict) -> Outcome:
        root = self.locator.root(item["volume_uuid"], item["volume_kind"])
        if root is None:
            return Outcome("skipped", "drive not connected")
        if not item.get("trash_path"):
            return self._report(item, "missing", message="No trash copy recorded")
        try:
            src, dst = to_abs(root, item["path"]), trash_abs(root, item["trash_path"])
        except UnsafePath as exc:
            log.warning("Item %s: %s", item["id"], exc)
            return self._report(item, "missing", message=str(exc))
        src_there, dst_there = os.path.exists(src), os.path.exists(dst)
        if src_there and not dst_there:
            return self._report(item, "restored", message="Already back in place")
        if not src_there and not dst_there:
            return self._report(item, "missing", message="The trash copy no longer exists")
        if src_there and dst_there:
            return self._report(item, "trashed", message="Not restored: another file now has that name")
        try:
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.rename(dst, src)
        except OSError as exc:
            return Outcome("skipped", str(exc))
        journal(root, item["trash_path"], {"id": item["id"], "action": "restore", "to": item["path"]})
        _remove_empty_dirs(os.path.dirname(dst))
        partial = None
        try:
            partial, _ = hashing.partial_hash(src, item["size"])
        except OSError:
            pass
        return self._report(item, "restored", partial_hash=partial)

    def purge(self, item: dict) -> Outcome:
        root = self.locator.root(item["volume_uuid"], item["volume_kind"])
        if root is None:
            return Outcome("skipped", "drive not connected")
        if not item.get("trash_path"):
            return self._report(item, "missing", message="No trash copy recorded")
        try:
            dst = trash_abs(root, item["trash_path"])
        except UnsafePath as exc:
            log.warning("Item %s: %s", item["id"], exc)
            return self._report(item, "missing", message=str(exc))
        try:
            if os.path.exists(dst):
                os.remove(dst)
        except OSError as exc:
            return Outcome("skipped", str(exc))
        journal(root, item["trash_path"], {"id": item["id"], "action": "purge"})
        _remove_empty_dirs(os.path.dirname(dst))
        return self._report(item, "purged")


def _remove_empty_dirs(folder: str) -> None:
    """Remove the per-item folder (e.g. .dupfinder/trash/42) once it's empty."""
    try:
        if os.path.isdir(folder) and not os.listdir(folder):
            os.rmdir(folder)
    except OSError:
        pass
