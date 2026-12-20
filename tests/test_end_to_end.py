# SPDX-License-Identifier: Apache-2.0
"""Agent + server together: PC folder, two USB drives, rescans and deletions."""

import os

from dupfinder_agent.scanner import scan_volume
from dupfinder_agent.volumes import identify_marked, read_marker

BIG = os.urandom(300_000)  # > 128 KB, so it goes through partial + full hashing
SMALL = b"hello duplicate world\n" * 10


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def setup_drives(tmp_path):
    pc, usb1, usb2 = tmp_path / "pc", tmp_path / "usb1", tmp_path / "usb2"
    write(pc / "Photos" / "beach.jpg", BIG)
    write(pc / "Docs" / "notes.txt", SMALL)
    write(pc / "Docs" / "unique.txt", b"only here")
    write(pc / "Docs" / "empty.txt", b"")  # ignored (min_size=1)
    # Same size and same first/last 64 KB as BIG but different middle -> NOT a duplicate.
    tricky = bytearray(BIG)
    tricky[150_000] ^= 0xFF
    write(pc / "Photos" / "beach-edited.jpg", bytes(tricky))

    write(usb1 / "backup" / "beach copy.jpg", BIG)
    write(usb1 / "notes.txt", SMALL)
    write(usb1 / "notes (2).txt", SMALL)
    write(usb2 / "old" / "beach.jpg", BIG)
    return pc, usb1, usb2


def test_full_flow(agent, tmp_path):
    cfg, client = agent
    pc_dir, usb1_dir, usb2_dir = setup_drives(tmp_path)

    pc = identify_marked(str(pc_dir), kind="fixed", name="My PC")
    usb1 = identify_marked(str(usb1_dir), kind="removable", name="Blue-Sandisk")

    r1 = scan_volume(client, pc, [""], cfg)
    assert r1.files_seen == 4  # .dupfinder marker dir and the empty file are skipped
    assert r1.groups_on_volume == 0

    r2 = scan_volume(client, usb1, [""], cfg)
    assert r2.groups_on_volume == 2

    groups = client.duplicates("pc_usb")
    assert len(groups) == 2
    by_size = {g["size"]: g for g in groups}
    assert by_size[len(BIG)]["file_count"] == 2  # edited copy is not included
    assert by_size[len(SMALL)]["file_count"] == 3
    paths = {m["path"] for m in by_size[len(BIG)]["members"]}
    assert paths == {"Photos/beach.jpg", "backup/beach copy.jpg"}

    # A second USB drive is compared against the PC *and* the first USB drive,
    # even though usb1 doesn't need to be re-hashed.
    usb2 = identify_marked(str(usb2_dir), kind="removable", name="Red-Kingston")
    r3 = scan_volume(client, usb2, [""], cfg)
    assert r3.groups_on_volume == 1
    big = next(g for g in client.duplicates("usb_usb"))
    assert big["file_count"] == 3 and big["volume_count"] == 3

    stats = client.stats()
    assert stats["groups"] == 2
    assert stats["wasted_bytes"] == 2 * len(BIG) + 2 * len(SMALL)

    # Deleting a file and rescanning removes it from the results.
    (usb1_dir / "notes (2).txt").unlink()
    r4 = scan_volume(client, usb1, [""], cfg)
    assert r4.files_removed == 1
    small = next(g for g in client.duplicates() if g["size"] == len(SMALL))
    assert small["file_count"] == 2

    csv = client.duplicates_csv("all").decode()
    assert "Blue-Sandisk" in csv and "Red-Kingston" in csv


def test_drive_identity_survives_letter_change(agent, tmp_path):
    cfg, client = agent
    usb = tmp_path / "E"
    write(usb / "a.bin", SMALL)
    first = identify_marked(str(usb), kind="removable", name="Travel")
    scan_volume(client, first, [""], cfg)

    moved = tmp_path / "F"  # same stick, new drive letter
    usb.rename(moved)
    again = identify_marked(str(moved), kind="removable")
    assert again.uuid == first.uuid and again.name == "Travel"
    assert len(client.volumes()) == 1


def test_rename_in_ui_updates_marker(agent, app_client, tmp_path):
    cfg, client = agent
    usb = tmp_path / "usb"
    write(usb / "a.bin", SMALL)
    vol = identify_marked(str(usb), kind="removable", name="USB-1234")
    scan_volume(client, vol, [""], cfg)

    resp = app_client.post(f"/volumes/{vol.uuid}/rename", data={"name": "Holiday stick"})
    assert resp.status_code == 200  # followed the redirect

    vol = identify_marked(str(usb), kind="removable")
    scan_volume(client, vol, [""], cfg)
    assert read_marker(str(usb))["name"] == "Holiday stick"


def test_unconfirmed_when_other_drive_offline(agent, app_client, tmp_path):
    """A big file whose match was indexed earlier but never fully hashed stays 'unconfirmed'."""
    cfg, client = agent
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "big.bin", BIG)
    va = identify_marked(str(a), kind="removable", name="A")
    scan_volume(client, va, [""], cfg)  # alone: no full hash needed

    write(b / "big.bin", BIG)
    vb = identify_marked(str(b), kind="removable", name="B")
    import shutil

    shutil.rmtree(a)  # drive A is unplugged now; the agent can't hash its file
    scan_volume(client, vb, [""], cfg)

    assert client.duplicates() == []
    unconfirmed = app_client.get("/api/duplicates", params={"confirmed": "false"}).json()
    assert len(unconfirmed) == 1 and unconfirmed[0]["file_count"] == 2


def test_pc_copy_is_verified_when_usb_scanned_later(agent, tmp_path):
    """PC has one big file (never fully hashed); a USB with the same file confirms both."""
    cfg, client = agent
    pc, usb = tmp_path / "pc", tmp_path / "usb"
    write(pc / "Pictures" / "trip.jpg", BIG)
    write(usb / "DCIM" / "IMG_1.jpg", BIG)
    scan_volume(client, identify_marked(str(pc), kind="fixed", name="PC"), [""], cfg)
    scan_volume(client, identify_marked(str(usb), kind="removable", name="Stick"), [""], cfg)
    groups = client.duplicates("pc_usb")
    assert len(groups) == 1 and groups[0]["file_count"] == 2
    assert client.stats()["unconfirmed_groups"] == 0


def test_watcher_answers_browse_and_runs_requested_scan(agent, app_client, tmp_path):
    """The agent's poll loop: folder browsing from the UI and a UI-requested scan."""
    from dupfinder_agent.watcher import Watcher

    cfg, client = agent
    usb = tmp_path / "usb"
    write(usb / "Photos" / "a.jpg", SMALL)
    write(usb / "Photos" / "b.jpg", SMALL)
    write(usb / "Other" / "c.jpg", SMALL)
    vol = identify_marked(str(usb), kind="removable", name="Stick")
    client.register(vol.payload())

    w = Watcher(cfg, client)
    w.mounted[vol.uuid] = vol

    rid = app_client.post(f"/ui/volumes/{vol.uuid}/browse", json={"path": ""}).json()["id"]
    w.poll_work()
    assert app_client.get(f"/ui/browse/{rid}").json()["folders"] == ["Other", "Photos"]

    app_client.post(f"/ui/volumes/{vol.uuid}/roots", json={"roots": ["Photos"]})
    app_client.post(f"/volumes/{vol.uuid}/scan")
    w.poll_work()
    kind, req = w.jobs.get_nowait()
    w.run_scan(req)
    [g] = client.duplicates()
    assert sorted(m["path"] for m in g["members"]) == ["Photos/a.jpg", "Photos/b.jpg"]  # Other/ not scanned

    # Narrowing the folder selection drops files outside it right away.
    app_client.post(f"/ui/volumes/{vol.uuid}/roots", json={"roots": ["Other"]})
    assert client.duplicates() == []


def test_finish_refused_if_usb_unplugged_mid_scan(agent, tmp_path, monkeypatch):
    import pytest

    from dupfinder_agent import scanner

    cfg, client = agent
    usb = tmp_path / "usb"
    write(usb / "a.bin", SMALL)
    vol = identify_marked(str(usb), kind="removable", name="Stick")
    scan_volume(client, vol, [""], cfg)
    assert len(client.volumes()) == 1

    real_candidates = client.candidates

    def unplug(scan_id):
        import shutil

        shutil.rmtree(usb)
        return real_candidates(scan_id)

    monkeypatch.setattr(client, "candidates", unplug)
    with pytest.raises(OSError, match="disconnected"):
        scanner.scan_volume(client, vol, [""], cfg)
    # The index still has the file, and no scan is left "running".
    assert client.status()["busy"] is False


def test_pause_resume_and_stop(agent, app_client, tmp_path, monkeypatch):
    """Pause and Stop buttons: the agent waits while paused and abandons the scan on Stop."""
    import threading
    import time as _time

    from dupfinder_agent import scanner

    monkeypatch.setattr(scanner, "CONTROL_SECONDS", 0.05)
    cfg, client = agent
    usb = tmp_path / "usb"
    for i in range(30):
        write(usb / f"f{i}.bin", SMALL + bytes([i]))
    vol = identify_marked(str(usb), kind="removable", name="Stick")

    # Slow the walk down a little so we can press the buttons mid-scan.
    real_walk = scanner.walk

    def slow_walk(*a, **k):
        for item in real_walk(*a, **k):
            _time.sleep(0.03)
            yield item

    monkeypatch.setattr(scanner, "walk", slow_walk)
    result = {}

    def run():
        try:
            result["r"] = scanner.scan_volume(client, vol, [""], cfg)
        except scanner.ScanStopped as exc:
            result["stopped"] = exc

    def control(action):
        sid = app_client.get("/api/status").json()["activity"]["scan_id"]
        return app_client.post(f"/ui/scans/{sid}/control", json={"action": action}).json()

    # Pause, check it really waits, then resume and let it finish.
    t = threading.Thread(target=run)
    t.start()
    _time.sleep(0.3)
    st = control("pause")
    assert st["activity"]["paused"] and st["activity"]["message"].startswith("Paused")
    _time.sleep(0.4)
    seen = app_client.get("/api/status").json()["activity"]["files_seen"]
    _time.sleep(0.4)
    assert app_client.get("/api/status").json()["activity"]["files_seen"] == seen  # not moving
    control("resume")
    t.join(10)
    assert result["r"].files_seen == 30

    # Stop: the scan ends as "stopped", the lock is released, nothing is removed.
    result.clear()
    t = threading.Thread(target=run)
    t.start()
    _time.sleep(0.3)
    control("stop")
    t.join(10)
    assert "stopped" in result
    assert app_client.get("/api/status").json()["busy"] is False
    assert len(client.volumes()) == 1
    assert app_client.get("/api/status").json()["activity"] is None  # nothing running any more
    from app.db import _SessionLocal
    from app.models import Scan

    with _SessionLocal() as s:
        assert [x.status for x in s.query(Scan).order_by(Scan.id)] == ["done", "stopped"]
