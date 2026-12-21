# DupFinder

[![CI](https://github.com/amittkjain05/dupfinder/actions/workflows/ci.yml/badge.svg)](https://github.com/amittkjain05/dupfinder/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Find duplicate files on your Windows PC **and** your USB drives (copies on both the PC and a
USB stick, or on two different sticks), choose which copy to keep, and clean up the rest
safely.

- **Pick exactly what to scan.** Browse each drive's folders in the web UI and tick the ones you want.
- **Recognises each USB drive**, even when Windows gives it a different drive letter.
- **Remembers what it has scanned.** A USB drive you plug in today is compared with your PC
  and with every drive scanned before, even ones that are no longer plugged in.
- **Safe deletion.** You choose the copy to keep. The other copies are *moved* to a DupFinder
  trash folder on the same drive, and you can restore them or empty the trash later.
- **Fast.** Files are compared by size first, then by a fingerprint of the first and last
  64 KB. Only files that still match are fully hashed (BLAKE3).
- **Web dashboard and command line**, with CSV export.

License: [Apache-2.0](LICENSE). Free for anyone to use.

> [!WARNING]
> **Use at your own risk.** DupFinder moves and deletes files. It is provided "as is", without
> warranty of any kind, and the authors and contributors are **not liable** for any data loss,
> damage or other consequence of using it. **Back up your important files before deleting
> anything.** See the full [Disclaimer](#disclaimer).

> **New to all this?** Follow the **[step-by-step install and usage guide](docs/DEPLOY-AND-OPERATE.md)**.
> Every step is a command you copy and paste.

![Dashboard](docs/images/dashboard.png)

---

## Screenshots

| | |
|---|---|
| **1. Log in** with the password you chose during setup. ![Login](docs/images/login.png) | **2. Drives**: your PC drives and every USB stick DupFinder has seen. ![Drives](docs/images/drives.png) |
| **3. Pick folders** to scan by ticking them in the folder tree. ![Folders](docs/images/drive-folders.png) | **4. Duplicates**: click *Keep* on the copy you want; the others are ticked for deletion. ![Duplicates](docs/images/duplicates.png) |
| **5. Trash**: deleted copies can be restored until you empty the trash. ![Trash](docs/images/trash.png) | **6. PCs**: add other PCs on your Wi-Fi with a one-time pairing code. ![PCs](docs/images/pcs.png) |

---

## Quick start (Windows)

You need:
- [Docker Desktop](https://www.docker.com/products/docker-desktop/), installed and running
- [Python 3.10 or newer](https://www.python.org/downloads/windows/); during install, tick **"Add python.exe to PATH"**

Then, in the `dupfinder` folder, **double-click `setup.cmd`**, or run it from a terminal:

```powershell
cd C:\path\to\dupfinder
.\setup.cmd
```

That's all. The script:

1. checks that Docker and Python are available;
2. creates `.env` with a random **agent token** and database password (see below);
3. installs the Windows agent;
4. asks you to choose a **web UI password** (first run only);
5. builds and starts the server and database in Docker, and links the agent to it;
6. starts the agent now and at every Windows login;
7. opens <http://localhost:8080>, where you log in with that password.

You can run `setup.cmd` again at any time (for example after `git pull`). It keeps your
token, password, database and settings.

| Option | What it does |
|---|---|
| `.\setup.cmd -AllowNetwork` | Let other PCs on your Wi-Fi join (see [Several PCs](#several-pcs)) |
| `.\setup.cmd -LocalOnly` | Undo `-AllowNetwork`: only this PC can reach the server |
| `.\setup.cmd -Join http://192.168.1.20:8080` | On **another** PC: install only the agent and join that server |
| `.\setup.cmd -ChangePassword` | Choose a new web UI password |
| `.\setup.cmd -NoAutostart` | Don't start the agent at Windows login. Run `dupfinder-agent watch` yourself. |
| `.\setup.cmd -Uninstall` | Stop the agent, remove it from login, stop the containers (data is kept) |
| `.\setup.cmd -Python "C:\path\to\python.exe"` | Use this Python, if setup can't find yours |

**Setup says Python was not found?** It looks for the `py` launcher, `python` on PATH, and the
usual install folders, including Anaconda/Miniconda (which often isn't on PATH outside the
Anaconda Prompt). If it still can't find it, get the path with `where.exe python` (or, in
the Anaconda Prompt, `where python`) and pass it with `-Python` as shown above.

---

## Several PCs

You can find duplicates across several Windows PCs on the same Wi-Fi, for example your
desktop and a laptop. One PC runs the server (Docker); every other PC only runs the agent,
which scans its own drives (and USB drives plugged into it) and reports to the server. All
drives appear in one web UI, and **On two or more PCs** shows copies spread across machines.

**On the PC that runs the server** (once):

```powershell
.\setup.cmd -AllowNetwork
```

This opens the server to your local network: it binds the port to your network address and
adds a Windows Firewall rule for **Private** networks only (Windows asks for administrator
permission once). It also prints the address the other PCs use, e.g. `http://192.168.1.20:8080`.
Your Wi-Fi must be set to *Private* in Windows settings.

**For each additional PC:**

1. In the web UI open **PCs → Add a PC**. You get a 6-character **pairing code** that's valid
   for 10 minutes and works once.
2. Copy the `dupfinder` folder to the other PC (`git clone`, or copy it). That PC needs Python
   but **no Docker**.
3. On that PC run, with the address from above:
   ```powershell
   .\setup.cmd -Join http://192.168.1.20:8080
   ```
   and type the pairing code when asked.

The PC gets its **own** agent token. Its drives appear on the **Drives** page within a few
seconds, and you choose folders and scan them from the web UI like your own drives.
**PCs → Revoke** cuts off a PC at any time.

How it behaves with several PCs:
- **Scans** run on the PC that owns the drive, at local disk speed. Only file names, sizes and
  fingerprints travel over the Wi-Fi.
- **One scan at a time.** While any PC is scanning or deleting, action buttons stay locked on all PCs.
- **Deleting a copy when the copy you keep is on another PC:** that PC's agent must first
  confirm the kept copy is still intact (it re-hashes it). Only then is the other copy moved
  to the trash. If that PC is off, the deletion waits.

**Security on a home network:** the web UI always needs the admin password, and every agent
needs a valid token. Traffic between PCs is plain HTTP (not encrypted), which is fine on your
own home Wi-Fi but don't use `-AllowNetwork` on public or shared networks.

---

## Web UI password

`setup.cmd` asks for it on the first run and stores only a salted hash (PBKDF2-SHA256) in
`.env` as `UI_PASSWORD_HASH`. You stay logged in for 30 days per browser.

- **Change it:** `.\setup.cmd -ChangePassword`, or `dupfinder-agent set-password` followed by `docker compose up -d`.
- **Forgot it:** same as changing it, on the PC that runs the server.
- After 10 wrong attempts within 5 minutes, logins are paused for a few minutes.

---

## Agent token

DupFinder has two parts: a **server** (web UI and database, in Docker) and a small
**agent** that runs on Windows, reads your drives and moves files to the trash. The
**agent token** is a shared secret between the two, like a password the agent shows the server.

- The server only accepts scan results, deletion reports and other changes from a program
  that sends the right token. Other programs on your PC can't insert fake results or tamper
  with deletions.
- It lives in two places that must match:
  - the server reads it from `AGENT_TOKEN=` in the `.env` file in the dupfinder folder;
  - the agent keeps a copy in `%APPDATA%\DupFinder\config.toml` (`agent_token = "..."`).
- It does **not** protect the web page. The web UI is only reachable from your own PC
  (port bound to `127.0.0.1`).
- Never commit `.env` to Git. It's already in `.gitignore`.

### How the token is generated

**Automatically (recommended):** `setup.cmd` creates a random 256-bit token the first time it
runs and writes it to `.env` as `AGENT_TOKEN=...`. It then runs `dupfinder-agent init`, which
copies the token into the agent's config. You never need to see or type it.

**Manually**, if you don't use `setup.cmd`:

1. Generate a random token with either command:
   ```powershell
   # PowerShell
   $b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
   [Convert]::ToBase64String($b).TrimEnd('=').Replace('+','-').Replace('/','_')

   # or Python
   py -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
2. Put it in `.env` (copy `.env.example` to `.env` first if needed):
   ```
   AGENT_TOKEN=paste-the-token-here
   ```
3. Restart the server so it reads the new value: `docker compose up -d`
4. Give it to the agent. Run this inside the dupfinder folder; it reads `AGENT_TOKEN` from `.env`:
   ```powershell
   dupfinder-agent init
   ```
   If `.env` has no token yet, `dupfinder-agent init` generates one and writes it to `.env`.
   Then restart the server as in step 3.

### Changing (rotating) the token

Delete the `AGENT_TOKEN=` line from `.env` and run `setup.cmd` again. Or generate a new one
as above, then run `docker compose up -d` and `dupfinder-agent init`.

### "The server rejected the agent token"

The two copies don't match. In the dupfinder folder run:
```powershell
docker compose up -d      # server re-reads .env
dupfinder-agent init      # agent re-reads .env
```

> Upgrading from v0.1: the old name `API_KEY` is renamed to `AGENT_TOKEN` automatically by
> `setup.cmd` and `dupfinder-agent init`.

---

## Using DupFinder

### 1. Choose folders to scan

Open **Drives** and click a drive. Under **Folders to scan**, expand the folder tree, tick
folders and press **Save folders**.

- **PC drives:** only the folders you tick are scanned.
- **USB drives:** if you tick nothing, the whole drive is scanned.

Choices are stored per drive, so they still apply when a USB stick comes back on another letter.

### 2. Scan

Press **Scan this drive now** on the drive's page. Only one scan or delete runs at a time.

While a scan runs, the banner at the top has **Pause** and **Stop**:
- **Pause** holds the scan where it is until you press **Resume**, even for hours (for
  example while you need the PC's full speed). Other actions stay locked while it's paused.
- **Stop** ends the scan. Nothing from the unfinished scan changes your results, and files
  it already looked at are recognised quickly next time.

While one is running, a banner shows its progress and the other action buttons are greyed
out. The server also refuses a second scan, so a double click can't start two.

When you plug in a USB drive, a Windows notification appears. Click it to name the drive,
choose folders and scan.

### 3. Review and delete duplicates

Open **Duplicates** and filter by *On the PC and a USB drive*, *On two or more USB drives* and
so on. In each group:

1. click **Keep** next to the copy you want to keep. The other copies are ticked for deletion,
   and you can untick any you also want to keep;
2. or use the shortcuts **Keep PC copy in every group** / **Keep oldest copy**;
3. press **Delete selected**.

The agent then handles each marked copy as follows:

- **Waits for drives.** The drive with the copy must be connected, and so must the drive with
  the copy you keep. USB drives are identified by their DupFinder ID, not just by drive letter.
- **Checks both files again.** The copy you keep must still exist with the same content (full
  hash). The copy to delete must also be unchanged since the scan. If either changed, nothing
  is deleted.
- **Moves the file.** The copy goes to `.dupfinder\trash\<id>\` at the root of the **same
  drive**. This is a rename, so no data is copied.
- **Falls back to the Recycle Bin.** If that trash folder can't be created at the drive root
  (for example `C:\` without administrator rights), the copy goes to the **Windows Recycle
  Bin** instead, on PC and USB drives alike. Restore such files from the Recycle Bin on your
  desktop; the Trash page lists them separately.
  - USB sticks and SD cards have no Recycle Bin: Windows would delete permanently. In that
    case DupFinder deletes nothing and shows why. (In practice this only happens when the
    stick is write-protected.)

**If a USB drive is unplugged in the middle**, the deletion is marked *in progress* and its
trash location is saved first. When the drive comes back, the agent checks where the file is:

| Original file | Trash copy | What happens |
|---|---|---|
| gone | present | the move had finished, so it's recorded as done |
| present | missing | the move never happened, so it's tried again (with all checks) |
| present | present | tried again into a new trash folder; the earlier trash copy is left alone |
| gone | missing | recorded as *missing* (removed outside DupFinder) |

For a copy that was being sent to the Recycle Bin, a missing original is recorded as
*recycled*, and a present one is tried again.

Each drive also keeps a log of every move in `.dupfinder\trash\journal.jsonl`.

### 4. Trash

The **Trash** page lists files waiting to be deleted (you can cancel them), files in each
drive's trash (**Restore selected**, **Empty trash on this drive**), files that went to the
Windows Recycle Bin, and a history.
Emptying the trash deletes those files permanently.

### "Unconfirmed" duplicates

If a match involves a USB drive that isn't plugged in and its file wasn't fully hashed yet,
the group is shown as *unconfirmed* and can't be deleted from. Plug the drive in and scan it.

---

## Command line

The agent also works from a terminal (`py -m dupfinder_agent ...` works too):

| Command | What it does |
|---|---|
| `dupfinder-agent init` | Link the agent to the server (reads `AGENT_TOKEN` from `.env`) |
| `dupfinder-agent join http://192.168.1.20:8080` | Link this PC's agent to a server on another PC (asks for a pairing code) |
| `dupfinder-agent set-password` | Set the web UI password (hash written to `.env`) |
| `dupfinder-agent scan` | Scan the chosen folders on all PC drives |
| `dupfinder-agent scan --drive E:` | Scan a USB drive (its chosen folders, or the whole drive) |
| `dupfinder-agent add-folder "C:\Users\me\Pictures"` | Same as ticking a folder in the web UI |
| `dupfinder-agent drives` | Drives attached now, and drives known to the server |
| `dupfinder-agent report --scope pc_usb` | Print duplicates |
| `dupfinder-agent report --csv dupes.csv` | Export to CSV |
| `dupfinder-agent watch` | Run the background agent in this terminal |

The agent's log (when started by `setup.cmd`) is `%APPDATA%\DupFinder\agent.log`.

---

## How it works

```
 Windows PC                                         Docker Desktop
┌──────────────────────────────┐   HTTP + agent     ┌───────────────────────────────┐
│ dupfinder-agent (Python)     │   token            │ server (FastAPI + web UI)     │
│ • detects PC and USB drives  │ ─────────────────► │   http://localhost:8080       │
│ • lists folders for the UI   │                    │ • stores files & hashes       │
│ • hashes files locally       │ ◄───────────────── │ • finds duplicate groups      │
│ • moves deleted copies to    │  scan / browse /   │ • queues work from the UI     │
│   the drive's trash          │  delete requests   │ db (PostgreSQL 16)            │
└──────────────────────────────┘                    └───────────────────────────────┘
```

Docker containers on Windows can't detect USB drives being plugged in and can only read
Windows files slowly. So a small Python **agent** runs directly on Windows and does all file
access, while the **server, web UI and database run in Docker**. The agent sends only file
paths, sizes, dates and fingerprints, never file contents. More detail:
[docs/architecture.md](docs/architecture.md).

---

## Security

- The web UI needs a password; agents need a secret token. Nothing is reachable from other
  PCs unless you run `setup.cmd -AllowNetwork`.
- Both containers run as **non-root users with every Linux capability dropped**, a
  **read-only filesystem** and `no-new-privileges`. The database has no published port and
  sits on an internal Docker network without internet access.
- Every push is checked by `pip-audit`, `bandit` and a Trivy image scan.

Details, and how to report a vulnerability: [docs/security.md](docs/security.md) and
[SECURITY.md](SECURITY.md).

---

## Manual setup (without setup.cmd)

```powershell
Copy-Item .env.example .env          # then set AGENT_TOKEN (see "Agent token")
docker compose up -d --build
py -m pip install .\agent
dupfinder-agent init
dupfinder-agent watch
```

---

## Development

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r server\requirements.txt -e .\agent pytest httpx ruff
pytest                 # uses in-memory SQLite; set DATABASE_URL to test against Postgres
ruff check . ; ruff format --check .
```

Run the server without Docker (for UI work):
```powershell
$env:DATABASE_URL = "sqlite:///./dev.db"; $env:AGENT_TOKEN = "dev"
cd server; uvicorn app.main:app --reload --port 8080
```

`dupfinder-agent scan --path <folder> --name "Test stick"` treats any folder as a USB drive,
which is handy for testing without a real stick. `dupfinder-agent watch --path <folder>` does
the same for the background agent, so the folder browser, scans and deletions can be tried
on any OS.

### Repository layout

```
agent/           Windows agent + CLI (installable Python package)
server/          FastAPI server, web UI templates, Dockerfile
db/              hardened PostgreSQL image (Dockerfile)
tests/           pytest suite (server, agent, deletion safety, security, end-to-end)
docs/            step-by-step guide, architecture and security notes, screenshots
setup.cmd/.ps1   one-step Windows installer
docker-compose.yml
```

## Roadmap

- HTTPS between PCs
- Database migrations (Alembic)
- Single `.exe` installer for the agent, and a tray icon
- Ignore lists per drive, and similar-image detection

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

---

## Disclaimer

DupFinder is free, open-source software provided **"AS IS", WITHOUT WARRANTIES OR CONDITIONS
OF ANY KIND**, express or implied, as stated in the [Apache License 2.0](LICENSE) (sections 7
and 8).

By installing or using DupFinder you agree that:

- **You use it entirely at your own risk.** You alone are responsible for choosing which files
  to keep and which to delete, and for checking the results before you delete or empty the trash.
- **The author(s) and contributors are not liable** for any direct, indirect, incidental or
  consequential damage, including but not limited to **lost or corrupted files**, data loss,
  system problems, downtime or any other harm, arising from the use of or inability to use
  this software, even if advised of the possibility of such damage.
- **Keep backups.** Always have a separate, up-to-date backup of important data before running
  scans or deletions. Emptying the DupFinder trash deletes files permanently.
- No guarantee is given that duplicates are detected correctly or completely, that the software
  is free of bugs or security issues, or that it is fit for any particular purpose.

If you do not agree with these terms, do not install or use DupFinder.

