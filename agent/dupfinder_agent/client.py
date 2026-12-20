# SPDX-License-Identifier: Apache-2.0
"""HTTP client for the DupFinder server API."""

from __future__ import annotations

import httpx

from .config import Config


class ServerError(RuntimeError):
    pass


class Conflict(ServerError):
    """409: the server refused because something else is running or the item changed state."""


TOKEN_HELP = (
    "The server rejected the agent token. In the dupfinder folder run `dupfinder-agent init` "
    "(it copies AGENT_TOKEN from .env), or run setup.cmd again."
)


class ServerClient:
    def __init__(self, cfg: Config, http: httpx.Client | None = None):
        # Generous read timeout: finishing a scan of a large drive can take a while on the server,
        # especially under Docker Desktop. Connecting must still be quick.
        self.http = http or httpx.Client(base_url=cfg.server_url, timeout=httpx.Timeout(600.0, connect=10.0))
        self.http.headers["X-Agent-Token"] = cfg.agent_token

    def _call(self, method: str, url: str, **kwargs):
        try:
            resp = self.http.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            if isinstance(exc, httpx.ConnectTimeout):
                raise ServerError(
                    "Can't connect to the DupFinder server. Is Docker Desktop running? "
                    "(`docker compose up -d`)"
                ) from exc
            raise ServerError(
                f"The DupFinder server took too long to answer {method} {url}. It may be overloaded; "
                "check `docker compose logs server`."
            ) from exc
        except httpx.HTTPError as exc:
            raise ServerError(
                f"Can't reach the DupFinder server ({exc}). Is Docker running (`docker compose up -d`)?"
            ) from exc
        if resp.status_code == 401:
            raise ServerError(TOKEN_HELP)
        if resp.status_code == 409:
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = resp.text
            raise Conflict(detail or "Conflict")
        if resp.status_code >= 400:
            raise ServerError(f"{method} {url} failed: {resp.status_code} {resp.text[:300]}")
        return resp

    # volumes
    def register(self, payload: dict) -> dict:
        return self._call("POST", "/api/volumes/register", json=payload).json()

    def volumes(self) -> list[dict]:
        return self._call("GET", "/api/volumes").json()

    def heartbeat(self, host: str, mounted: list[dict]) -> None:
        self._call("POST", "/api/agents/heartbeat", json={"host": host, "mounted": mounted})

    def roots(self, volume_uuid: str) -> dict:
        """{"roots": [...chosen], "effective": [...what a scan covers]}"""
        return self._call("GET", f"/api/volumes/{volume_uuid}/roots").json()

    def set_roots(self, volume_uuid: str, roots: list[str]) -> dict:
        return self._call("PUT", f"/api/volumes/{volume_uuid}/roots", json={"roots": roots}).json()

    # work from the web UI
    def work(self, host: str, uuids: list[str], fresh: bool = False) -> dict:
        params = {"host": host, "uuids": ",".join(uuids), "fresh": str(fresh).lower()}
        return self._call("GET", "/api/agent/work", params=params).json()

    def browse_result(self, request_id: int, folders: list[str] | None = None, error: str | None = None):
        self._call("POST", f"/api/browse/{request_id}", json={"folders": folders, "error": error})

    def update_item(self, item_id: int, status: str, **fields) -> dict:
        body = {"status": status, **fields}
        return self._call("POST", f"/api/delete-items/{item_id}", json=body).json()

    def keep_check(self, item_id: int, ok: bool, message: str | None = None) -> None:
        self._call("POST", f"/api/delete-items/{item_id}/keep-check", json={"ok": ok, "message": message})

    def update_request(self, request_id: int, status: str, message: str | None = None) -> None:
        self._call("POST", f"/api/scan-requests/{request_id}", json={"status": status, "message": message})

    # scans
    def start_scan(self, volume_uuid: str, roots: list[str]) -> int:
        body = {"volume_uuid": volume_uuid, "roots": roots}
        return self._call("POST", "/api/scans", json=body).json()["scan_id"]

    def add_files(self, scan_id: int, files: list[dict]) -> list[str]:
        resp = self._call("POST", f"/api/scans/{scan_id}/files", json={"files": files})
        return resp.json()["paths"]

    def add_hashes(self, scan_id: int, hashes: list[dict]) -> None:
        self._call("POST", f"/api/scans/{scan_id}/hashes", json={"hashes": hashes})

    def candidates(self, scan_id: int) -> list[str]:
        return self._call("POST", f"/api/scans/{scan_id}/candidates").json()["paths"]

    def peer_candidates(self, scan_id: int) -> list[dict]:
        return self._call("POST", f"/api/scans/{scan_id}/peer-candidates").json()

    def add_volume_hashes(self, volume_uuid: str, hashes: list[dict], rebuild: bool = False) -> None:
        params = {"rebuild": "true"} if rebuild else None
        self._call("POST", f"/api/volumes/{volume_uuid}/hashes", json={"hashes": hashes}, params=params)

    def finish(self, scan_id: int, errors: int) -> dict:
        return self._call("POST", f"/api/scans/{scan_id}/finish", json={"errors": errors}).json()

    def abort(self, scan_id: int, stopped: bool = False) -> None:
        params = {"stopped": "true"} if stopped else None
        self._call("POST", f"/api/scans/{scan_id}/abort", params=params)

    def scan_control(self, scan_id: int) -> str:
        """ "run", "pause" or "stop" (set with the buttons in the web UI)."""
        return self._call("GET", f"/api/scans/{scan_id}/control").json()["control"]

    # results
    def status(self) -> dict:
        return self._call("GET", "/api/status").json()

    def stats(self) -> dict:
        return self._call("GET", "/api/stats").json()

    def duplicates(self, scope: str = "all", volume: str | None = None, limit: int = 500) -> list[dict]:
        params = {"scope": scope, "limit": limit}
        if volume:
            params["volume"] = volume
        return self._call("GET", "/api/duplicates", params=params).json()

    def duplicates_csv(self, scope: str = "all", volume: str | None = None) -> bytes:
        params = {"scope": scope}
        if volume:
            params["volume"] = volume
        return self._call("GET", "/api/duplicates.csv", params=params).content


def pair(server_url: str, code: str, name: str, http: httpx.Client | None = None) -> str:
    """Exchange a pairing code from the web UI for this PC's own agent token."""
    client = http or httpx.Client(base_url=server_url.rstrip("/"), timeout=httpx.Timeout(30.0, connect=10.0))
    try:
        resp = client.post("/api/pair", json={"code": code, "name": name})
    except httpx.HTTPError as exc:
        raise ServerError(
            f"Can't reach the DupFinder server at {server_url} ({exc}). Check the address, that both PCs "
            "are on the same Wi-Fi, and that the server PC ran `setup.cmd -AllowNetwork`."
        ) from exc
    if resp.status_code != 200:
        try:
            detail = resp.json().get("detail")
        except ValueError:
            detail = resp.text[:200]
        raise ServerError(detail or f"Pairing failed ({resp.status_code})")
    return resp.json()["token"]
