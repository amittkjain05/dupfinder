# DupFinder: project context (handoff)

Summary of how DupFinder was designed and built, for continuing the work in a Claude Project
or by other contributors. Last updated: 15 Dec 2026.

## What it is
Open-source (Apache-2.0) tool that finds duplicate files on Windows PCs and USB drives, across
several PCs on the same Wi-Fi, and lets the user safely delete extra copies. GitHub account:
`amittkjain05`. Repo: `amittkjain05/dupfinder` (pushed 20 Dec 2026). Local copy:
`C:\Users\AmittkJain\Git_Project\dupfinder`.

## Architecture (hybrid)
- **Server (Docker):** FastAPI + server-rendered Jinja UI + PostgreSQL 16 (`docker-compose.yml`).
  Never touches files; stores metadata, computes duplicate groups, queues work for agents.
- **Agent (native Windows, Python 3.10+):** `agent/dupfinder_agent`. Detects drives (ctypes WinAPI),
  lists folders, walks and hashes files, moves deleted copies to the trash. Polls
  `GET /api/agent/work` about once a second. A single worker thread, and a lock file allows one agent per user.
- Why hybrid: Docker on Windows can't see USB plug-in events or volume serials, and is slow on C:\.

## Decisions made with the user (keep unless they say otherwise)
| Topic | Decision |
|---|---|
| License | Apache-2.0 (LICENSE + NOTICE "Copyright 2026 Amit and the DupFinder contributors") |
| Duplicate rule | Same content: size, then BLAKE3 partial (first + last 64 KB), then full BLAKE3. Names ignored |
| PC scan scope | Only folders the user picks (web UI folder browser, stored per drive on the server) |
| USB scope | Whole drive unless folders are picked |
| USB plug-in | Notify (winotify toast) and wait; nothing is scanned until the user clicks Scan |
| Drive identity | USB: `.dupfinder\volume.json` marker (UUID + name); read-only media: uuid5(serial+label+size). Fixed drives: registry in `%APPDATA%\DupFinder\fixed_volumes.json` |
| Delete | Pick the copy to keep per group, then move the others to `X:\.dupfinder\trash\<id>\` (same-drive rename). If the trash folder can't be created at the drive root, use the Windows Recycle Bin (SHFileOperationW). On drives without a Recycle Bin (USB sticks) refuse; never delete permanently silently |
| Delete safety | Re-hash both copies right before the move; record the planned trash path before moving; reconcile on reconnect; journal at `.dupfinder\trash\journal.jsonl`; restore and empty in UI |
| Concurrency | One scan or delete at a time, globally (all PCs). UI buttons disabled plus server 409. Folder selection locked during scans |
| Pause/Stop | Banner buttons; agent polls `/api/scans/{id}/control` every 2 s or less; pause can last indefinitely |
| Secret name | `AGENT_TOKEN` (renamed from API_KEY; old name auto-migrated) |
| Setup | `setup.cmd` / `setup.ps1` one-step installer (PowerShell 5.1 compatible, ASCII only, CRLF) |
| UI login | One admin password (PBKDF2 hash `UI_PASSWORD_HASH` in .env), 30-day signed cookie |
| Multi-PC | Option B: agent on each PC. `setup.cmd -AllowNetwork` on the server PC (binds 0.0.0.0, firewall rule for Private networks only). Other PCs: web UI PCs, then Add a PC (6-char pairing code, 10 min, single use), then `setup.cmd -Join http://IP:8080`. Per-PC tokens, revocable |
| Cross-PC rules | An agent only reads drives connected to its own PC. Other PCs' files are hashed via `hash_requests` by their own agent. Deleting a copy when the kept copy is on another PC needs that PC to confirm the kept copy (keep-check, valid 10 min) |

## Key files
- `server/app/`: `api.py` (agent JSON API), `web.py` (UI routes), `services.py` (business rules),
  `dedupe.py` (grouping; bulk rebuild, 20k groups in ~1.5 s), `auth.py`, `models.py`, `db.py`
  (create_all plus auto-add new nullable columns), `templates/`, `static/app.js` (busy state,
  pause/stop), `static/style.css`.
- `agent/dupfinder_agent/`: `cli.py`, `watcher.py`, `scanner.py`, `trash.py` (delete/restore/purge),
  `winapi.py` (drives, bus type, Recycle Bin), `volumes.py`, `client.py`, `config.py`, `fsutil.py`
  (junction/hidden detection), `singleton.py`, `hashing.py`, `notify.py`.
- `tests/`: 57 tests (`test_delete.py`, `test_multi_pc.py`, `test_end_to_end.py`, ...). Run `pytest`
  (SQLite) or with `DATABASE_URL=postgresql+psycopg://...`. Lint: `ruff check .` and `ruff format --check .`
  (line length 110).
- `.github/workflows/ci.yml`: lint, Linux+Postgres tests, Windows tests (incl. real Recycle Bin and
  drive listing), setup.ps1 parse check, docker compose smoke test.
- Docs: `README.md` (user guide incl. Agent token, Several PCs, Web UI password),
  `docs/architecture.md`, `CONTRIBUTING.md`.

## Conventions
- Every source file starts with `# SPDX-License-Identifier: Apache-2.0`.
- `setup.ps1` must stay ASCII-only with CRLF endings, and must avoid double quotes inside `-c`
  Python code (Windows PowerShell 5.1 strips them).
- Paths in the DB are relative to the drive root, `/`-separated; display uses the last mount point.
- The agent never follows symlinks or junctions; the folder browser hides hidden/system folders.
- No file contents leave a PC; only metadata and hashes.

## Status
- Feature-complete MVP; all tests pass on SQLite and PostgreSQL; live-tested in a Linux sandbox
  (incl. a simulated second PC).
- **Not yet verified on real Windows:** setup.ps1 end to end, USB detection and toasts, Recycle Bin,
  firewall rule and `-Join` between two real laptops. The first real Windows run is the user's
  `setup.cmd` and the GitHub Actions Windows job.
- Fixed after user reports: Python not found by setup (PS 5.1 quote stripping; Anaconda paths),
  "Access is denied" on junctions such as `C:\Documents and Settings`, agent timeouts on large scans.

## Security hardening (20 Dec 2026)
- See `docs/security.md`: containers non-root, `cap_drop: ALL`, read-only, no-new-privileges;
  server on `python:3.13-alpine`, db built from `db/Dockerfile` (gosu removed, runs as uid 70).
- Agent confines server-supplied paths (`trash.to_abs`, `trash.trash_abs`); server validates trash paths.
- CI runs pip-audit, bandit and Trivy. Kid-simple guide: `docs/DEPLOY-AND-OPERATE.md`.

## Remaining work / ideas
1. Check that the Actions run is green, especially the Windows job.
2. Real-Windows verification of setup, USB detection, Recycle Bin, multi-PC join; fix whatever shows up.
3. HTTPS between PCs (traffic is plain HTTP today; home-network only).
4. Proper DB migrations (Alembic) before schema changes pile up.
5. Single `.exe` installer for the agent (PyInstaller), tray icon, run as a service.
6. Ignore lists per drive; minimum file size in the UI; similar-image detection.
7. Optional: multiple user accounts (currently one admin password).
8. Before wide release: confirm the name "DupFinder" is free to use; add a full name to NOTICE if wanted.
