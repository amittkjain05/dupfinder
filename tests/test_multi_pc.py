# SPDX-License-Identifier: Apache-2.0
"""Web UI login, joining other PCs with pairing codes, and deleting across PCs."""

import os
import re
from datetime import timedelta

import pytest

from dupfinder_agent.client import ServerClient, ServerError, pair
from dupfinder_agent.config import Config
from dupfinder_agent.scanner import scan_volume
from dupfinder_agent.trash import Deleter, Locator
from dupfinder_agent.volumes import identify_marked

BIG = os.urandom(300_000)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture()
def anon(app_client):
    """A second browser that is not logged in."""
    from fastapi.testclient import TestClient

    with TestClient(app_client.app) as c:
        yield c


# ------------------------------------------------------------------ login
def test_pages_and_api_need_login(anon):
    r = anon.get("/duplicates", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=/duplicates")
    assert anon.get("/api/duplicates").status_code == 401
    assert anon.get("/api/status").status_code == 401
    assert anon.get("/healthz").status_code == 200
    assert anon.get("/login").status_code == 200


def test_wrong_password_and_rate_limit(anon):
    from app import auth

    auth.login_limiter.reset("testclient")
    r = anon.post("/login", data={"password": "nope", "next": "/"})
    assert r.status_code == 401 and "Wrong password" in r.text
    for _ in range(10):
        anon.post("/login", data={"password": "nope", "next": "/"})
    r = anon.post("/login", data={"password": "test-pass", "next": "/"})  # even the right one
    assert "Too many" in r.text
    auth.login_limiter.reset("testclient")
    r = anon.post("/login", data={"password": "test-pass", "next": "/volumes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/volumes"


def test_login_redirect_stays_on_site(anon):
    r = anon.post("/login", data={"password": "test-pass", "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_agent_token_still_works_without_login(anon):
    cfg = Config(server_url="http://testserver", agent_token="test-key")
    assert "busy" in ServerClient(cfg, http=anon).status()


# ------------------------------------------------------------------ pairing
def new_code(app_client) -> str:
    r = app_client.post("/pcs/pair", follow_redirects=False)
    return re.search(r"code=([A-Z0-9]+)", r.headers["location"]).group(1)


def test_pair_revoke_flow(app_client, anon):
    code = new_code(app_client)
    assert code in app_client.get(f"/pcs?code={code}").text.replace("-", "")
    token = pair("http://testserver", code[:3] + "-" + code[3:].lower(), "LAPTOP-2", http=anon)

    cfg = Config(server_url="http://testserver", agent_token=token)
    laptop2 = ServerClient(cfg, http=anon)
    v = laptop2.register(
        {"uuid": "11111111-2222-3333-4444-555555555555", "name": "LAPTOP-2 C:", "kind": "fixed"}
    )
    assert v["is_new"]
    assert "LAPTOP-2" in app_client.get("/pcs").text

    with pytest.raises(ServerError, match="already used"):
        pair("http://testserver", code, "SOMEONE", http=anon)

    from app.db import _SessionLocal
    from app.models import AgentKey

    with _SessionLocal() as s:
        key_id = s.query(AgentKey).one().id
    app_client.post(f"/pcs/keys/{key_id}/revoke")
    with pytest.raises(ServerError, match="rejected the agent token"):
        laptop2.status()


def test_expired_code_rejected(app_client, anon):
    from app.db import _SessionLocal
    from app.models import PairingCode, utcnow

    code = new_code(app_client)
    with _SessionLocal() as s:
        s.get(PairingCode, code).expires_at = utcnow() - timedelta(minutes=1)
        s.commit()
    with pytest.raises(ServerError, match="expired"):
        pair("http://testserver", code, "LATE", http=anon)


def test_cli_join(app_client, anon, tmp_path, monkeypatch):
    from dupfinder_agent import cli
    from dupfinder_agent.config import load_config

    monkeypatch.setenv("DUPFINDER_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("DUPFINDER_AGENT_TOKEN", raising=False)
    monkeypatch.setattr(cli, "pair", lambda url, code, name: pair(url, code, name, http=anon))
    monkeypatch.setattr(cli, "ServerClient", lambda cfg: ServerClient(cfg, http=anon))
    code = new_code(app_client)
    assert cli.main(["join", "192.168.1.20", "--code", code]) == 0
    cfg = load_config()
    assert cfg.server_url == "http://192.168.1.20:8080" and len(cfg.agent_token) > 30


def test_cli_set_password(tmp_path, monkeypatch):
    from app.auth import verify_password
    from dupfinder_agent import cli
    from dupfinder_agent.config import read_env

    (tmp_path / ".env").write_text("AGENT_TOKEN=x\nSESSION_SECRET=generated-by-setup\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("correct horse battery\n"))
    assert cli.main(["set-password", "--stdin"]) == 0
    env = read_env(tmp_path / ".env")
    assert verify_password("correct horse battery", env["UI_PASSWORD_HASH"])
    assert not verify_password("wrong", env["UI_PASSWORD_HASH"])
    assert env["SESSION_SECRET"] != "generated-by-setup"


# ------------------------------------------------------------------ deleting across PCs
@pytest.fixture()
def two_pcs(agent, app_client, tmp_path, monkeypatch):
    """photo.jpg on PC-A's drive and on PC-B's drive. Each PC only sees its own drive."""
    import socket

    from dupfinder_agent.scanner import hash_requested

    cfg, client = agent
    real_hostname = socket.gethostname
    a_dir, b_dir = tmp_path / "pcA", tmp_path / "pcB"
    write(a_dir / "Pictures" / "photo.jpg", BIG)
    write(b_dir / "Backup" / "photo.jpg", BIG)
    vol_a = identify_marked(str(a_dir), kind="fixed", name="PC-A C:")
    vol_b = identify_marked(str(b_dir), kind="fixed", name="PC-B C:")
    monkeypatch.setattr(socket, "gethostname", lambda: "PC-A")
    scan_volume(client, vol_a, [""], cfg)
    monkeypatch.setattr(socket, "gethostname", lambda: "PC-B")
    scan_volume(client, vol_b, [""], cfg)
    # PC-A's agent confirms its own file when asked (as the watcher does).
    for req in client.work("PC-A", [vol_a.uuid])["hash_requests"]:
        hash_requested(client, vol_a, req["files"])
    monkeypatch.setattr(socket, "gethostname", real_hostname)
    group = client.duplicates("cross_pc")[0]
    files = {m["host"]: m for m in group["members"]}
    return {
        "client": client,
        "ui": app_client,
        "group": group,
        "files": files,
        "a": (vol_a, a_dir),
        "b": (vol_b, b_dir),
    }


def test_cross_pc_scope(two_pcs):
    assert two_pcs["group"]["file_count"] == 2
    assert {m["host"] for m in two_pcs["group"]["members"]} == {"PC-A", "PC-B"}


def mark(w, keep_host, delete_host):
    gid = w["group"]["id"]
    w["ui"].post(
        "/duplicates/delete",
        data={
            f"keep-{gid}": str(w["files"][keep_host]["file_id"]),
            "delete": [f"{gid}:{w['files'][delete_host]['file_id']}"],
        },
    )


def run(w, pc):
    vol, _ = w[pc]
    work = w["client"].work(pc, [vol.uuid])
    d = Deleter(w["client"], Locator({vol.uuid: vol}))
    return [d.verify_keep(i) for i in work["verify_items"]], [d.process(i) for i in work["delete_items"]]


def test_delete_waits_for_other_pc_to_confirm_kept_copy(two_pcs):
    w = two_pcs
    mark(w, keep_host="PC-A", delete_host="PC-B")

    _, [outcome] = run(w, "b")  # PC-B can't see PC-A's drive
    assert outcome.status == "skipped" and "Waiting for PC-A" in outcome.message
    assert (w["b"][1] / "Backup" / "photo.jpg").exists()

    [check], [] = run(w, "a")  # PC-A re-checks its copy
    assert check.status == "verified"

    _, [outcome] = run(w, "b")  # now PC-B goes ahead
    assert outcome.status == "trashed"
    assert not (w["b"][1] / "Backup" / "photo.jpg").exists()
    assert (w["a"][1] / "Pictures" / "photo.jpg").exists()


def test_changed_kept_copy_on_other_pc_blocks_delete(two_pcs):
    w = two_pcs
    mark(w, keep_host="PC-A", delete_host="PC-B")
    write(w["a"][1] / "Pictures" / "photo.jpg", b"edited since the scan")
    [check], [] = run(w, "a")
    assert check.status == "failed"
    assert run(w, "b") == ([], [])  # item is failed: nothing more to do
    assert (w["b"][1] / "Backup" / "photo.jpg").exists()
    page = w["ui"].get("/trash").text
    assert "the copy you keep" in page


def test_other_pcs_files_are_never_read_and_get_hashed_by_their_own_agent(
    agent, app_client, tmp_path, monkeypatch
):
    """PC-A scanned first (its photo had no match yet). PC-B then scans the same photo.

    PC-B must NOT read PC-A's drive path (on real PCs that path would be PC-B's own C:\\...).
    Instead PC-A's agent gets a hash request, and the group becomes confirmed.
    """
    import socket

    from dupfinder_agent import scanner
    from dupfinder_agent.watcher import Watcher

    cfg, client = agent
    a_dir, b_dir = tmp_path / "pcA", tmp_path / "pcB"
    write(a_dir / "photo.jpg", BIG)
    write(b_dir / "copy.jpg", BIG)
    vol_a = identify_marked(str(a_dir), kind="fixed", name="PC-A C:")
    vol_b = identify_marked(str(b_dir), kind="fixed", name="PC-B C:")

    monkeypatch.setattr(socket, "gethostname", lambda: "PC-A")
    scan_volume(client, vol_a, [""], cfg)
    monkeypatch.setattr(socket, "gethostname", lambda: "PC-B")
    read_by_b = []
    real_full = scanner.hashing.full_hash
    monkeypatch.setattr(
        scanner.hashing, "full_hash", lambda p, on_chunk=None: read_by_b.append(p) or real_full(p)
    )
    scan_volume(client, vol_b, [""], cfg)
    assert not any(str(a_dir) in p for p in read_by_b)  # PC-B never touched PC-A's path
    assert client.duplicates() == []  # not confirmed yet

    monkeypatch.setattr(socket, "gethostname", lambda: "PC-A")
    w = Watcher(cfg, client)
    w.mounted[vol_a.uuid] = vol_a
    w.poll_work()
    kind, req = w.jobs.get_nowait()
    assert kind == "hash" and req["files"][0]["path"] == "photo.jpg"
    scanner.hash_requested(client, vol_a, req["files"])
    [g] = client.duplicates("cross_pc")
    assert g["file_count"] == 2
