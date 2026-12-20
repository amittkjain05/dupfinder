# SPDX-License-Identifier: Apache-2.0
"""Deleting duplicate copies: trash folder, safety checks, unplugged drives, restore, purge."""

import os
import shutil

import pytest

from dupfinder_agent.client import ServerError
from dupfinder_agent.scanner import scan_volume
from dupfinder_agent.trash import Deleter, Locator
from dupfinder_agent.volumes import identify_marked

BIG = os.urandom(300_000)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture()
def world(agent, app_client, tmp_path):
    """A PC folder and a USB stick that both hold photo.jpg, already scanned."""
    cfg, client = agent
    pc_dir, usb_dir = tmp_path / "pc", tmp_path / "usb"
    write(pc_dir / "Pictures" / "photo.jpg", BIG)
    write(usb_dir / "DCIM" / "photo.jpg", BIG)
    pc = identify_marked(str(pc_dir), kind="fixed", name="PC")
    usb = identify_marked(str(usb_dir), kind="removable", name="Stick")
    scan_volume(client, pc, [""], cfg)
    scan_volume(client, usb, [""], cfg)
    group = client.duplicates()[0]
    by_kind = {m["volume_kind"]: m for m in group["members"]}
    mounted = {pc.uuid: pc, usb.uuid: usb}
    return {
        "cfg": cfg,
        "client": client,
        "ui": app_client,
        "group": group,
        "pc_file": by_kind["fixed"],
        "usb_file": by_kind["removable"],
        "pc_dir": pc_dir,
        "usb_dir": usb_dir,
        "mounted": mounted,
    }


def mark(w, keep, delete):
    gid = w["group"]["id"]
    return w["ui"].post(
        "/duplicates/delete",
        data={f"keep-{gid}": str(keep["file_id"]), "delete": [f"{gid}:{delete['file_id']}"]},
    )


def run_agent(w, mounted=None):
    mounted = w["mounted"] if mounted is None else mounted
    deleter = Deleter(w["client"], Locator(mounted))
    items = w["client"].work("pc", list(mounted))["delete_items"]
    return [deleter.process(item) for item in items]


def items(w, status=None):
    from app.db import _SessionLocal
    from app.models import DeleteItem

    with _SessionLocal() as s:
        rows = s.query(DeleteItem).all()
        return [r for r in rows if status is None or r.status == status]


def trash_files(root):
    found = []
    for dirpath, _, files in os.walk(root / ".dupfinder" / "trash"):
        found += [os.path.join(dirpath, f) for f in files if f != "journal.jsonl"]
    return found


def test_delete_moves_copy_to_trash_and_updates_results(world):
    w = world
    r = mark(w, keep=w["pc_file"], delete=w["usb_file"])
    assert "marked for deletion" in r.text
    # Marked copies are shown as such and can't be selected again.
    assert "Marked for deletion" in w["ui"].get("/duplicates").text

    [outcome] = run_agent(w)
    assert outcome.status == "trashed"
    assert not (w["usb_dir"] / "DCIM" / "photo.jpg").exists()
    assert (w["pc_dir"] / "Pictures" / "photo.jpg").exists()  # the kept copy is untouched
    [moved] = trash_files(w["usb_dir"])
    assert open(moved, "rb").read() == BIG
    journal = (w["usb_dir"] / ".dupfinder" / "trash" / "journal.jsonl").read_text()
    assert '"action": "move"' in journal
    assert w["client"].duplicates() == []  # no longer a duplicate
    assert "Stick" in w["ui"].get("/trash").text

    # Restore puts it back and the duplicate group returns.
    [item] = items(w, "trashed")
    w["ui"].post("/trash/restore", data={"item": [str(item.id)]})
    [outcome] = run_agent(w)
    assert outcome.status == "restored"
    assert (w["usb_dir"] / "DCIM" / "photo.jpg").read_bytes() == BIG
    assert len(w["client"].duplicates()) == 1


def test_empty_trash_deletes_permanently(world):
    w = world
    mark(w, keep=w["usb_file"], delete=w["pc_file"])
    run_agent(w)
    assert len(trash_files(w["pc_dir"])) == 1
    w["ui"].post("/trash/empty", data={"volume": w["pc_file"]["volume_uuid"]})
    [outcome] = run_agent(w)
    assert outcome.status == "purged"
    assert trash_files(w["pc_dir"]) == []
    assert (w["usb_dir"] / "DCIM" / "photo.jpg").exists()


def test_usb_not_connected_waits(world):
    w = world
    mark(w, keep=w["pc_file"], delete=w["usb_file"])
    only_pc = {k: v for k, v in w["mounted"].items() if v.kind == "fixed"}
    assert run_agent(w, only_pc) == []  # the agent isn't even given items for unplugged drives
    # Same drive letter now holds a *different* stick: the marker check refuses it.
    other = w["usb_dir"].parent / "other"
    shutil.copytree(w["usb_dir"], other)
    (other / ".dupfinder" / "volume.json").write_text('{"uuid": "00000000-0000-0000-0000-000000000000"}')
    usb = w["mounted"][w["usb_file"]["volume_uuid"]]
    usb.root = str(other)
    assert run_agent(w)[0].status == "skipped"
    assert items(w)[0].status == "pending"


def test_kept_copy_must_be_reachable(world):
    w = world
    mark(w, keep=w["usb_file"], delete=w["pc_file"])
    shutil.move(str(w["usb_dir"]), str(w["usb_dir"]) + "-unplugged")
    only_pc = {k: v for k, v in w["mounted"].items() if v.kind == "fixed"}
    [outcome] = run_agent(w, only_pc)
    assert outcome.status == "skipped"
    assert (w["pc_dir"] / "Pictures" / "photo.jpg").exists()
    assert "copy you keep" in items(w)[0].message


def test_changed_file_is_not_deleted(world):
    w = world
    mark(w, keep=w["pc_file"], delete=w["usb_file"])
    write(w["usb_dir"] / "DCIM" / "photo.jpg", BIG[:-1] + b"X")  # edited after the scan
    [outcome] = run_agent(w)
    assert outcome.status == "failed"
    assert (w["usb_dir"] / "DCIM" / "photo.jpg").exists()


def test_cancel_before_agent_runs(world):
    w = world
    mark(w, keep=w["pc_file"], delete=w["usb_file"])
    pending = w["client"].work("pc", list(w["mounted"]))["delete_items"]
    w["ui"].post("/trash/cancel", data={"item": [str(pending[0]["id"])]})
    outcome = Deleter(w["client"], Locator(w["mounted"])).process(pending[0])  # stale copy of the item
    assert outcome.status == "skipped"
    assert (w["usb_dir"] / "DCIM" / "photo.jpg").exists()


def test_unplugged_after_move_before_report(world, monkeypatch):
    """The move happened but the agent couldn't tell the server: fixed on the next run."""
    w = world
    mark(w, keep=w["pc_file"], delete=w["usb_file"])
    real = w["client"].update_item

    def flaky(item_id, status, **fields):
        if status == "trashed":
            raise ServerError("connection lost")
        return real(item_id, status, **fields)

    monkeypatch.setattr(w["client"], "update_item", flaky)
    [outcome] = run_agent(w)
    assert outcome.status == "skipped"
    assert items(w)[0].status == "in_progress"
    monkeypatch.setattr(w["client"], "update_item", real)

    [outcome] = run_agent(w)  # drive reconnected / agent restarted
    assert outcome.status == "trashed"
    assert "reconnected" in items(w)[0].message
    assert len(trash_files(w["usb_dir"])) == 1


def test_unplugged_during_move(world, monkeypatch):
    """The rename failed (drive pulled out): the file is untouched and the item is retried."""
    w = world
    mark(w, keep=w["pc_file"], delete=w["usb_file"])
    real_rename = os.rename

    def boom(src, dst):
        raise OSError(5, "Device not ready")

    monkeypatch.setattr(os, "rename", boom)
    [outcome] = run_agent(w)
    assert outcome.status == "pending"
    assert (w["usb_dir"] / "DCIM" / "photo.jpg").exists()
    monkeypatch.setattr(os, "rename", real_rename)
    [outcome] = run_agent(w)
    assert outcome.status == "trashed"


def test_in_progress_but_file_never_moved(world):
    """Drive pulled out between 'in_progress' and the move: on reconnect it is simply done."""
    w = world
    mark(w, keep=w["pc_file"], delete=w["usb_file"])
    item = w["client"].work("pc", list(w["mounted"]))["delete_items"][0]
    w["client"].update_item(item["id"], "in_progress", trash_path=".dupfinder/trash/999/photo.jpg")
    [outcome] = run_agent(w)
    assert outcome.status == "trashed"
    assert not (w["usb_dir"] / "DCIM" / "photo.jpg").exists()


def test_delete_refused_while_scanning(world):
    w = world
    w["client"].start_scan(w["usb_file"]["volume_uuid"], [""])
    r = mark(w, keep=w["pc_file"], delete=w["usb_file"])
    assert "Please wait" in r.text
    assert items(w) == []


def test_keep_and_delete_same_file_rejected(world):
    w = world
    r = mark(w, keep=w["pc_file"], delete=w["pc_file"])
    assert "can&#39;t also be deleted" in r.text or "can't also be deleted" in r.text
    assert items(w) == []


# ---------------------------------------------------------------- Recycle Bin fallback
@pytest.fixture()
def no_trash_folder(monkeypatch):
    """Simulate a drive root where the DupFinder trash folder can't be created (e.g. C:\\)."""
    from dupfinder_agent import trash

    def denied(root):
        raise PermissionError(13, "Access is denied", root)

    monkeypatch.setattr(trash, "_trash_base", denied)


@pytest.fixture()
def fake_recycle_bin(monkeypatch, tmp_path):
    from dupfinder_agent import winapi

    bin_dir = tmp_path / "RecycleBin"
    bin_dir.mkdir()
    monkeypatch.setattr(winapi, "recycle_bin_available", lambda path: True)
    monkeypatch.setattr(winapi, "recycle", lambda path: shutil.move(path, bin_dir / os.path.basename(path)))
    return bin_dir


def test_recycle_bin_used_when_trash_folder_impossible(world, no_trash_folder, fake_recycle_bin):
    w = world
    mark(w, keep=w["usb_file"], delete=w["pc_file"])
    [outcome] = run_agent(w)
    assert outcome.status == "recycled"
    assert not (w["pc_dir"] / "Pictures" / "photo.jpg").exists()
    assert (fake_recycle_bin / "photo.jpg").read_bytes() == BIG
    assert (w["usb_dir"] / "DCIM" / "photo.jpg").exists()  # kept copy untouched
    assert w["client"].duplicates() == []
    page = w["ui"].get("/trash").text
    assert "Sent to the Windows Recycle Bin" in page and "photo.jpg" in page


def test_no_recycle_bin_means_nothing_is_deleted(world, no_trash_folder, monkeypatch):
    """USB sticks have no Recycle Bin: deleting would be permanent, so DupFinder refuses."""
    from dupfinder_agent import winapi

    monkeypatch.setattr(winapi, "recycle_bin_available", lambda path: False)
    called = []
    monkeypatch.setattr(winapi, "recycle", lambda path: called.append(path))
    mark(w := world, keep=w["pc_file"], delete=w["usb_file"])
    [outcome] = run_agent(w)
    assert outcome.status == "failed" and not called
    assert "no Windows Recycle Bin" in items(w)[0].message
    assert (w["usb_dir"] / "DCIM" / "photo.jpg").exists()


def test_recycle_interrupted_then_reconciled(world, no_trash_folder, fake_recycle_bin, monkeypatch):
    """Recycled, but the agent lost the connection before reporting it: fixed on the next run."""
    w = world
    mark(w, keep=w["usb_file"], delete=w["pc_file"])
    real = w["client"].update_item

    def flaky(item_id, status, **fields):
        if status == "recycled":
            raise ServerError("connection lost")
        return real(item_id, status, **fields)

    monkeypatch.setattr(w["client"], "update_item", flaky)
    assert run_agent(w)[0].status == "skipped"
    assert items(w)[0].status == "in_progress" and items(w)[0].trash_path == "recycle-bin:"
    monkeypatch.setattr(w["client"], "update_item", real)
    [outcome] = run_agent(w)
    assert outcome.status == "recycled"


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_real_windows_recycle_bin(tmp_path):
    from dupfinder_agent import winapi

    f = tmp_path / "dupfinder-recycle-test.txt"
    f.write_text("recycle me")
    if not winapi.recycle_bin_available(str(f)):
        pytest.skip("temp folder is not on a drive with a Recycle Bin")
    winapi.recycle(str(f))
    assert not f.exists()
