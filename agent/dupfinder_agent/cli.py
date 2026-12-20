# SPDX-License-Identifier: Apache-2.0
"""Command-line interface: `dupfinder-agent <command>`."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from . import __version__, winapi
from .client import Conflict, ServerClient, ServerError, pair
from .config import (
    TOKEN_PLACEHOLDERS,
    config_dir,
    config_path,
    find_env_file,
    hash_password,
    load_config,
    new_token,
    read_env,
    save_config,
    set_env_value,
    token_from_env,
)
from .scanner import ScanResult, ScanStopped, scan_volume
from .singleton import AlreadyRunning, single_instance
from .volumes import fixed_volume_for_path, identify_drive, identify_marked
from .watcher import Watcher

SCOPES = ["all", "pc_usb", "usb_usb", "cross", "within"]
log = logging.getLogger("dupfinder")


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def print_result(r: ScanResult) -> None:
    print(
        f"  {r.volume.name}: {r.files_seen} files in {r.seconds:.1f}s, "
        f"{r.groups_on_volume} duplicate groups on this drive "
        f"({r.new_groups} new overall), {r.files_removed} removed since last scan"
        + (f", {r.errors} unreadable" if r.errors else "")
    )


def migrate_legacy_folders(cfg, client: ServerClient) -> None:
    """v0.1 kept PC folders in config.toml; they now live on the server, per drive."""
    if not cfg.folders:
        return
    for folder in cfg.folders:
        try:
            volume, rel = fixed_volume_for_path(folder)
            client.register(volume.payload())
            current = client.roots(volume.uuid)["roots"]
            client.set_roots(volume.uuid, current + [rel])
            print(f"Moved folder setting to the server: {folder}")
        except (OSError, ValueError, ServerError) as exc:
            print(f"Could not migrate folder {folder}: {exc}", file=sys.stderr)
            return
    cfg.folders = []
    save_config(cfg)


# ------------------------------------------------------------------ commands
def cmd_init(args, cfg) -> int:
    """Connect the agent to the server, taking AGENT_TOKEN (and the port) from the repo's .env."""
    env_path = Path(args.env) if args.env else find_env_file()
    token = args.token
    if env_path is not None:
        values = read_env(env_path)
        port = values.get("DUPFINDER_PORT", "8080") or "8080"
        cfg.server_url = f"http://localhost:{port}"
        if not token:
            token, changed = token_from_env(env_path)
            if changed:
                print(f"Wrote a new AGENT_TOKEN to {env_path}.")
                print("Restart the server so it uses it:  docker compose up -d")
        print(f"Using AGENT_TOKEN from {env_path}")
    elif not token:
        print(
            "Couldn't find the DupFinder .env file. Run this command inside the dupfinder folder, "
            "or pass --env PATH or --token TOKEN.",
            file=sys.stderr,
        )
        return 1
    if args.server:
        cfg.server_url = args.server.rstrip("/")
    cfg.agent_token = token
    print(f"Wrote {save_config(cfg)}  (server {cfg.server_url})")
    try:
        ServerClient(cfg).status()
        print("Connected to the server: the agent token is accepted.")
    except ServerError as exc:
        print(f"Saved, but couldn't verify with the server yet: {exc}")
    return 0


def cmd_join(args, cfg) -> int:
    """Connect THIS PC's agent to a DupFinder server on another PC, using a pairing code."""
    import socket

    url = args.server.rstrip("/")
    if "://" not in url:
        url = "http://" + url
    if url.count(":") == 1:  # no port given
        url += ":8080"
    code = args.code or input("Pairing code from the web UI (Add a PC): ").strip()
    token = pair(url, code, socket.gethostname())
    cfg.server_url, cfg.agent_token = url, token
    print(f"Joined {url}. Saved {save_config(cfg)}")
    ServerClient(cfg).status()
    print(
        "Connected: this PC's drives will appear in the web UI once the agent runs (dupfinder-agent watch)."
    )
    return 0


def cmd_set_password(args, cfg) -> int:
    """Store the web UI admin password (as a salted hash) in the server's .env."""
    import getpass

    env_path = Path(args.env) if args.env else find_env_file()
    if env_path is None:
        print("Couldn't find the DupFinder .env file. Run this inside the dupfinder folder.", file=sys.stderr)
        return 1
    if args.stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("New web UI password: ")
        if password != getpass.getpass("Repeat it: "):
            print("The passwords don't match.", file=sys.stderr)
            return 1
    if len(password) < 8:
        print("Please use at least 8 characters.", file=sys.stderr)
        return 1
    set_env_value(env_path, "UI_PASSWORD_HASH", hash_password(password))
    if read_env(env_path).get("SESSION_SECRET", "") in TOKEN_PLACEHOLDERS:
        set_env_value(env_path, "SESSION_SECRET", new_token())
    print(f"Password saved (hashed) in {env_path}. Apply it with:  docker compose up -d")
    return 0


def cmd_show_config(args, cfg) -> int:
    print(f"Config file: {config_path()}")
    print(f"Server:      {cfg.server_url}")
    print(f"Token:       {'set' if cfg.agent_token else 'NOT SET - run dupfinder-agent init'}")
    print(f"Excluded:    {', '.join(cfg.exclude_dirs)}")
    print("Folders to scan are chosen per drive in the web UI (Drives page).")
    return 0


def _volume_for_folder(folder: str):
    full = os.path.abspath(folder)
    if not os.path.isdir(full):
        raise ValueError(f"Not a folder: {full}")
    return (*fixed_volume_for_path(full), full)


def cmd_add_folder(args, cfg) -> int:
    client = ServerClient(cfg)
    for folder in args.folders:
        volume, rel, full = _volume_for_folder(folder)
        client.register(volume.payload())
        roots = client.roots(volume.uuid)["roots"]
        result = client.set_roots(volume.uuid, roots + [rel])
        print(f"Added {full}  ({volume.name} now has {len(result['roots'])} folder(s) to scan)")
    return 0


def cmd_remove_folder(args, cfg) -> int:
    client = ServerClient(cfg)
    for folder in args.folders:
        volume, rel, full = _volume_for_folder(folder)
        roots = client.roots(volume.uuid)["roots"]
        if rel not in roots:
            print(f"Not selected: {full}")
            continue
        client.set_roots(volume.uuid, [r for r in roots if r != rel])
        print(f"Removed {full}")
    return 0


def cmd_drives(args, cfg) -> int:
    drives = winapi.list_drives()
    if drives:
        print("Drives attached to this PC:")
        for d in drives:
            kind = "USB/portable" if d.is_portable else "fixed"
            print(
                f"  {d.letter}  {kind:12} {d.label or '(no label)':20} serial {d.serial}  "
                f"{human(d.total_bytes or 0)}"
            )
    client = ServerClient(cfg)
    print("\nDrives known to the server:")
    for v in client.volumes():
        status = f"connected {v['mount_point']}" if v["online"] else "offline"
        kind = "USB" if v["kind"] == "removable" else "PC"
        roots = client.roots(v["uuid"])["effective"]
        what = "whole drive" if roots == [""] else f"{len(roots)} folder(s)"
        print(f"  {v['name']:28} {kind:4} {status:22} {what:14} last scan {v['last_scan_at'] or 'never'}")
    return 0


def cmd_scan(args, cfg) -> int:
    client = ServerClient(cfg)
    migrate_legacy_folders(cfg, client)
    progress = (lambda msg: print("  " + msg)) if not args.quiet else (lambda msg: None)
    jobs = []  # (volume, roots)

    if args.path:
        # Treat any folder as a drive (handy for testing, network shares, or Linux).
        root = os.path.abspath(args.path)
        vol = identify_marked(root, kind=args.kind, name=args.name or Path(root).name)
        client.register(vol.payload())
        jobs.append((vol, client.roots(vol.uuid)["effective"] or [""]))
    for letter in args.drive or []:
        info = winapi.drive_for_letter(letter)
        if info is None:
            print(f"Drive {letter} not found", file=sys.stderr)
            return 1
        vol = identify_drive(info)
        client.register(vol.payload())
        jobs.append((vol, client.roots(vol.uuid)["effective"]))
    if not (args.path or args.drive):
        # Default: every PC drive that has folders chosen in the web UI.
        for info in winapi.list_drives():
            if info.is_portable:
                continue
            vol = identify_drive(info)
            client.register(vol.payload())
            roots = client.roots(vol.uuid)["effective"]
            if roots:
                jobs.append((vol, roots))
        if not jobs:
            print(
                "No folders chosen yet. Open the web UI → Drives → your PC drive and tick folders, "
                'or run: dupfinder-agent add-folder "C:\\Users\\you\\Pictures"'
            )
            return 1

    for vol, roots in jobs:
        if not roots:
            print(f"Skipping {vol.name}: no folders chosen for it")
            continue
        where = ", ".join(r or "(whole drive)" for r in roots)
        print(f"Scanning {vol.name} [{vol.root}] {where}")
        try:
            print_result(scan_volume(client, vol, roots, cfg, progress))
        except Conflict as exc:
            print(f"Not started: {exc}", file=sys.stderr)
            return 3
        except ScanStopped:
            print(f"  {vol.name}: stopped from the web UI. Nothing was saved for this scan.")
            return 4

    stats = client.stats()
    print(
        f"\nTotal: {stats['groups']} duplicate groups, {human(stats['wasted_bytes'])} in extra copies, "
        f"{stats['pc_usb_groups']} on both PC and USB.  Details: {cfg.server_url}/duplicates"
    )
    return 0


def cmd_report(args, cfg) -> int:
    client = ServerClient(cfg)
    if args.csv:
        Path(args.csv).write_bytes(client.duplicates_csv(args.scope, args.volume))
        print(f"Wrote {args.csv}")
        return 0
    groups = client.duplicates(args.scope, args.volume, args.limit)
    if not groups:
        print("No duplicates found.")
        return 0
    for g in groups:
        print(f"\n{human(g['size'])} x {g['file_count']} copies (wastes {human(g['wasted_bytes'])})")
        for m in g["members"]:
            tag = "USB" if m["volume_kind"] == "removable" else "PC "
            mark = "  [marked for deletion]" if m.get("marked") else ""
            print(f"   [{tag}] {m['volume_name']}: {m['display_path']}{mark}")
    return 0


def cmd_watch(args, cfg) -> int:
    try:
        lock = single_instance(config_dir() / "agent.lock")
    except AlreadyRunning:
        print("The DupFinder agent is already running on this PC.")
        return 0
    with lock:
        if not winapi.IS_WINDOWS:
            print("Note: drive detection only works on Windows.")
        client = ServerClient(cfg)
        try:
            migrate_legacy_folders(cfg, client)
        except ServerError as exc:
            log.warning("%s", exc)
        watcher = Watcher(cfg, client)
        for folder in args.path or []:
            # Development aid: treat a folder as a plugged-in USB drive.
            vol = identify_marked(os.path.abspath(folder), kind="removable", name=Path(folder).name)
            vol.name = client.register(vol.payload())["name"]
            watcher.mounted[vol.uuid] = vol
        try:
            watcher.run()
        except KeyboardInterrupt:
            print("Stopped.")
    return 0


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dupfinder-agent", description="Find duplicate files on your PC and USB drives."
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    p.add_argument("--log-file", help="also write the log to this file")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="connect the agent to the server (reads AGENT_TOKEN from .env)")
    s.add_argument("--env", help="path to the dupfinder .env file (default: found automatically)")
    s.add_argument("--token", help="agent token, if you don't want to read it from .env")
    s.add_argument("--api-key", dest="token", help=argparse.SUPPRESS)  # pre-0.2 name
    s.add_argument("--server", help="server URL (default http://localhost:<DUPFINDER_PORT>)")
    s.add_argument("--force", action="store_true", help=argparse.SUPPRESS)  # kept for old docs
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("join", help="connect this PC to a DupFinder server on another PC (pairing code)")
    s.add_argument("server", help="server address shown in the web UI, e.g. http://192.168.1.20:8080")
    s.add_argument("--code", help="pairing code from the web UI (asked if omitted)")
    s.set_defaults(func=cmd_join)

    s = sub.add_parser("set-password", help="set the web UI admin password (stored hashed in .env)")
    s.add_argument("--env", help="path to the dupfinder .env file (default: found automatically)")
    s.add_argument("--stdin", action="store_true", help="read the password from standard input")
    s.set_defaults(func=cmd_set_password)

    s = sub.add_parser("config", help="show the current configuration")
    s.set_defaults(func=cmd_show_config)

    s = sub.add_parser("add-folder", help="add PC folder(s) to scan (same as ticking them in the web UI)")
    s.add_argument("folders", nargs="+")
    s.set_defaults(func=cmd_add_folder)

    s = sub.add_parser("remove-folder", help="stop scanning PC folder(s)")
    s.add_argument("folders", nargs="+")
    s.set_defaults(func=cmd_remove_folder)

    s = sub.add_parser("drives", help="list attached drives and drives known to the server")
    s.set_defaults(func=cmd_drives)

    s = sub.add_parser("scan", help="scan now (default: PC drives with folders chosen)")
    s.add_argument("--drive", nargs="+", metavar="E:", help="scan these drive(s) (their chosen folders)")
    s.add_argument("--path", help="scan any folder as if it were a drive")
    s.add_argument("--name", help="friendly name when registering --path for the first time")
    s.add_argument(
        "--kind",
        choices=["removable", "fixed"],
        default="removable",
        help="how to treat --path (default removable)",
    )
    s.add_argument("--pc", action="store_true", help=argparse.SUPPRESS)  # default behaviour now
    s.add_argument("-q", "--quiet", action="store_true")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("report", help="print duplicates or export them as CSV")
    s.add_argument("--scope", choices=SCOPES, default="all")
    s.add_argument("--volume", help="only groups involving this drive UUID")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--csv", metavar="FILE", help="write a CSV file instead of printing")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("watch", help="run in the background: detect drives, do work requested in the web UI")
    s.add_argument("--path", action="append", help="(testing) treat this folder as a connected USB drive")
    s.set_defaults(func=cmd_watch)
    return p


def setup_logging(args) -> None:
    handlers: list[logging.Handler] = []
    log_file = args.log_file
    if log_file is None and sys.stderr is None:
        # Started with pythonw.exe (no console), e.g. at Windows login: log to a file.
        log_file = str(config_dir() / "agent.log")
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
        )
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers or [logging.NullHandler()],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args)
    try:
        return args.func(args, load_config())
    except ServerError as exc:
        log.error("%s", exc)
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
