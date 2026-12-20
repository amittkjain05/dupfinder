# SPDX-License-Identifier: Apache-2.0
import os

import pytest

from dupfinder_agent import hashing
from dupfinder_agent.config import Config, load_config, save_config
from dupfinder_agent.scanner import walk


def test_small_file_partial_is_full(tmp_path):
    p = tmp_path / "s.txt"
    p.write_bytes(b"abc")
    partial, full = hashing.partial_hash(str(p), 3)
    assert partial == full == hashing.full_hash(str(p))


def test_large_file_partial_differs_from_full(tmp_path):
    p = tmp_path / "b.bin"
    p.write_bytes(b"x" * 500_000)
    partial, full = hashing.partial_hash(str(p), 500_000)
    assert full is None and partial != hashing.full_hash(str(p))


def test_walk_skips_excluded_and_empty(tmp_path):
    (tmp_path / "keep").mkdir()
    (tmp_path / "keep" / "a.txt").write_text("a")
    (tmp_path / "keep" / "empty").write_text("")
    (tmp_path / "$RECYCLE.BIN").mkdir()
    (tmp_path / "$RECYCLE.BIN" / "b.txt").write_text("b")
    (tmp_path / "Node_Modules").mkdir()  # case-insensitive match
    (tmp_path / "Node_Modules" / "c.txt").write_text("c")
    files = list(walk(str(tmp_path), [""], Config(), lambda: None))
    assert [f["path"] for f in files] == ["keep/a.txt"]


def test_walk_only_selected_roots(tmp_path):
    for d in ("Pictures", "Other"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "x.txt").write_text(d)
    files = list(walk(str(tmp_path), ["Pictures"], Config(), lambda: None))
    assert [f["path"] for f in files] == ["Pictures/x.txt"]


def test_config_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("DUPFINDER_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("DUPFINDER_SERVER", raising=False)
    monkeypatch.delenv("DUPFINDER_AGENT_TOKEN", raising=False)
    cfg = Config(agent_token="k", exclude_dirs=["C:\\Temp", "node_modules"])
    save_config(cfg)
    loaded = load_config()
    assert loaded.exclude_dirs == cfg.exclude_dirs and loaded.agent_token == "k"


def test_old_config_api_key_is_read_as_agent_token(tmp_path, monkeypatch):
    monkeypatch.setenv("DUPFINDER_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("DUPFINDER_AGENT_TOKEN", raising=False)
    (tmp_path / "config.toml").write_text('api_key = "old"\nfolders = ["C:\\\\x"]\n')
    cfg = load_config()
    assert cfg.agent_token == "old" and cfg.folders == ["C:\\x"]


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_windows_drive_listing():
    from dupfinder_agent import winapi

    drives = winapi.list_drives()
    system = next(d for d in drives if d.letter == os.environ.get("SystemDrive", "C:"))
    assert system.serial and system.filesystem
    assert not system.is_portable


# ---------------------------------------------------------------- init / .env
def test_init_reads_token_and_port_from_env(tmp_path, monkeypatch):
    from dupfinder_agent.cli import main

    repo = tmp_path / "dupfinder"
    repo.mkdir()
    (repo / ".env").write_text("# comment\nAGENT_TOKEN=abc123\nDUPFINDER_PORT=9090\n")
    monkeypatch.chdir(repo / ".")
    monkeypatch.setenv("DUPFINDER_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("DUPFINDER_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("DUPFINDER_SERVER", raising=False)
    assert main(["init"]) == 0
    cfg = load_config()
    assert cfg.agent_token == "abc123" and cfg.server_url == "http://localhost:9090"


def test_init_generates_token_when_missing(tmp_path, monkeypatch):
    from dupfinder_agent.cli import main
    from dupfinder_agent.config import read_env

    repo = tmp_path / "dupfinder"
    repo.mkdir()
    (repo / "docker-compose.yml").write_text("services: {}\n")
    (repo / ".env.example").write_text("AGENT_TOKEN=replace-with-a-long-random-string\nPOSTGRES_DB=x\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("DUPFINDER_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("DUPFINDER_AGENT_TOKEN", raising=False)
    assert main(["init"]) == 0
    env = read_env(repo / ".env")
    assert len(env["AGENT_TOKEN"]) >= 40 and env["POSTGRES_DB"] == "x"
    assert load_config().agent_token == env["AGENT_TOKEN"]


def test_init_migrates_old_api_key(tmp_path, monkeypatch):
    from dupfinder_agent.cli import main
    from dupfinder_agent.config import read_env

    (tmp_path / ".env").write_text("API_KEY=my-old-secret\nPOSTGRES_DB=x\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DUPFINDER_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("DUPFINDER_AGENT_TOKEN", raising=False)
    assert main(["init"]) == 0
    env = read_env(tmp_path / ".env")
    assert env["AGENT_TOKEN"] == "my-old-secret" and "API_KEY" not in env
    assert load_config().agent_token == "my-old-secret"


# ---------------------------------------------------------------- watcher helpers
def test_list_subfolders_hides_system_and_trash(tmp_path):
    from dupfinder_agent.watcher import list_subfolders

    for d in ["Photos", "Photos/2024", "$RECYCLE.BIN", ".dupfinder", "node_modules", "Docs"]:
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "file.txt").write_text("x")
    assert sorted(list_subfolders(str(tmp_path), "", Config())) == ["Docs", "Photos"]
    assert list_subfolders(str(tmp_path), "Photos", Config()) == ["2024"]


def test_only_one_watcher(tmp_path):
    from dupfinder_agent.singleton import AlreadyRunning, single_instance

    with single_instance(tmp_path / "agent.lock"):
        with pytest.raises(AlreadyRunning):
            single_instance(tmp_path / "agent.lock")
    with single_instance(tmp_path / "agent.lock"):  # released after the first one exits
        pass


def test_browse_errors_are_friendly(agent, app_client, tmp_path, monkeypatch):
    """'[WinError 5] Access is denied' becomes a short message the UI can show."""
    from dupfinder_agent import watcher as watcher_mod
    from dupfinder_agent.volumes import identify_marked

    cfg, client = agent
    vol = identify_marked(str(tmp_path), kind="removable", name="Stick")
    client.register(vol.payload())
    w = watcher_mod.Watcher(cfg, client)
    w.mounted[vol.uuid] = vol

    def denied(path, cfg_):
        raise PermissionError(13, "Access is denied", "C:\\Documents and Settings")

    monkeypatch.setattr(watcher_mod, "list_subfolders", lambda root, rel, c: denied(rel, c))
    rid = app_client.post(f"/ui/volumes/{vol.uuid}/browse", json={"path": "Documents and Settings"}).json()[
        "id"
    ]
    w.poll_work()
    r = app_client.get(f"/ui/browse/{rid}").json()
    assert r["status"] == "failed"
    assert r["message"].startswith("No access") and "WinError" not in r["message"]


def test_links_are_not_followed(tmp_path):
    """Symlinks (and, on Windows, junctions like 'Documents and Settings') are skipped."""
    from dupfinder_agent.watcher import list_subfolders

    (tmp_path / "Users" / "me").mkdir(parents=True)
    (tmp_path / "Users" / "me" / "a.txt").write_text("a")
    try:
        os.symlink(tmp_path / "Users", tmp_path / "Documents and Settings", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("can't create symlinks here")
    assert list_subfolders(str(tmp_path), "", Config()) == ["Users"]
    files = [f["path"] for f in walk(str(tmp_path), [""], Config(), lambda: None)]
    assert files == ["Users/me/a.txt"]  # not counted twice through the link
