# SPDX-License-Identifier: Apache-2.0
"""Business rules shared by the agent API and the web UI."""

from __future__ import annotations

import json
import uuid as uuidlib
from datetime import timedelta

from sqlalchemy import ColumnElement, delete, not_, or_, select
from sqlalchemy.orm import Session, selectinload

from . import dedupe
from .config import get_settings
from .models import (
    Agent,
    BrowseRequest,
    DeleteItem,
    DuplicateGroup,
    DuplicateMember,
    File,
    Scan,
    ScanRequest,
    ScanRoot,
    Volume,
    utcnow,
)

AGENT_ONLINE_SECONDS = 15

# Delete items the agent still has to act on.
AGENT_STATUSES = ("pending", "in_progress", "restore_pending", "purge_pending")
# A file with one of these is "marked for deletion" and can't be selected again.
MARKED_STATUSES = ("pending", "in_progress")
# Items shown on the Trash page.
TRASH_STATUSES = ("trashed", "restore_pending", "purge_pending")


class Busy(Exception):
    """Raised when an action is refused because another scan/delete is running."""


def aware(dt):
    from datetime import timezone

    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ------------------------------------------------------------------ activity / busy
def expire_stale(session: Session) -> None:
    """Mark scans and scan requests abandoned by a crashed/stopped agent as failed."""
    limit = utcnow() - timedelta(seconds=get_settings().stale_scan_seconds)
    changed = False
    for scan in session.scalars(select(Scan).where(Scan.status == "running")):
        last = aware(scan.last_activity_at or scan.started_at)
        if last < limit:
            scan.status, scan.finished_at = "failed", utcnow()
            changed = True
    for req in session.scalars(select(ScanRequest).where(ScanRequest.status == "running")):
        if aware(req.updated_at) < limit and not session.scalar(
            select(Scan.id).where(Scan.volume_id == req.volume_id, Scan.status == "running")
        ):
            req.status, req.message, req.updated_at = "failed", "The agent stopped responding", utcnow()
            changed = True
    if changed:
        session.commit()


def current_activity(session: Session) -> dict | None:
    """What the agent is busy with right now, or None. Used to disable buttons in the UI."""
    expire_stale(session)
    scan = session.scalar(
        select(Scan).where(Scan.status == "running").options(selectinload(Scan.volume)).limit(1)
    )
    if scan:
        paused = scan.control == "pause"
        verb = "Paused" if paused else ("Stopping" if scan.control == "stop" else "Scanning")
        return {
            "kind": "scan",
            "scan_id": scan.id,
            "paused": paused,
            "stopping": scan.control == "stop",
            "volume_uuid": scan.volume.uuid,
            "volume_name": scan.volume.name,
            "files_seen": scan.files_seen,
            "message": f"{verb} {scan.volume.name}: {scan.files_seen:,} files so far",
        }
    req = session.scalar(
        select(ScanRequest)
        .where(ScanRequest.status == "running")
        .options(selectinload(ScanRequest.volume))
        .limit(1)
    )
    if req:
        return {
            "kind": "scan",
            "scan_id": None,
            "paused": False,
            "stopping": False,
            "volume_uuid": req.volume.uuid,
            "volume_name": req.volume.name,
            "files_seen": 0,
            "message": f"Starting scan of {req.volume.name}",
        }
    deleting = session.scalar(select(DeleteItem).where(DeleteItem.status == "in_progress").limit(1))
    if deleting:
        return {
            "kind": "delete",
            "scan_id": None,
            "paused": False,
            "stopping": False,
            "volume_uuid": None,
            "volume_name": None,
            "files_seen": 0,
            "message": "Moving duplicate copies to the trash",
        }
    return None


def ensure_idle(session: Session) -> None:
    activity = current_activity(session)
    if activity:
        raise Busy(activity["message"] + ". Please wait until it finishes.")


def agent_online(session: Session) -> bool:
    last = session.scalar(select(Agent.last_poll_at).order_by(Agent.last_poll_at.desc()).limit(1))
    return last is not None and utcnow() - aware(last) < timedelta(seconds=AGENT_ONLINE_SECONDS)


def status(session: Session) -> dict:
    activity = current_activity(session)
    queued = session.scalar(
        select(ScanRequest).where(ScanRequest.status == "pending").options(selectinload(ScanRequest.volume))
    )
    waiting_deletes = (
        session.scalar(select(DeleteItem.id).where(DeleteItem.status == "pending").limit(1)) is not None
    )
    return {
        "busy": activity is not None,
        "activity": activity,
        "agent_online": agent_online(session),
        "queued_scan": queued.volume.name if queued else None,
        "pending_deletes": waiting_deletes,
    }


# ------------------------------------------------------------------ folders to scan
def normalize_roots(paths: list[str]) -> list[str]:
    """Clean relative folder paths and drop any folder that's inside another selected folder."""
    cleaned = set()
    for p in paths:
        p = (p or "").replace("\\", "/").strip().strip("/")
        if ".." in p.split("/"):
            continue
        cleaned.add(p)
    if "" in cleaned:
        return [""]
    result = []
    for p in sorted(cleaned):
        if not any(p.startswith(r + "/") for r in result):
            result.append(p)
    return result


def under_roots(roots: list[str]) -> ColumnElement[bool] | None:
    """SQL condition 'file is inside one of these folders' (None means everything)."""
    if not roots or "" in roots:
        return None
    return or_(*[(File.path == r) | File.path.startswith(r + "/", autoescape=True) for r in roots])


def get_roots(session: Session, volume: Volume) -> list[str]:
    return sorted(session.scalars(select(ScanRoot.path).where(ScanRoot.volume_id == volume.id)))


def effective_roots(volume: Volume, roots: list[str]) -> list[str]:
    """What a scan covers: chosen folders; else the whole drive for USB, nothing for PC drives."""
    if roots:
        return roots
    return [""] if volume.kind == "removable" else []


def set_roots(session: Session, volume: Volume, roots: list[str]) -> list[str]:
    roots = normalize_roots(roots)
    session.execute(delete(ScanRoot).where(ScanRoot.volume_id == volume.id))
    session.add_all(ScanRoot(volume_id=volume.id, path=r) for r in roots)
    session.flush()

    # Forget files that are no longer inside a selected folder.
    scope = effective_roots(volume, roots)
    if scope == [""]:
        ids = []  # whole drive: keep everything
    elif not scope:
        ids = list(session.scalars(select(File.id).where(File.volume_id == volume.id)))
    else:
        ids = list(
            session.scalars(select(File.id).where(File.volume_id == volume.id, not_(under_roots(scope))))
        )
    removed = len(ids)
    _delete_files(session, ids)
    session.commit()
    if removed:
        dedupe.rebuild_groups(session)
    return roots


def _delete_files(session: Session, ids: list[int]) -> None:
    for i in range(0, len(ids), 1000):
        chunk = ids[i : i + 1000]
        session.execute(delete(DuplicateMember).where(DuplicateMember.file_id.in_(chunk)))
        session.execute(delete(File).where(File.id.in_(chunk)))


def stale_files_after_scan(session: Session, scan: Scan, roots: list[str]) -> int:
    """Delete files under the scanned folders that this scan didn't see (deleted or moved)."""
    cond = File.volume_id == scan.volume_id
    inside = under_roots(roots)
    if inside is not None:
        cond = cond & inside
    ids = list(
        session.scalars(
            select(File.id).where(cond, or_(File.last_scan_id.is_(None), File.last_scan_id != scan.id))
        )
    )
    _delete_files(session, ids)
    return len(ids)


# ------------------------------------------------------------------ browse requests
def create_browse(session: Session, volume: Volume, path: str) -> BrowseRequest:
    # House-keeping: old requests are only useful for a few seconds.
    session.execute(delete(BrowseRequest).where(BrowseRequest.created_at < utcnow() - timedelta(hours=1)))
    path = normalize_roots([path])[0] if path else ""
    req = BrowseRequest(volume_id=volume.id, path=path)
    session.add(req)
    session.commit()
    return req


# ------------------------------------------------------------------ deletions
def marked_files(session: Session) -> dict[tuple[int, str], DeleteItem]:
    rows = session.scalars(select(DeleteItem).where(DeleteItem.status.in_(MARKED_STATUSES)))
    return {(d.volume_id, d.path): d for d in rows}


def create_delete_items(session: Session, selections: dict[int, tuple[int, list[int]]]) -> int:
    """selections: {group_id: (keep_file_id, [file_ids_to_delete])}. Returns number of items."""
    ensure_idle(session)
    marked = marked_files(session)
    batch = str(uuidlib.uuid4())
    created = 0
    for group_id, (keep_id, delete_ids) in selections.items():
        if not delete_ids:
            continue
        group = session.get(DuplicateGroup, group_id)
        if group is None or not group.confirmed:
            raise ValueError("That duplicate group no longer exists. Reload the page and try again.")
        members = {m.file_id: m.file for m in group.members}
        if keep_id not in members:
            raise ValueError("Choose which copy to keep in every group you delete from.")
        keep = members[keep_id]
        if (keep.volume_id, keep.path) in marked:
            raise ValueError(f"The copy you chose to keep ({keep.path}) is already marked for deletion.")
        for fid in delete_ids:
            if fid == keep_id:
                raise ValueError("The copy you keep can't also be deleted.")
            f = members.get(fid)
            if f is None:
                raise ValueError("A selected file is not part of its duplicate group any more.")
            if (f.volume_id, f.path) in marked:
                continue  # already waiting
            if not f.full_hash or f.full_hash != keep.full_hash:
                raise ValueError(f"{f.path} hasn't been fully verified yet. Rescan its drive first.")
            session.add(
                DeleteItem(
                    batch=batch,
                    volume_id=f.volume_id,
                    path=f.path,
                    size=f.size,
                    mtime=f.mtime,
                    full_hash=f.full_hash,
                    keep_volume_id=keep.volume_id,
                    keep_path=keep.path,
                )
            )
            created += 1
    session.commit()
    return created


def agent_work(session: Session, host: str, uuids: list[str], fresh: bool) -> dict:
    """Everything the agent should do for the drives it has connected right now."""
    agent = session.get(Agent, host)
    if agent is None:
        session.add(Agent(host=host))
    else:
        agent.last_poll_at = utcnow()
    volumes = list(session.scalars(select(Volume).where(Volume.uuid.in_(uuids)))) if uuids else []
    ids = [v.id for v in volumes]
    if fresh and ids:
        # The agent (re)started: anything it was doing before was interrupted.
        for req in session.scalars(
            select(ScanRequest).where(ScanRequest.status == "running", ScanRequest.volume_id.in_(ids))
        ):
            req.status, req.message, req.updated_at = "failed", "Interrupted (agent restarted)", utcnow()
        for scan in session.scalars(select(Scan).where(Scan.status == "running", Scan.volume_id.in_(ids))):
            scan.status, scan.finished_at = "failed", utcnow()
    session.commit()
    if not ids:
        return {
            "scan_requests": [],
            "browse_requests": [],
            "delete_items": [],
            "verify_items": [],
            "hash_requests": [],
        }

    scans = session.scalars(
        select(ScanRequest)
        .where(ScanRequest.status == "pending", ScanRequest.volume_id.in_(ids))
        .options(selectinload(ScanRequest.volume))
        .order_by(ScanRequest.created_at)
    )
    browses = session.scalars(
        select(BrowseRequest)
        .where(BrowseRequest.status == "pending", BrowseRequest.volume_id.in_(ids))
        .options(selectinload(BrowseRequest.volume))
    )
    items = session.scalars(
        select(DeleteItem)
        .where(DeleteItem.status.in_(AGENT_STATUSES), DeleteItem.volume_id.in_(ids))
        .options(selectinload(DeleteItem.volume), selectinload(DeleteItem.keep_volume))
        .order_by(DeleteItem.id)
    )
    # Copies to delete on ANOTHER PC whose kept copy is on one of this agent's drives:
    # this agent re-checks the kept copy so the other PC may go ahead.
    recent = utcnow() - timedelta(minutes=KEEP_VERIFY_MINUTES // 2)
    verify = [
        d
        for d in session.scalars(
            select(DeleteItem)
            .where(
                DeleteItem.status == "pending",
                DeleteItem.keep_volume_id.in_(ids),
                DeleteItem.volume_id.not_in(ids),
            )
            .options(selectinload(DeleteItem.volume), selectinload(DeleteItem.keep_volume))
        )
        if not (d.keep_verify_ok and aware(d.keep_verified_at) and aware(d.keep_verified_at) > recent)
    ]
    return {
        "scan_requests": [
            {"id": r.id, "volume_uuid": r.volume.uuid, "volume_name": r.volume.name} for r in scans
        ],
        "browse_requests": [{"id": b.id, "volume_uuid": b.volume.uuid, "path": b.path} for b in browses],
        "delete_items": [item_dict(d) for d in items],
        "verify_items": [item_dict(d) for d in verify],
        "hash_requests": hash_requests(session, volumes),
    }


def hash_requests(session: Session, volumes: list[Volume], limit: int = 500) -> list[dict]:
    """Files on the agent's drives that match a file elsewhere but were never fully hashed.

    Happens when the match is on another PC or on a drive scanned later: only the agent that
    has the drive can read the file. Skipped while a scan runs (the scan does this itself).
    """
    if session.scalar(select(Scan.id).where(Scan.status == "running").limit(1)):
        return []
    out = []
    for v in volumes:
        files = dedupe.files_needing_full_hash(session, v.id)[:limit]
        if files:
            out.append(
                {
                    "volume_uuid": v.uuid,
                    "files": [{"path": f.path, "size": f.size, "mtime": f.mtime} for f in files],
                }
            )
    return out


def item_dict(d: DeleteItem) -> dict:
    return {
        "id": d.id,
        "status": d.status,
        "volume_uuid": d.volume.uuid,
        "volume_kind": d.volume.kind,
        "path": d.path,
        "size": d.size,
        "mtime": d.mtime,
        "full_hash": d.full_hash,
        "trash_path": d.trash_path,
        "message": d.message,
        "keep_volume_uuid": d.keep_volume.uuid,
        "keep_volume_kind": d.keep_volume.kind,
        "keep_mount_point": d.keep_volume.mount_point,
        "keep_path": d.keep_path,
        "keep_host": d.keep_volume.host,
        # True when the PC holding the kept copy confirmed it recently (copy on another PC).
        "keep_verified": keep_recently_verified(d),
    }


KEEP_VERIFY_MINUTES = 10


def keep_recently_verified(d: DeleteItem) -> bool:
    at = aware(d.keep_verified_at)
    return (
        bool(d.keep_verify_ok) and at is not None and utcnow() - at < timedelta(minutes=KEEP_VERIFY_MINUTES)
    )


# status reported by the agent -> statuses it may come from
AGENT_TRANSITIONS = {
    "in_progress": {"pending", "in_progress"},
    "pending": {"pending", "in_progress"},  # interrupted / waiting: try again later
    "trashed": {"pending", "in_progress", "restore_pending", "purge_pending"},
    "recycled": {"pending", "in_progress"},  # sent to the Windows Recycle Bin (final)
    "failed": {"pending", "in_progress"},
    "missing": {"pending", "in_progress", "restore_pending", "purge_pending"},
    "restored": {"restore_pending"},
    "purged": {"purge_pending"},
}


def valid_trash_path(trash_path: str) -> bool:
    """The Recycle Bin marker, or a drive-relative path inside .dupfinder/trash/ without '..'."""
    if trash_path == "recycle-bin:":
        return True
    parts = trash_path.split("/")
    return (
        trash_path.startswith(".dupfinder/trash/")
        and ".." not in parts
        and "\\" not in trash_path
        and ":" not in trash_path
    )


def apply_agent_update(
    session: Session,
    item: DeleteItem,
    new_status: str,
    trash_path: str | None,
    message: str | None,
    partial_hash: str | None = None,
) -> DeleteItem:
    allowed = AGENT_TRANSITIONS.get(new_status)
    if allowed is None or item.status not in allowed:
        raise ValueError(f"Can't change item {item.id} from {item.status} to {new_status}")
    if new_status == "in_progress" and not (trash_path or item.trash_path):
        raise ValueError("trash_path is required before the file is moved")
    if trash_path and not valid_trash_path(trash_path):
        raise ValueError("trash_path must be inside the drive's .dupfinder/trash folder")
    previous = item.status
    item.status = new_status
    if trash_path:
        item.trash_path = trash_path
    item.message = message
    item.updated_at = utcnow()

    rebuild = False
    if new_status in ("trashed", "recycled") and previous in ("pending", "in_progress"):
        ids = list(
            session.scalars(select(File.id).where(File.volume_id == item.volume_id, File.path == item.path))
        )
        _delete_files(session, ids)
        rebuild = True
    elif new_status == "restored":
        exists = session.scalar(
            select(File.id).where(File.volume_id == item.volume_id, File.path == item.path)
        )
        if not exists:
            session.add(
                File(
                    volume_id=item.volume_id,
                    path=item.path,
                    size=item.size,
                    mtime=item.mtime,
                    partial_hash=partial_hash,
                    full_hash=item.full_hash,
                )
            )
            rebuild = True
    session.commit()
    if rebuild:
        dedupe.rebuild_groups(session)
    return item


def request_trash_action(session: Session, item_ids: list[int], action: str) -> int:
    """User asks to restore or permanently delete items from the trash."""
    ensure_idle(session)
    target = {"restore": "restore_pending", "purge": "purge_pending"}[action]
    count = 0
    for item in session.scalars(select(DeleteItem).where(DeleteItem.id.in_(item_ids))):
        if item.status in ("trashed", "restore_pending", "purge_pending"):
            item.status, item.updated_at, item.message = target, utcnow(), None
            count += 1
    session.commit()
    return count


def cancel_items(session: Session, item_ids: list[int]) -> int:
    count = 0
    for item in session.scalars(
        select(DeleteItem).where(DeleteItem.id.in_(item_ids), DeleteItem.status == "pending")
    ):
        item.status, item.updated_at = "cancelled", utcnow()
        count += 1
    session.commit()
    return count


def roots_json(roots: list[str]) -> str:
    return json.dumps(roots)


def control_scan(session: Session, scan_id: int, action: str) -> Scan:
    """Pause, resume or stop a running scan (the agent picks it up within ~2 seconds)."""
    scan = session.get(Scan, scan_id)
    if scan is None or scan.status != "running":
        raise ValueError("That scan is not running any more.")
    scan.control = {"pause": "pause", "resume": None, "stop": "stop"}[action]
    scan.last_activity_at = utcnow()  # pausing must not look like an abandoned scan
    session.commit()
    return scan
