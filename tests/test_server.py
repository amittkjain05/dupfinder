# SPDX-License-Identifier: Apache-2.0
import uuid


def register(client, kind="removable", name="Stick"):
    return client.register({"uuid": str(uuid.uuid4()), "name": name, "kind": kind})


def test_requires_agent_token(app_client):
    body = {"uuid": str(uuid.uuid4()), "name": "x", "kind": "removable"}
    assert app_client.post("/api/volumes/register", json=body).status_code == 401
    r = app_client.post("/api/volumes/register", json=body, headers={"X-Agent-Token": "wrong"})
    assert r.status_code == 401
    assert "agent token" in r.json()["detail"]


def test_pages_render(agent, app_client):
    _, client = agent
    v = register(client)
    assert v["is_new"] and v["online"]
    for url in ["/", "/volumes", f"/volumes/{v['uuid']}", "/duplicates?scope=pc_usb", "/trash", "/healthz"]:
        assert app_client.get(url).status_code == 200, url


def test_scan_request_flow(agent, app_client):
    _, client = agent
    v = register(client)
    app_client.post(f"/volumes/{v['uuid']}/scan")
    app_client.post(f"/volumes/{v['uuid']}/scan")  # double click doesn't queue twice
    pending = client.work("pc", [v["uuid"]])["scan_requests"]
    assert len(pending) == 1
    client.update_request(pending[0]["id"], "done", "ok")
    assert client.work("pc", [v["uuid"]])["scan_requests"] == []


def test_pc_drive_needs_folders_before_scan(agent, app_client):
    _, client = agent
    v = register(client, kind="fixed", name="PC C:")
    r = app_client.post(f"/volumes/{v['uuid']}/scan")
    assert "Choose at least one folder" in r.text
    assert client.work("pc", [v["uuid"]])["scan_requests"] == []


def test_cross_site_form_post_rejected(agent, app_client):
    _, client = agent
    v = register(client)
    r = app_client.post(
        f"/volumes/{v['uuid']}/rename", data={"name": "evil"}, headers={"Origin": "https://evil.example"}
    )
    assert r.status_code == 403


def test_roots_are_normalized(agent, app_client):
    _, client = agent
    v = register(client, kind="fixed")
    r = app_client.post(
        f"/ui/volumes/{v['uuid']}/roots",
        json={"roots": ["Users/me/Pictures", "Users/me/Pictures/2024", "Users\\me\\Music\\", "../etc"]},
    ).json()
    assert r["roots"] == ["Users/me/Music", "Users/me/Pictures"]
    assert client.roots(v["uuid"])["effective"] == ["Users/me/Music", "Users/me/Pictures"]
    # USB drive with nothing chosen = whole drive; PC drive with nothing chosen = nothing.
    usb = register(client)
    assert client.roots(usb["uuid"])["effective"] == [""]
    client.set_roots(v["uuid"], [])
    assert client.roots(v["uuid"])["effective"] == []


def test_only_one_scan_at_a_time(agent, app_client):
    _, client = agent
    a, b = register(client, name="A"), register(client, name="B")
    first = client.start_scan(a["uuid"], [""])
    status = app_client.get("/api/status").json()
    assert status["busy"] and "Scanning A" in status["activity"]["message"]

    # Second scan is refused by the API...
    from dupfinder_agent.client import Conflict

    try:
        client.start_scan(b["uuid"], [""])
        raise AssertionError("expected Conflict")
    except Conflict as exc:
        assert "already running" in str(exc)
    # ...and by the UI (button would be disabled, but the server checks too).
    r = app_client.post(f"/volumes/{b['uuid']}/scan")
    assert "Please wait" in r.text
    page = app_client.get(f"/volumes/{b['uuid']}").text
    assert "data-mutate disabled" in page

    client.abort(first)
    assert app_client.get("/api/status").json()["busy"] is False


def test_browse_mailbox(agent, app_client):
    _, client = agent
    v = register(client)
    rid = app_client.post(f"/ui/volumes/{v['uuid']}/browse", json={"path": "Photos"}).json()["id"]
    assert app_client.get(f"/ui/browse/{rid}").json()["status"] == "pending"
    work = client.work("pc", [v["uuid"]])
    assert work["browse_requests"] == [{"id": rid, "volume_uuid": v["uuid"], "path": "Photos"}]
    client.browse_result(rid, folders=["b", "A"])
    r = app_client.get(f"/ui/browse/{rid}").json()
    assert r["status"] == "done" and r["folders"] == ["A", "b"]


def test_agent_online_flag(agent, app_client):
    _, client = agent
    assert app_client.get("/api/status").json()["agent_online"] is False
    client.work("my-pc", [])
    assert app_client.get("/api/status").json()["agent_online"] is True


def test_schema_upgrade_adds_new_columns(tmp_path):
    """A database created by v0.1 (without new columns) is upgraded in place."""
    from sqlalchemy import create_engine, inspect, text

    from app.db import create_schema

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE scans (id INTEGER PRIMARY KEY, volume_id INTEGER, roots TEXT)"))
    create_schema(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("scans")}
    assert "last_activity_at" in cols and "files_seen" in cols
