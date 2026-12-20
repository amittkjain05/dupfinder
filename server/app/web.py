# SPDX-License-Identifier: Apache-2.0
"""Server-rendered web UI plus a few small JSON endpoints for the page scripts."""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from . import auth, dedupe, services
from .api import as_aware, create_scan_request, get_volume, group_out, is_online, load_groups
from .config import get_settings
from .db import get_session
from .models import Agent, AgentKey, BrowseRequest, DeleteItem, Scan, ScanRequest, Volume
from .schemas import BrowseIn, RootsIn

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
DB = Depends(get_session)


def filesize(n: int | None) -> str:
    if n is None:
        return "–"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def when(dt: datetime | None) -> str:
    dt = as_aware(dt)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else "never"


templates.env.filters["filesize"] = filesize
templates.env.filters["when"] = when
templates.env.globals["is_online"] = is_online
templates.env.globals["scopes"] = dedupe.SCOPES


def same_origin(request: Request) -> None:
    """Basic CSRF protection for state-changing requests: reject cross-site submissions."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin and urlparse(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Cross-site request rejected")


def render(request: Request, session: Session, template: str, **context) -> HTMLResponse:
    context.setdefault("status", services.status(session))
    context.setdefault("login_enabled", auth.login_required())
    context.setdefault("msg", request.query_params.get("msg"))
    context.setdefault("err", request.query_params.get("err"))
    return templates.TemplateResponse(request, template, context)


def back(url: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if msg:
        url += f"{sep}msg={quote(msg)}"
    elif err:
        url += f"{sep}err={quote(err)}"
    return RedirectResponse(url, status_code=303)


def referer_path(request: Request, default: str) -> str:
    ref = request.headers.get("referer")
    if not ref:
        return default
    p = urlparse(ref)
    query = "&".join(part for part in p.query.split("&") if part and not part.startswith(("msg=", "err=")))
    return p.path + (f"?{query}" if query else "")


# ------------------------------------------------------------------ pages
@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: Session = DB):
    volumes = list(session.scalars(select(Volume).order_by(Volume.kind, Volume.name)))
    top = load_groups(session, "all", None, True, 10)
    marked = services.marked_files(session)
    queued = list(
        session.scalars(
            select(ScanRequest)
            .where(ScanRequest.status.in_(["pending", "running"]))
            .options(selectinload(ScanRequest.volume))
        )
    )
    return render(
        request,
        session,
        "dashboard.html",
        stats=dedupe.stats(session),
        volumes=volumes,
        groups=[group_out(g, marked) for g in top],
        queued=queued,
    )


@router.get("/volumes", response_class=HTMLResponse)
def volumes_page(request: Request, session: Session = DB):
    volumes = list(session.scalars(select(Volume).order_by(Volume.kind, Volume.name)))
    roots = {v.id: services.get_roots(session, v) for v in volumes}
    return render(request, session, "volumes.html", volumes=volumes, roots=roots)


@router.get("/volumes/{uuid}", response_class=HTMLResponse)
def volume_page(request: Request, uuid: str, session: Session = DB):
    v = get_volume(session, uuid)
    scans = list(
        session.scalars(select(Scan).where(Scan.volume_id == v.id).order_by(Scan.started_at.desc()).limit(10))
    )
    requests_ = list(
        session.scalars(
            select(ScanRequest)
            .where(ScanRequest.volume_id == v.id)
            .order_by(ScanRequest.created_at.desc())
            .limit(5)
        )
    )
    groups = load_groups(session, "all", v.uuid, True, 1_000_000)
    roots = services.get_roots(session, v)
    return render(
        request,
        session,
        "volume.html",
        v=v,
        scans=scans,
        requests=requests_,
        group_count=len(groups),
        wasted=sum(g.wasted_bytes for g in groups),
        roots=roots,
        effective=services.effective_roots(v, roots),
    )


@router.get("/duplicates", response_class=HTMLResponse)
def duplicates_page(
    request: Request,
    scope: str = "all",
    volume: str | None = None,
    confirmed: bool = True,
    session: Session = DB,
):
    if scope not in dedupe.SCOPES:
        scope = "all"
    volume = volume or None
    marked = services.marked_files(session)
    groups = [group_out(g, marked) for g in load_groups(session, scope, volume, confirmed, 500)]
    volumes = list(session.scalars(select(Volume).order_by(Volume.kind, Volume.name)))
    return render(
        request,
        session,
        "duplicates.html",
        groups=groups,
        scope=scope,
        volume=volume,
        confirmed=confirmed,
        volumes=volumes,
        wasted=sum(g.wasted_bytes for g in groups),
    )


@router.get("/trash", response_class=HTMLResponse)
def trash_page(request: Request, session: Session = DB):
    def items(statuses, limit=1000):
        return list(
            session.scalars(
                select(DeleteItem)
                .where(DeleteItem.status.in_(statuses))
                .options(selectinload(DeleteItem.volume), selectinload(DeleteItem.keep_volume))
                .order_by(DeleteItem.updated_at.desc())
                .limit(limit)
            )
        )

    trash = items(services.TRASH_STATUSES)
    by_volume: dict[str, dict] = {}
    for item in trash:
        entry = by_volume.setdefault(item.volume.uuid, {"volume": item.volume, "items": [], "bytes": 0})
        entry["items"].append(item)
        entry["bytes"] += item.size
    return render(
        request,
        session,
        "trash.html",
        queue=items(services.MARKED_STATUSES),
        trash=list(by_volume.values()),
        recycled=items(["recycled"], 200),
        history=items(["failed", "missing", "restored", "purged", "cancelled"], 50),
        display_path=dedupe.display_path,
    )


# ------------------------------------------------------------------ actions (forms)
@router.post("/volumes/{uuid}/rename")
def rename(request: Request, uuid: str, name: str = Form(...), session: Session = DB):
    same_origin(request)
    v = get_volume(session, uuid)
    if name.strip():
        v.name = name.strip()[:200]
        session.commit()
    return back(f"/volumes/{uuid}", msg="Name saved")


@router.post("/volumes/{uuid}/scan")
def request_scan(request: Request, uuid: str, session: Session = DB):
    same_origin(request)
    v = get_volume(session, uuid)
    if v.kind == "fixed" and not services.get_roots(session, v):
        return back(f"/volumes/{uuid}", err="Choose at least one folder to scan on this drive first.")
    try:
        create_scan_request(session, v)
    except services.Busy as exc:
        return back(f"/volumes/{uuid}", err=str(exc))
    return back(f"/volumes/{uuid}", msg="Scan requested")


@router.post("/scan-requests/{request_id}/cancel")
def cancel_scan_request(request: Request, request_id: int, session: Session = DB):
    same_origin(request)
    r = session.get(ScanRequest, request_id)
    if r is not None and r.status == "pending":
        r.status, r.message = "cancelled", "Cancelled in the web UI"
        session.commit()
    return back(referer_path(request, "/"), msg="Scan request cancelled")


@router.post("/duplicates/delete")
async def delete_duplicates(request: Request, session: Session = DB):
    """Form fields: keep-<group>=<file_id>, delete=<group>:<file_id> (repeated)."""
    same_origin(request)
    form = await request.form()
    target = referer_path(request, "/duplicates")
    selections: dict[int, tuple[int | None, list[int]]] = {}
    try:
        for value in form.getlist("delete"):
            gid, fid = (int(x) for x in str(value).split(":"))
            keep_raw = form.get(f"keep-{gid}")
            keep = int(keep_raw) if keep_raw else None
            selections.setdefault(gid, (keep, []))[1].append(fid)
        if not selections:
            return back(target, err="Nothing selected. Tick the copies you want to delete.")
        if any(keep is None for keep, _ in selections.values()):
            return back(target, err="Choose which copy to keep in every group you delete from.")
        count = services.create_delete_items(session, selections)  # type: ignore[arg-type]
    except services.Busy as exc:
        return back(target, err=str(exc))
    except ValueError as exc:
        return back(target, err=str(exc))
    return back(
        target,
        msg=f"{count} cop{'y' if count == 1 else 'ies'} marked for deletion. The agent moves them to "
        "the drive's DupFinder trash after checking the copy you keep. USB drives must be connected.",
    )


def _ids(form) -> list[int]:
    return [int(x) for x in form.getlist("item") if str(x).isdigit()]


@router.post("/trash/{action}")
async def trash_action(request: Request, action: str, session: Session = DB):
    same_origin(request)
    form = await request.form()
    try:
        if action == "cancel":
            n = services.cancel_items(session, _ids(form))
            return back("/trash", msg=f"{n} deletion(s) cancelled")
        if action in ("restore", "purge"):
            ids = _ids(form)
        elif action == "empty":
            vol = get_volume(session, str(form.get("volume")))
            ids = list(
                session.scalars(
                    select(DeleteItem.id).where(
                        DeleteItem.volume_id == vol.id, DeleteItem.status == "trashed"
                    )
                )
            )
            action = "purge"
        else:
            raise HTTPException(404)
        n = services.request_trash_action(session, ids, action)
    except services.Busy as exc:
        return back("/trash", err=str(exc))
    verb = "restore" if action == "restore" else "permanent deletion"
    return back("/trash", msg=f"{n} file(s) queued for {verb}. The drive must be connected.")


# ------------------------------------------------------------------ JSON for page scripts
@router.post("/ui/volumes/{uuid}/browse")
def ui_browse(request: Request, uuid: str, body: BrowseIn, session: Session = DB):
    same_origin(request)
    req = services.create_browse(session, get_volume(session, uuid), body.path)
    return {"id": req.id}


@router.get("/ui/browse/{request_id}")
def ui_browse_result(request_id: int, session: Session = DB):
    r = session.get(BrowseRequest, request_id)
    if r is None:
        raise HTTPException(404)
    return {
        "status": r.status,
        "path": r.path,
        "folders": json.loads(r.result) if r.result else [],
        "message": r.message,
    }


@router.post("/ui/volumes/{uuid}/roots")
def ui_save_roots(request: Request, uuid: str, body: RootsIn, session: Session = DB):
    same_origin(request)
    v = get_volume(session, uuid)
    try:
        services.ensure_idle(session)
    except services.Busy as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    roots = services.set_roots(session, v, body.roots)
    return {"roots": roots, "effective": services.effective_roots(v, roots)}


# ------------------------------------------------------------------ login
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if not auth.login_required():
        return RedirectResponse("/", status_code=303)
    error = None
    if not get_settings().ui_password_hash:
        error = "No admin password is set yet. On the server PC run:  setup.cmd -ChangePassword"
    return templates.TemplateResponse(request, "login.html", {"next": _safe_next(next), "error": error})


@router.post("/login")
def login(request: Request, password: str = Form(""), next: str = Form("/")):
    same_origin(request)
    key = auth.client_key(request)
    error = None
    if auth.login_limiter.blocked(key):
        error = "Too many wrong passwords. Wait a few minutes and try again."
    elif not auth.verify_password(password, get_settings().ui_password_hash):
        auth.login_limiter.fail(key)
        error = "Wrong password."
    if error:
        return templates.TemplateResponse(
            request, "login.html", {"next": _safe_next(next), "error": error}, status_code=401
        )
    auth.login_limiter.reset(key)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    resp.set_cookie(
        auth.COOKIE, auth.make_session(), max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax"
    )
    return resp


@router.post("/logout")
def logout(request: Request):
    same_origin(request)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE)
    return resp


def _safe_next(target: str) -> str:
    """Only allow redirects within this site."""
    # "/\\evil.com" is treated like "//evil.com" by browsers, so backslashes are refused too.
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    if urlparse(target).netloc or any(ord(c) < 32 for c in target):
        return "/"
    return target


# ------------------------------------------------------------------ PCs (agents)
@router.get("/pcs", response_class=HTMLResponse)
def pcs_page(request: Request, code: str | None = None, session: Session = DB):
    agents = {a.host: a for a in session.scalars(select(Agent))}
    volumes = list(session.scalars(select(Volume)))
    per_host: dict[str, list[Volume]] = {}
    for v in volumes:
        per_host.setdefault(v.host or "unknown", []).append(v)
    hosts = sorted(set(agents) | set(per_host))
    rows = [
        {
            "host": h,
            "agent": agents.get(h),
            "online": bool(agents.get(h))
            and services.aware(agents[h].last_poll_at) is not None
            and (services.utcnow() - services.aware(agents[h].last_poll_at)).total_seconds()
            < services.AGENT_ONLINE_SECONDS,
            "drives": per_host.get(h, []),
        }
        for h in hosts
        if h != "init-check"
    ]
    keys = list(session.scalars(select(AgentKey).order_by(AgentKey.created_at.desc())))
    return render(
        request,
        session,
        "pcs.html",
        rows=rows,
        keys=keys,
        code=code,
        lan_url=get_settings().lan_url,
        minutes=auth.PAIRING_MINUTES,
    )


@router.post("/pcs/pair")
def create_pairing_code(request: Request, session: Session = DB):
    same_origin(request)
    pc = auth.new_pairing_code(session)
    return RedirectResponse(f"/pcs?code={pc.code}", status_code=303)


@router.post("/pcs/keys/{key_id}/revoke")
def revoke_key(request: Request, key_id: int, session: Session = DB):
    same_origin(request)
    key = session.get(AgentKey, key_id)
    if key is not None and key.revoked_at is None:
        key.revoked_at = services.utcnow()
        session.commit()
    return back("/pcs", msg=f"Access for {key.name if key else 'that PC'} was revoked")


class ScanControlIn(BaseModel):
    action: Literal["pause", "resume", "stop"]


@router.post("/ui/scans/{scan_id}/control")
def ui_scan_control(request: Request, scan_id: int, body: ScanControlIn, session: Session = DB):
    same_origin(request)
    try:
        services.control_scan(session, scan_id, body.action)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return services.status(session)
