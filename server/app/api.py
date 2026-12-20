# SPDX-License-Identifier: Apache-2.0
"""JSON API used by the Windows agent and the CLI (write calls need the agent token)."""

import csv
import io
import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from . import auth, dedupe, services
from .config import get_settings
from .db import get_session
from .models import (
    BrowseRequest,
    DeleteItem,
    DuplicateGroup,
    DuplicateMember,
    File,
    Scan,
    ScanRequest,
    Volume,
    utcnow,
)
from .schemas import (
    BrowseResult,
    DeleteItemUpdate,
    FileBatch,
    GroupOut,
    HashBatch,
    Heartbeat,
    MemberOut,
    NeedHashes,
    PeerFile,
    RootsIn,
    ScanFinish,
    ScanRequestUpdate,
    ScanStart,
    ScanStarted,
    ScanSummary,
    VolumeIn,
    VolumeOut,
    VolumeRename,
)

router = APIRouter(prefix="/api")


def require_agent_token(
    x_agent_token: str | None = Header(default=None), session: Session = Depends(get_session)
) -> str:
    """Agent-only endpoints. Returns the PC name the token belongs to."""
    name = auth.check_agent_token(session, x_agent_token)
    if name is None:
        if not get_settings().agent_token:
            raise HTTPException(401, "The server has no AGENT_TOKEN configured. Set it in .env and restart.")
        raise HTTPException(401, "Missing, wrong or revoked agent token (X-Agent-Token header)")
    return name


def require_reader(
    request: Request,
    x_agent_token: str | None = Header(default=None),
    session: Session = Depends(get_session),
) -> None:
    """Read-only endpoints: a logged-in browser or an agent."""
    if auth.is_logged_in(request) or auth.check_agent_token(session, x_agent_token):
        return
    raise HTTPException(401, "Log in to the web UI first")


Auth = Depends(require_agent_token)
Reader = Depends(require_reader)
DB = Depends(get_session)


# ---------------------------------------------------------------- helpers
def as_aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def is_online(volume: Volume) -> bool:
    seen = as_aware(volume.last_seen_at)
    if seen is None:
        return False
    return utcnow() - seen < timedelta(seconds=get_settings().online_window_seconds)


def volume_out(v: Volume, is_new: bool = False) -> VolumeOut:
    return VolumeOut(
        uuid=v.uuid,
        name=v.name,
        kind=v.kind,
        serial=v.serial,
        label=v.label,
        host=v.host,
        total_bytes=v.total_bytes,
        mount_point=v.mount_point,
        last_seen_at=as_aware(v.last_seen_at),
        last_scan_at=as_aware(v.last_scan_at),
        online=is_online(v),
        is_new=is_new,
    )


def get_volume(session: Session, uuid: str) -> Volume:
    v = session.scalar(select(Volume).where(Volume.uuid == uuid))
    if v is None:
        raise HTTPException(404, f"Unknown volume {uuid}")
    return v


def get_running_scan(session: Session, scan_id: int) -> Scan:
    scan = session.get(Scan, scan_id)
    if scan is None:
        raise HTTPException(404, f"Unknown scan {scan_id}")
    if scan.status != "running":
        raise HTTPException(409, f"Scan {scan_id} is {scan.status}")
    scan.last_activity_at = utcnow()
    return scan


def group_out(g: DuplicateGroup, marked: dict | None = None) -> GroupOut:
    marked = marked or {}
    members = []
    for m in sorted(g.members, key=lambda m: (m.file.volume.kind, m.file.volume.name, m.file.path)):
        f = m.file
        mark = marked.get((f.volume_id, f.path))
        members.append(
            MemberOut(
                file_id=f.id,
                volume_uuid=f.volume.uuid,
                volume_name=f.volume.name,
                volume_kind=f.volume.kind,
                host=f.volume.host,
                path=f.path,
                display_path=dedupe.display_path(f.volume, f.path),
                mtime=f.mtime,
                marked=mark.status if mark else None,
                marked_message=mark.message if mark else None,
            )
        )
    return GroupOut(
        id=g.id,
        confirmed=g.confirmed,
        size=g.size,
        file_count=g.file_count,
        volume_count=g.volume_count,
        wasted_bytes=g.wasted_bytes,
        first_seen_at=as_aware(g.first_seen_at),
        members=members,
    )


def load_groups(session: Session, scope: str, volume: str | None, confirmed: bool, limit: int):
    stmt = (
        dedupe.group_query(scope, volume, confirmed)
        .options(
            selectinload(DuplicateGroup.members).selectinload(DuplicateMember.file).selectinload(File.volume)
        )
        .limit(limit)
    )
    return list(session.scalars(stmt))


# ---------------------------------------------------------------- status
@router.get("/status", dependencies=[Reader])
def get_status(session: Session = DB):
    """Is a scan/delete running? Is the agent online? Polled by the web UI."""
    return services.status(session)


# ---------------------------------------------------------------- volumes
@router.post("/volumes/register", response_model=VolumeOut, dependencies=[Auth])
def register_volume(body: VolumeIn, session: Session = DB):
    v = session.scalar(select(Volume).where(Volume.uuid == body.uuid))
    is_new = v is None
    if is_new:
        v = Volume(uuid=body.uuid, name=body.name, kind=body.kind)
        session.add(v)
    # The server owns the friendly name once registered (it can be renamed in the UI).
    v.kind = body.kind
    v.serial = body.serial
    v.label = body.label
    v.host = body.host
    v.total_bytes = body.total_bytes
    v.mount_point = body.mount_point
    v.last_seen_at = utcnow()
    session.commit()
    return volume_out(v, is_new=is_new)


@router.get("/volumes", response_model=list[VolumeOut], dependencies=[Reader])
def list_volumes(session: Session = DB):
    return [volume_out(v) for v in session.scalars(select(Volume).order_by(Volume.kind, Volume.name))]


@router.patch("/volumes/{uuid}", response_model=VolumeOut, dependencies=[Auth])
def rename_volume(uuid: str, body: VolumeRename, session: Session = DB):
    v = get_volume(session, uuid)
    v.name = body.name.strip()
    session.commit()
    return volume_out(v)


@router.get("/volumes/{uuid}/roots", dependencies=[Reader])
def get_roots(uuid: str, session: Session = DB):
    v = get_volume(session, uuid)
    roots = services.get_roots(session, v)
    return {"roots": roots, "effective": services.effective_roots(v, roots)}


@router.put("/volumes/{uuid}/roots", dependencies=[Auth])
def put_roots(uuid: str, body: RootsIn, session: Session = DB):
    v = get_volume(session, uuid)
    try:
        services.ensure_idle(session)
    except services.Busy as exc:
        raise HTTPException(409, str(exc)) from exc
    roots = services.set_roots(session, v, body.roots)
    return {"roots": roots, "effective": services.effective_roots(v, roots)}


@router.post("/agents/heartbeat", dependencies=[Auth])
def heartbeat(body: Heartbeat, session: Session = DB):
    now = utcnow()
    for m in body.mounted:
        session.execute(
            update(Volume)
            .where(Volume.uuid == m.uuid)
            .values(last_seen_at=now, mount_point=m.mount_point, host=body.host)
        )
    session.commit()
    return {"ok": True}


@router.get("/agent/work", dependencies=[Auth])
def agent_work(host: str, uuids: str = "", fresh: bool = False, session: Session = DB):
    """Scan requests, folder-browse requests and delete items for the agent's connected drives."""
    return services.agent_work(session, host, [u for u in uuids.split(",") if u], fresh)


# ---------------------------------------------------------------- scans
@router.post("/scans", response_model=ScanStarted, dependencies=[Auth])
def start_scan(body: ScanStart, session: Session = DB):
    v = get_volume(session, body.volume_uuid)
    services.expire_stale(session)
    other = session.scalar(
        select(Scan).where(Scan.status == "running").options(selectinload(Scan.volume)).limit(1)
    )
    if other is not None:
        raise HTTPException(409, f"Another scan is already running ({other.volume.name}). Try again later.")
    roots = services.normalize_roots(body.roots) or [""]
    scan = Scan(volume_id=v.id, roots=json.dumps(roots), last_activity_at=utcnow())
    session.add(scan)
    session.commit()
    return ScanStarted(scan_id=scan.id)


@router.post("/scans/{scan_id}/files", response_model=NeedHashes, dependencies=[Auth])
def add_files(scan_id: int, body: FileBatch, session: Session = DB):
    """Record file metadata. Returns the paths whose partial hash the agent must compute."""
    scan = get_running_scan(session, scan_id)
    paths = [f.path for f in body.files]
    existing = {
        f.path: f
        for f in session.scalars(select(File).where(File.volume_id == scan.volume_id, File.path.in_(paths)))
    }
    need = []
    for meta in body.files:
        f = existing.get(meta.path)
        if f is None:
            f = File(volume_id=scan.volume_id, path=meta.path, size=meta.size, mtime=meta.mtime)
            session.add(f)
        elif f.size != meta.size or abs(f.mtime - meta.mtime) > 1e-3:
            # Changed since the last scan: forget the old hashes.
            f.size, f.mtime, f.partial_hash, f.full_hash = meta.size, meta.mtime, None, None
        f.last_scan_id = scan.id
        if f.partial_hash is None:
            need.append(meta.path)
        scan.files_seen += 1
        scan.bytes_seen += meta.size
    session.commit()
    return NeedHashes(paths=need)


@router.post("/scans/{scan_id}/hashes", dependencies=[Auth])
def add_hashes(scan_id: int, body: HashBatch, session: Session = DB):
    scan = get_running_scan(session, scan_id)
    by_path = {h.path: h for h in body.hashes}
    files = session.scalars(
        select(File).where(File.volume_id == scan.volume_id, File.path.in_(list(by_path)))
    )
    updated = 0
    for f in files:
        h = by_path[f.path]
        if h.partial_hash:
            f.partial_hash = h.partial_hash
        if h.full_hash:
            f.full_hash = h.full_hash
        updated += 1
    session.commit()
    return {"updated": updated}


@router.post("/scans/{scan_id}/candidates", response_model=NeedHashes, dependencies=[Auth])
def full_hash_candidates(scan_id: int, session: Session = DB):
    """After all partial hashes are in: which files on this volume need a full hash?"""
    scan = get_running_scan(session, scan_id)
    session.commit()
    return NeedHashes(paths=[f.path for f in dedupe.files_needing_full_hash(session, scan.volume_id)])


@router.post("/scans/{scan_id}/peer-candidates", response_model=list[PeerFile], dependencies=[Auth])
def peer_candidates(scan_id: int, session: Session = DB):
    """Files on other drives that need a full hash to confirm a match with this drive."""
    scan = get_running_scan(session, scan_id)
    session.commit()
    return [
        PeerFile(
            volume_uuid=v.uuid,
            volume_kind=v.kind,
            volume_host=v.host,
            mount_point=v.mount_point,
            path=f.path,
            size=f.size,
            mtime=f.mtime,
        )
        for f, v in dedupe.peer_files_needing_full_hash(session, scan.volume_id)
    ]


@router.post("/volumes/{uuid}/hashes", dependencies=[Auth])
def add_volume_hashes(uuid: str, body: HashBatch, rebuild: bool = False, session: Session = DB):
    """Full hashes for files on a drive (verifying a match, or answering a hash request)."""
    v = get_volume(session, uuid)
    by_path = {h.path: h for h in body.hashes if h.full_hash}
    files = session.scalars(select(File).where(File.volume_id == v.id, File.path.in_(list(by_path))))
    updated = 0
    for f in files:
        f.full_hash = by_path[f.path].full_hash
        updated += 1
    session.commit()
    if rebuild and updated:
        dedupe.rebuild_groups(session)
    return {"updated": updated}


@router.post("/scans/{scan_id}/finish", response_model=ScanSummary, dependencies=[Auth])
def finish_scan(scan_id: int, body: ScanFinish, session: Session = DB):
    scan = get_running_scan(session, scan_id)
    # Files under the scanned folders that were not seen this time have been deleted/moved.
    scan.files_removed = services.stale_files_after_scan(session, scan, json.loads(scan.roots))
    scan.errors = body.errors
    scan.status = "done"
    scan.finished_at = utcnow()
    volume = session.get(Volume, scan.volume_id)
    volume.last_scan_at = scan.finished_at
    volume.last_seen_at = scan.finished_at
    session.commit()

    result = dedupe.rebuild_groups(session)
    on_volume = session.scalar(
        select(func.count()).select_from(dedupe.group_query("all", volume.uuid, True).subquery())
    )
    return ScanSummary(
        scan_id=scan.id,
        files_seen=scan.files_seen,
        files_removed=scan.files_removed,
        groups=result["groups"],
        new_groups=result["new_groups"],
        groups_on_this_volume=on_volume,
    )


@router.post("/scans/{scan_id}/abort", dependencies=[Auth])
def abort_scan(scan_id: int, stopped: bool = False, session: Session = DB):
    """The agent gave up (error, drive unplugged) or the user pressed Stop."""
    scan = session.get(Scan, scan_id)
    if scan is not None and scan.status == "running":
        scan.status, scan.finished_at = ("stopped" if stopped else "failed"), utcnow()
        session.commit()
    return {"ok": True}


@router.get("/scans/{scan_id}/control", dependencies=[Auth])
def scan_control(scan_id: int, session: Session = DB):
    """Polled by the agent during a scan: "run", "pause" or "stop".

    Also counts as activity, so a paused scan is never treated as abandoned.
    """
    scan = session.get(Scan, scan_id)
    if scan is None or scan.status != "running":
        return {"control": "stop"}
    scan.last_activity_at = utcnow()
    session.commit()
    return {"control": scan.control or "run"}


# ---------------------------------------------------------------- results
@router.get("/stats", dependencies=[Reader])
def get_stats(session: Session = DB):
    return dedupe.stats(session)


@router.get("/duplicates", response_model=list[GroupOut], dependencies=[Reader])
def list_duplicates(
    scope: str = Query("all", pattern="^(" + "|".join(dedupe.SCOPES) + ")$"),
    volume: str | None = None,
    confirmed: bool = True,
    limit: int = Query(500, ge=1, le=10000),
    session: Session = DB,
):
    marked = services.marked_files(session)
    return [group_out(g, marked) for g in load_groups(session, scope, volume, confirmed, limit)]


@router.get("/duplicates.csv", dependencies=[Reader])
def export_csv(
    scope: str = Query("all", pattern="^(" + "|".join(dedupe.SCOPES) + ")$"),
    volume: str | None = None,
    session: Session = DB,
):
    groups = load_groups(session, scope, volume, True, 1_000_000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["group_id", "size_bytes", "copies", "wasted_bytes", "drive", "drive_type", "path"])
    for g in groups:
        out = group_out(g)
        for m in out.members:
            w.writerow(
                [g.id, g.size, g.file_count, g.wasted_bytes, m.volume_name, m.volume_kind, m.display_path]
            )
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="duplicates-{scope}.csv"'},
    )


# ---------------------------------------------------------------- agent reports
@router.post("/scan-requests/{request_id}", dependencies=[Auth])
def update_scan_request(request_id: int, body: ScanRequestUpdate, session: Session = DB):
    r = session.get(ScanRequest, request_id)
    if r is None:
        raise HTTPException(404, "Unknown scan request")
    r.status, r.message, r.updated_at = body.status, body.message, utcnow()
    session.commit()
    return {"ok": True}


@router.post("/browse/{request_id}", dependencies=[Auth])
def browse_result(request_id: int, body: BrowseResult, session: Session = DB):
    r = session.get(BrowseRequest, request_id)
    if r is None:
        raise HTTPException(404, "Unknown browse request")
    if body.error:
        r.status, r.message = "failed", body.error
    else:
        r.status, r.result = "done", json.dumps(sorted(body.folders or [], key=str.casefold))
    session.commit()
    return {"ok": True}


@router.post("/delete-items/{item_id}", dependencies=[Auth])
def update_delete_item(item_id: int, body: DeleteItemUpdate, session: Session = DB):
    item = session.get(DeleteItem, item_id)
    if item is None:
        raise HTTPException(404, "Unknown delete item")
    try:
        item = services.apply_agent_update(
            session, item, body.status, body.trash_path, body.message, body.partial_hash
        )
    except ValueError as exc:
        # e.g. the user cancelled it meanwhile: the agent must not touch the file.
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "status": item.status}


def create_scan_request(session: Session, volume: Volume) -> ScanRequest:
    """Used by the web UI. Refuses while another scan or delete is running."""
    services.ensure_idle(session)
    r = session.scalar(
        select(ScanRequest).where(ScanRequest.volume_id == volume.id, ScanRequest.status == "pending")
    )
    if r is not None:
        return r  # already queued: a second click does nothing
    r = ScanRequest(volume_id=volume.id)
    session.add(r)
    session.commit()
    return r


# ---------------------------------------------------------------- joining another PC
class PairIn(BaseModel):
    code: str
    name: str


@router.post("/pair")
def pair(request: Request, body: PairIn, session: Session = DB):
    """Another PC exchanges a pairing code (shown in the web UI) for its own agent token."""
    key = auth.client_key(request)
    if auth.pairing_limiter.blocked(key):
        raise HTTPException(429, "Too many wrong codes. Wait a few minutes and try again.")
    token = auth.redeem_pairing_code(session, body.code, body.name.strip() or "PC")
    if token is None:
        auth.pairing_limiter.fail(key)
        raise HTTPException(
            403, "That pairing code is wrong, already used or expired. Create a new one in the web UI."
        )
    return {"token": token}


class KeepCheck(BaseModel):
    ok: bool
    message: str | None = None


@router.post("/delete-items/{item_id}/keep-check", dependencies=[Auth])
def keep_check(item_id: int, body: KeepCheck, session: Session = DB):
    """The PC holding the kept copy reports whether it is still intact."""
    item = session.get(DeleteItem, item_id)
    if item is None:
        raise HTTPException(404, "Unknown delete item")
    item.keep_verified_at, item.keep_verify_ok = utcnow(), body.ok
    if not body.ok and item.status == "pending":
        item.status, item.message = "failed", f"Not deleted: the copy you keep {body.message or 'changed'}"
    session.commit()
    return {"ok": True}
