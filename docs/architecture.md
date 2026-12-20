# Architecture

## Components

| Component | Runs | Responsibility |
|---|---|---|
| `dupfinder-agent` | natively on Windows | detect drives, list folders, walk & hash files, move deleted copies to the trash |
| `server` | Docker | REST API, duplicate detection, web UI, work queue for the agent |
| `db` | Docker (PostgreSQL 16) | drives, chosen folders, files, scans, duplicate groups, requests, delete items |

The server never touches your files; it only records what the agent reports and queues
what the user asked for. All file access happens in the agent.

## Several PCs

One server, any number of agents (one per PC). Each agent reports the drives connected to its
own PC; `volumes.host` records which PC a drive was last seen on. Agents authenticate with
either the server PC's `AGENT_TOKEN` (.env) or a per-PC token from `agent_keys`, created when
the PC redeems a pairing code (`POST /api/pair`; 6 characters, 10 minutes, single use,
rate-limited). Tokens are stored as SHA-256 hashes and can be revoked on the PCs page.

An agent only reads drives connected to its own PC: a drive last seen on another PC may share
a letter with a local one (`C:\`). When a match needs a full hash of a file on another PC, the
server lists it in that PC's `hash_requests`. Its agent hashes the file and the group becomes confirmed.

A deletion where the kept copy is on another PC uses a two-step check: the server includes
the item in `verify_items` for the agent that has the kept copy's drive; that agent re-hashes
the kept copy and reports `POST /api/delete-items/{id}/keep-check`. The deleting agent proceeds
only if that confirmation is less than 10 minutes old. A failed check fails the item.

The web UI requires the admin password (`UI_PASSWORD_HASH`, PBKDF2-SHA256). A login sets a
signed HttpOnly cookie for 30 days. `/api/*` read endpoints accept either that cookie or an
agent token. Agent write endpoints accept only an agent token.

## Agent ↔ server

Every agent request carries the `X-Agent-Token` header (`AGENT_TOKEN` in `.env`).

The agent polls `GET /api/agent/work?host=…&uuids=<connected drives>` about once a second and
gets three kinds of work, all only for drives that are connected right now:

| Work | Created by | Handled |
|---|---|---|
| `browse_requests` | the folder tree in the web UI | immediately, on the main thread |
| `scan_requests` | "Scan this drive now" | on the single worker thread |
| `delete_items` | "Delete selected", Restore, Empty trash | on the same worker thread |

Because there is one worker thread and one agent per user (a lock file enforces it), and the
server refuses to start a second scan while one is running (`409`), two scans can never run
at once. The web UI polls `GET /api/status` and greys out action buttons while busy. A scan
that stops reporting for 10 minutes (crashed agent) is marked failed so the UI doesn't stay locked.

### Scan protocol

```
agent                                    server
  │ POST /api/volumes/register            │  upsert drive (server owns the friendly name)
  │ GET  /api/volumes/{uuid}/roots        │  folders chosen in the UI ("" = whole drive)
  │ POST /api/scans                       │  → scan_id (409 if another scan is running)
  │ POST /api/scans/{id}/files  (×N)      │  upsert {path,size,mtime}; unchanged files keep
  │      ◄── paths needing partial hash   │  their hashes (incremental re-scans)
  │ POST /api/scans/{id}/hashes           │  partial hashes (+ full hash for files ≤ 128 KB)
  │ POST /api/scans/{id}/candidates       │  files whose size+partial match another file
  │      ◄── paths needing full hash      │
  │ POST /api/scans/{id}/hashes           │  full hashes
  │ POST /api/scans/{id}/peer-candidates  │  matching files on OTHER drives with no full hash
  │ POST /api/volumes/{uuid}/hashes       │  agent hashes the ones it can reach (PC, other USB)
  │ POST /api/scans/{id}/finish           │  drop files no longer present, rebuild groups
  │ (POST /api/scans/{id}/abort on error) │  e.g. USB unplugged mid-scan: nothing is dropped
  │ GET  /api/scans/{id}/control (≤ 2 s)  │  "run" | "pause" | "stop" (Pause/Stop buttons);
  │                                       │  while paused the agent keeps polling, so the scan
  │                                       │  is never treated as abandoned
```

## Deletion

`delete_items` life cycle (the agent does the file work, the server records it):

```
pending ──► in_progress ──► trashed ──► restore_pending ──► restored
   │             │             └──────► purge_pending ───► purged
   │             ├──► recycled (no trash folder possible at the drive root: Windows Recycle Bin)
   │             ├──► failed   (the copy you keep / the copy to delete changed)
   │             ├──► missing  (already gone)
   │             └──► pending  (interrupted before the move; retried)
   └──► cancelled (user)
```

Before moving a file the agent:

1. checks the drive is the right one (USB: marker UUID in `.dupfinder\volume.json`);
2. checks the **kept** copy's drive is connected and the file still has the expected full hash;
3. re-hashes the copy to delete;
4. reports `in_progress` **with the planned trash path**. The server refuses if the item
   was cancelled, and then the file is not touched;
5. appends to `.dupfinder\trash\journal.jsonl` and renames the file to
   `.dupfinder\trash\<item id>\<file name>` at the root of the same drive;
6. reports `trashed`.

**Recycle Bin fallback:** if `X:\.dupfinder\trash` can't be created (e.g. `C:\` without
admin rights), step 4 records the trash path `recycle-bin:` and the file goes to the Windows
Recycle Bin (`SHFileOperationW` with `FOF_ALLOWUNDO`, no dialogs). The item ends as `recycled`.
On drives without a Recycle Bin (`DRIVE_REMOVABLE`: USB sticks, SD cards) Windows would
delete permanently, so the item fails instead and nothing is deleted. External USB hard
drives report as fixed disks and do have a Recycle Bin.

When an item is found `in_progress` (agent crashed, USB pulled out), the agent compares the
original location with the recorded trash path and finishes or retries (see the table in
the README).

## Duplicate rule

Two files are duplicates when they have the same size and the same BLAKE3 hash of the full
content. File names are ignored. Empty files are skipped.

Groups live in `duplicate_groups` / `duplicate_members` and are rebuilt after every scan,
deletion and restore (`first_seen_at` is kept). If a size + partial-hash match involves a
file that can't be fully hashed because its drive is offline, the bucket is stored as an
*unconfirmed* group and can't be deleted from.

## Tables

- `volumes`: uuid, name, kind (fixed/removable), serial, label, host, total_bytes, mount_point, last_seen_at, last_scan_at
- `scan_roots`: folders chosen per drive
- `files`: volume_id, path (relative to the drive root, `/`-separated), size, mtime, partial_hash, full_hash, last_scan_id
- `scans`: per-scan statistics, `last_activity_at`
- `duplicate_groups`, `duplicate_members`
- `scan_requests`, `browse_requests`: work queued by the web UI
- `delete_items`: see above
- `agents`: last poll time per PC (shows "Agent running" in the UI)
- `agent_keys`: per-PC agent tokens (hashed), `pairing_codes`: one-time codes

New columns are added automatically at start-up (`create_schema`), so upgrading keeps the data.

## Security

- The server port is bound to `127.0.0.1` unless `setup.cmd -AllowNetwork` is used (then the
  port is open to the local network, firewall rule for Private networks only). Postgres is never published.
- Traffic is plain HTTP; intended for home networks.
- Agent calls require the `X-Agent-Token` header. Web-UI posts reject cross-site origins,
  and the JSON endpoints used by the page need `Content-Type: application/json`.
- No file contents ever leave the PC; only metadata and hashes are stored.

## Known limitations

- Light-weight schema upgrades only (no Alembic yet).
- NTFS hard links show up as duplicates. Deleting one link removes only that name.
- A sector-by-sector clone of a USB stick carries the same marker UUID as the original.
- The web UI shows at most 500 groups per page (CSV export has no limit).
