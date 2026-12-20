# SPDX-License-Identifier: Apache-2.0
"""Walk a drive, send file details to the server and hash only what the server asks for."""

from __future__ import annotations

import logging
import os
import socket
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from . import hashing
from .client import ServerClient, ServerError
from .config import Config
from .fsutil import is_link
from .volumes import Volume, read_marker, write_marker

log = logging.getLogger(__name__)

BATCH = 500
CONTROL_SECONDS = 2.0


class ScanStopped(Exception):
    """The user pressed Stop in the web UI."""


class Controller:
    """Checks (at most every 2 s) whether the user paused or stopped this scan in the web UI."""

    def __init__(self, client: ServerClient, scan_id: int, progress: Callable[[str], None]):
        self.client, self.scan_id, self.progress = client, scan_id, progress
        self.last = time.monotonic()

    def _state(self) -> str:
        try:
            return self.client.scan_control(self.scan_id)
        except ServerError as exc:
            log.debug("Could not check pause/stop: %s", exc)
            return "run"

    def check(self) -> None:
        now = time.monotonic()
        if now - self.last < CONTROL_SECONDS:
            return
        self.last = now
        state = self._state()
        if state == "pause":
            self.progress("Paused. Waiting for Resume or Stop in the web UI...")
            while state == "pause":
                time.sleep(CONTROL_SECONDS)
                state = self._state()
            if state == "run":
                self.progress("Resumed")
            self.last = time.monotonic()
        if state == "stop":
            raise ScanStopped("Stopped by the user")


@dataclass
class ScanResult:
    volume: Volume
    files_seen: int
    files_removed: int
    groups_on_volume: int
    new_groups: int
    errors: int
    seconds: float


def walk(volume_root: str, rel_roots: list[str], cfg: Config, on_error: Callable[[], None]) -> Iterator[dict]:
    """Yield {path, size, mtime} for every regular file under the given roots.

    Paths are relative to the volume root with "/" separators. Symlinks/junctions are skipped.
    """
    excludes = {e.casefold() for e in cfg.exclude_dirs}
    for rel_root in rel_roots or [""]:
        start = os.path.join(volume_root, *rel_root.split("/")) if rel_root else volume_root
        stack = [start]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    entries = list(it)
            except OSError as exc:
                log.debug("Cannot list %s: %s", current, exc)
                on_error()
                continue
            for entry in entries:
                try:
                    if is_link(entry):  # symlinks and Windows junctions: never followed
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.casefold() not in excludes:
                            stack.append(entry.path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    on_error()
                    continue
                if st.st_size < cfg.min_size:
                    continue
                rel = os.path.relpath(entry.path, volume_root).replace(os.sep, "/")
                yield {"path": rel, "size": st.st_size, "mtime": round(st.st_mtime, 3)}


def _reachable_root(item: dict) -> str | None:
    """The drive's last known mount point, if it is still that same drive ON THIS PC.

    A drive of another PC may have a letter that also exists here (C:\\), so drives last seen
    on another PC are never read; that PC's agent hashes them instead (hash_requests).
    """
    if item.get("volume_host") and item["volume_host"] != socket.gethostname():
        return None
    root = item.get("mount_point")
    if not root or not os.path.isdir(root):
        return None
    if item["volume_kind"] == "removable":
        marker = read_marker(root)
        if not marker or marker.get("uuid") != item["volume_uuid"]:
            return None  # a different stick now has that drive letter
    return root


def verify_peers(client: ServerClient, peers: list[dict], progress: Callable[[str], None]) -> int:
    by_volume: dict[str, list[dict]] = defaultdict(list)
    for item in peers:
        by_volume[item["volume_uuid"]].append(item)
    done = 0
    for volume_uuid, items in by_volume.items():
        root = _reachable_root(items[0])
        if root is None:
            continue
        hashes = []
        for item in items:
            path = os.path.join(root, *item["path"].split("/"))
            try:
                st = os.stat(path)
                if st.st_size != item["size"] or abs(st.st_mtime - item["mtime"]) > 0.01:
                    continue  # changed since it was indexed; its own rescan will catch it
                hashes.append({"path": item["path"], "full_hash": hashing.full_hash(path)})
            except OSError:
                continue
            if len(hashes) >= BATCH:
                client.add_volume_hashes(volume_uuid, hashes)
                done += len(hashes)
                hashes = []
        if hashes:
            client.add_volume_hashes(volume_uuid, hashes)
            done += len(hashes)
    if done:
        progress(f"verified {done} matching files on other drives")
    return done


def scan_volume(
    client: ServerClient,
    volume: Volume,
    rel_roots: list[str],
    cfg: Config,
    progress: Callable[[str], None] = lambda msg: None,
) -> ScanResult:
    started = time.monotonic()
    errors = 0

    def count_error():
        nonlocal errors
        errors += 1

    registered = client.register(volume.payload())
    if registered["name"] != volume.name:
        # The drive was renamed in the web UI: keep the marker on the drive in sync.
        volume.name = registered["name"]
        if volume.kind == "removable" and volume.marker_writable:
            write_marker(volume.root, volume.uuid, volume.name)

    scan_id = client.start_scan(volume.uuid, rel_roots)
    ctl = Controller(client, scan_id, progress)
    try:
        abs_path = lambda rel: os.path.join(volume.root, *rel.split("/"))  # noqa: E731
        sizes: dict[str, int] = {}
        pending_hashes: list[dict] = []
        seen = 0

        def flush_hashes(force: bool = False):
            nonlocal pending_hashes
            if pending_hashes and (force or len(pending_hashes) >= BATCH):
                client.add_hashes(scan_id, pending_hashes)
                pending_hashes = []

        def send(batch: list[dict]):
            need = client.add_files(scan_id, batch)
            for rel in need:
                ctl.check()
                try:
                    partial, full = hashing.partial_hash(abs_path(rel), sizes[rel])
                except OSError:
                    count_error()
                    continue
                pending_hashes.append({"path": rel, "partial_hash": partial, "full_hash": full})
                flush_hashes()

        # Step 1+2: send metadata; hash the first/last 64 KB of new or changed files.
        batch: list[dict] = []
        for meta in walk(volume.root, rel_roots, cfg, count_error):
            ctl.check()
            batch.append(meta)
            sizes[meta["path"]] = meta["size"]
            seen += 1
            if len(batch) >= BATCH:
                send(batch)
                batch = []
                sizes.clear()
                progress(f"{volume.name}: {seen} files indexed")
        if batch:
            send(batch)
        flush_hashes(force=True)
        sizes.clear()

        # Step 3: full hash only for files the server says might be duplicates.
        need_full = client.candidates(scan_id)
        for i, rel in enumerate(need_full, 1):
            try:
                ctl.check()
                pending_hashes.append(
                    {"path": rel, "full_hash": hashing.full_hash(abs_path(rel), on_chunk=ctl.check)}
                )
            except OSError:
                count_error()
                continue
            flush_hashes()
            if i % 100 == 0:
                progress(f"{volume.name}: verified {i}/{len(need_full)} possible duplicates")
        flush_hashes(force=True)

        # Step 4: confirm matches against files on other drives that are reachable right now
        # (PC folders, other plugged-in USB drives). Offline drives stay "unconfirmed".
        verify_peers(client, client.peer_candidates(scan_id), progress)

        # If the drive was unplugged during the scan, don't let the server treat every file
        # it didn't see as deleted.
        check_marker = volume.kind == "removable" and volume.marker_writable
        marker = (read_marker(volume.root) or {}) if check_marker else {}
        if not os.path.isdir(volume.root) or (check_marker and marker.get("uuid") != volume.uuid):
            raise OSError(f"{volume.name} was disconnected during the scan; results were not saved")
        summary = client.finish(scan_id, errors)
    except BaseException as exc:
        # Stop button, unplugged drive, Ctrl+C, server error...: release the server's
        # "scan running" lock. Nothing is removed from the index for an unfinished scan.
        try:
            client.abort(scan_id, stopped=isinstance(exc, ScanStopped))
        except ServerError:
            pass
        raise
    return ScanResult(
        volume=volume,
        files_seen=summary["files_seen"],
        files_removed=summary["files_removed"],
        groups_on_volume=summary["groups_on_this_volume"],
        new_groups=summary["new_groups"],
        errors=errors,
        seconds=time.monotonic() - started,
    )


def hash_requested(client: ServerClient, volume, files: list[dict]) -> int:
    """Full-hash files on one of our drives that might duplicate files elsewhere (server request)."""
    hashes = []
    for f in files:
        path = os.path.join(volume.root, *f["path"].split("/"))
        try:
            st = os.stat(path)
            if st.st_size != f["size"] or abs(st.st_mtime - f["mtime"]) > 0.01:
                continue  # changed since the scan; the next scan handles it
            hashes.append({"path": f["path"], "full_hash": hashing.full_hash(path)})
        except OSError:
            continue
    if hashes:
        client.add_volume_hashes(volume.uuid, hashes, rebuild=True)
    return len(hashes)
