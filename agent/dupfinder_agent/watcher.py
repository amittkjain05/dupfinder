# SPDX-License-Identifier: Apache-2.0
"""Background loop: detect drives and do the work requested in the web UI.

* PC drives are registered at start-up so you can pick folders on them in the web UI.
* When a USB drive is plugged in it is registered and a notification is shown. Nothing is
  scanned until you press "Scan" in the web UI.
* Scans and deletions run one at a time on a single worker thread, so two scans can never
  run at once. Folder browsing is answered straight away, even while a scan runs.
"""

from __future__ import annotations

import logging
import os
import queue
import socket
import threading
import time

from . import notify, winapi
from .client import Conflict, ServerClient, ServerError
from .config import Config
from .fsutil import friendly_os_error, is_hidden, is_link
from .scanner import ScanStopped, hash_requested, scan_volume
from .trash import Deleter, Locator, UnsafePath, to_abs
from .volumes import MARKER_DIR, Volume, identify_drive

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 10
WAIT_RETRY_SECONDS = 60


def list_subfolders(root: str, rel: str, cfg: Config) -> list[str]:
    path = to_abs(root, rel) if rel else root
    excludes = {e.casefold() for e in cfg.exclude_dirs} | {MARKER_DIR}
    names = []
    with os.scandir(path) as it:
        for entry in it:
            try:
                # Junctions such as "Documents and Settings" and hidden/system folders are
                # skipped, like Windows Explorer does by default.
                if not entry.is_dir(follow_symlinks=False) or is_link(entry) or is_hidden(entry):
                    continue
            except OSError:
                continue
            if entry.name.casefold() in excludes or entry.name.startswith("$"):
                continue
            names.append(entry.name)
    return names


class Watcher:
    def __init__(self, cfg: Config, client: ServerClient):
        self.cfg = cfg
        self.client = client
        self.host = socket.gethostname()
        self.mounted: dict[str, Volume] = {}  # uuid -> volume (PC drives + USB drives)
        self.letters: dict[str, str] = {}  # drive letter -> uuid
        self.jobs: queue.Queue[tuple[str, object]] = queue.Queue()
        self.queued: set[str] = set()  # job keys waiting or running
        self.retry_after: dict[int | str, float] = {}  # job key or delete item id -> time
        self.waiting_keep: set[int] = set()  # items waiting for another PC's confirmation
        self.deleter = Deleter(client, Locator(self.mounted))
        self.stop = threading.Event()
        self.fresh = True

    # -------------------------------------------------------------- drives
    def check_drives(self) -> None:
        current = {d.letter: d for d in winapi.list_drives()}
        changed = False
        for letter in list(self.letters):
            if letter not in current:
                uuid = self.letters.pop(letter)
                vol = self.mounted.pop(uuid, None)
                log.info("Drive %s (%s) removed", letter, vol.name if vol else uuid)
                changed = True
        for letter, info in current.items():
            if letter in self.letters:
                continue
            volume = identify_drive(info)
            registered = self.client.register(volume.payload())
            volume.name = registered["name"]
            self.letters[letter] = volume.uuid
            self.mounted[volume.uuid] = volume
            changed = True
            if volume.kind != "removable":
                continue
            url = f"{self.cfg.server_url}/volumes/{volume.uuid}"
            if registered.get("is_new"):
                msg = f"New drive on {letter} registered as '{volume.name}'. Choose folders and scan it?"
            else:
                msg = f"'{volume.name}' connected on {letter}. Scan it for duplicates?"
            log.info(msg)
            if self.cfg.notify:
                notify.toast("USB drive connected", msg, url=url, button="Open DupFinder")
        if changed:
            self.retry_after.clear()  # a drive came or went: deletions waiting on it may proceed
            self.heartbeat()

    def heartbeat(self) -> None:
        mounted = [{"uuid": u, "mount_point": v.root} for u, v in self.mounted.items()]
        self.client.heartbeat(self.host, mounted)

    # -------------------------------------------------------------- work from the UI
    def poll_work(self) -> None:
        work = self.client.work(self.host, list(self.mounted), fresh=self.fresh)
        self.fresh = False
        for b in work["browse_requests"]:
            self.answer_browse(b)
        for req in work["scan_requests"]:
            key = f"scan:{req['volume_uuid']}"
            if key not in self.queued:
                self.queued.add(key)
                self.jobs.put(("scan", req))
        now = time.monotonic()
        for req in work.get("hash_requests", []):
            key = f"hash:{req['volume_uuid']}"
            if key in self.queued or self.retry_after.get(key, 0) > now:
                continue
            self.queued.add(key)
            self.jobs.put(("hash", req))
        for item in work.get("verify_items", []):
            key = f"verify:{item['id']}"
            if key in self.queued or self.retry_after.get(-item["id"], 0) > now:
                continue
            self.queued.add(key)
            self.jobs.put(("verify", item))
        for item in work["delete_items"]:
            key = f"item:{item['id']}"
            # Waiting for another PC to confirm the kept copy: go as soon as it has.
            confirmed = item["id"] in self.waiting_keep and item.get("keep_verified")
            if key in self.queued or (self.retry_after.get(item["id"], 0) > now and not confirmed):
                continue
            self.queued.add(key)
            self.jobs.put(("item", item))

    def answer_browse(self, b: dict) -> None:
        vol = self.mounted.get(b["volume_uuid"])
        try:
            if vol is None:
                raise OSError(0, "the drive is not connected")
            self.client.browse_result(b["id"], folders=list_subfolders(vol.root, b["path"], self.cfg))
        except OSError as exc:
            log.info("Browse %r on %s: %s", b["path"], b["volume_uuid"], exc)
            self.client.browse_result(b["id"], error=friendly_os_error(exc))
        except UnsafePath as exc:
            log.warning("Browse %r on %s refused: %s", b["path"], b["volume_uuid"], exc)
            self.client.browse_result(b["id"], error="That folder path is not allowed.")

    # -------------------------------------------------------------- worker
    def run_scan(self, req: dict) -> None:
        uuid = req["volume_uuid"]
        volume = self.mounted.get(uuid)
        if volume is None:
            self.client.update_request(req["id"], "failed", "The drive is no longer connected")
            return
        roots = self.client.roots(uuid)["effective"]
        if not roots:
            self.client.update_request(req["id"], "failed", "No folders chosen for this drive")
            return
        self.client.update_request(req["id"], "running")
        try:
            result = scan_volume(self.client, volume, roots, self.cfg, log.info)
        except Conflict as exc:
            self.client.update_request(req["id"], "failed", str(exc))
            return
        except ScanStopped:
            self.client.update_request(req["id"], "cancelled", "Stopped in the web UI")
            log.info("Scan of %s stopped by the user", volume.name)
            return
        msg = (
            f"{result.files_seen} files scanned in {result.seconds:.0f}s; "
            f"{result.groups_on_volume} duplicate groups involve this drive"
        )
        self.client.update_request(req["id"], "done", msg)
        if self.cfg.notify:
            notify.toast(
                f"Scan of '{volume.name}' finished",
                msg,
                url=f"{self.cfg.server_url}/duplicates?volume={uuid}",
                button="Show duplicates",
            )

    def run_item(self, item: dict) -> None:
        outcome = self.deleter.process(item)
        if outcome.message and outcome.message.startswith("Waiting for"):
            self.waiting_keep.add(item["id"])
        else:
            self.waiting_keep.discard(item["id"])
        if outcome.status in ("skipped", "pending"):  # try again later, not on every poll
            self.retry_after[item["id"]] = time.monotonic() + WAIT_RETRY_SECONDS
        else:
            log.info("Item %s (%s): %s %s", item["id"], item["path"], outcome.status, outcome.message or "")

    def worker(self) -> None:
        while not self.stop.is_set():
            try:
                kind, payload = self.jobs.get(timeout=1)
            except queue.Empty:
                continue
            if kind in ("scan", "hash"):
                key = f"{kind}:{payload['volume_uuid']}"
            else:
                key = f"{kind}:{payload['id']}"
            try:
                if kind == "scan":
                    self.run_scan(payload)
                elif kind == "hash":
                    vol = self.mounted.get(payload["volume_uuid"])
                    if vol is not None:
                        n = hash_requested(self.client, vol, payload["files"])
                        log.info("Confirmed %d possible duplicate(s) on %s", n, vol.name)
                    # Unreadable files would be asked for again; don't retry on every poll.
                    self.retry_after[key] = time.monotonic() + WAIT_RETRY_SECONDS
                elif kind == "verify":
                    self.deleter.verify_keep(payload)
                    # Don't re-hash on every poll; the server asks again if the check expires.
                    self.retry_after[-payload["id"]] = time.monotonic() + WAIT_RETRY_SECONDS
                else:
                    self.run_item(payload)
            except Exception as exc:  # noqa: BLE001
                log.exception("%s job failed", kind)
                if kind == "scan":
                    try:
                        self.client.update_request(payload["id"], "failed", str(exc)[:500])
                    except ServerError:
                        pass
                else:
                    self.retry_after[payload["id"]] = time.monotonic() + WAIT_RETRY_SECONDS
            finally:
                self.queued.discard(key)

    def run(self) -> None:
        threading.Thread(target=self.worker, name="dupfinder-worker", daemon=True).start()
        print(f"DupFinder agent running. Web UI: {self.cfg.server_url}  (Ctrl+C to stop)")
        last_drives = last_hb = 0.0
        while not self.stop.is_set():
            try:
                now = time.monotonic()
                if now - last_drives >= self.cfg.poll_seconds:
                    self.check_drives()
                    last_drives = now
                if now - last_hb >= HEARTBEAT_SECONDS:
                    self.heartbeat()
                    last_hb = now
                self.poll_work()
            except ServerError as exc:
                log.warning("%s", exc)
                time.sleep(5)
            time.sleep(1)
