# DupFinder: install and use it, step by step

This guide is written so that anyone can follow it, even if you have never used a terminal.
Do the steps **in order**. Every grey box is a command: copy it, paste it into the window,
and press **Enter**.

> **Important: use at your own risk.** DupFinder moves and deletes files. It comes with no
> warranty, and its authors are not responsible for any lost files or other problems.
> **Make a backup of your important files first.** Read the full
> [Disclaimer](../README.md#disclaimer) before you start.

> **How to paste in PowerShell:** right-click inside the window (or press `Ctrl` + `V`).

---

## Part A: Install (once, about 20 minutes)

### What you need

- A Windows 10 or Windows 11 PC
- An internet connection
- About 3 GB of free disk space (most of it is for Docker)

### Step 1: Open PowerShell

1. Press the **Windows key** on your keyboard.
2. Type `powershell`.
3. Click **Windows PowerShell**. A blue or black window opens. This is where you paste the commands.

### Step 2: Install the three programs DupFinder needs

Paste these three commands one at a time. Each one downloads and installs a program.
Click **Yes** if Windows asks for permission.

```powershell
winget install --id Docker.DockerDesktop -e
```

```powershell
winget install --id Python.Python.3.12 -e
```

```powershell
winget install --id Git.Git -e
```

When all three are done, **restart your PC**. (Docker needs a restart.)

### Step 3: Start Docker Desktop

1. Press the **Windows key**, type `docker`, and click **Docker Desktop**.
2. Accept the terms if it asks. You don't need to sign in: you can click **Skip**.
3. Wait until the bottom-left corner of Docker Desktop says **Engine running** (a green bar).

Leave Docker Desktop running. It also starts by itself when you log in to Windows.

### Step 4: Download DupFinder

Open PowerShell again (Step 1) and paste:

```powershell
cd $HOME
git clone https://github.com/amittkjain05/dupfinder.git
cd dupfinder
```

You now have a folder called `dupfinder` in your user folder (for example `C:\Users\You\dupfinder`).

### Step 5: Run the installer

In the same PowerShell window, paste:

```powershell
.\setup.cmd
```

The installer prints what it's doing. When it asks:

- **"Choose a password for the web UI"**: type a password you will remember, press Enter,
  then type it again. (Nothing appears on screen while you type. That's normal.)

At the end your web browser opens DupFinder at **http://localhost:8080**.
The first start takes a few minutes because Docker downloads and builds everything.

### Step 6: Log in

Type the password from Step 5 and click **Log in**.

![Login page](images/login.png)

**Done!** DupFinder is installed. It starts by itself every time you turn on your PC.

---

## Part B: Use it

### Find duplicates on your PC

1. Click **Drives** at the top, then click your PC drive, for example **Local Disk (C:)**.
2. Under **Folders to scan**, click the small arrows ▸ to open folders, and tick the folders
   you want to check (for example `Users\You\Pictures`).
3. Click **Save folders**.
4. Click **Scan this drive now**. A blue bar at the top shows the progress.

![Choosing folders to scan](images/drive-folders.png)

### Find duplicates on a USB stick

1. Plug in the USB stick. A small Windows notification appears.
2. Open DupFinder (**http://localhost:8080**), click **Drives**, then the USB stick.
3. Click **Scan this drive now**. If you don't tick any folders, the whole stick is scanned.

![Drives page](images/drives.png)

### Delete the extra copies

1. Click **Duplicates** at the top. Each box is a group of files with exactly the same content.
2. In each box, click **Keep** next to the copy you want to keep. The other copies get ticked
   for deletion. (Or click **Keep PC copy in every group** to do it for every box at once.)
3. Click the red **Delete selected** button.

![Choosing which copies to keep](images/duplicates.png)

Nothing is lost straight away: the copies are moved into a hidden trash folder on the same drive.

### Get a file back (or empty the trash)

1. Click **Trash** at the top.
2. Tick the file and click **Restore selected** to put it back where it was.
3. To free the space for good, click **Empty trash on this drive**. (This can't be undone.)

![Trash page](images/trash.png)

### See the big picture

The **Dashboard** shows how much space the extra copies use, which drives are known, and the
biggest duplicates.

![Dashboard](images/dashboard.png)

---

## Part C: Look after it (commands for grown-ups and curious kids)

Always open PowerShell and go to the DupFinder folder first:

```powershell
cd $HOME\dupfinder
```

### Is everything running?

```powershell
docker compose ps
```

You should see two lines, `db` and `server`, both saying **Up** and **(healthy)**.
In the web page, the top-right corner says **Agent running** in green.

### Stop DupFinder

```powershell
docker compose stop
```

### Start DupFinder again

```powershell
docker compose start
```

### Restart DupFinder (fixes most small problems)

```powershell
docker compose restart
```

### Start the agent (if the page says "Agent not running")

```powershell
Start-Process "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\DupFinder Agent.lnk"
```

### Stop the agent

```powershell
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object CommandLine -match 'dupfinder_agent' | Invoke-CimMethod -MethodName Terminate
```

### Look at the logs (to see what went wrong)

```powershell
docker compose logs --tail 50 server
```

```powershell
Get-Content "$env:APPDATA\DupFinder\agent.log" -Tail 50
```

### Update to the newest version

```powershell
git pull
.\setup.cmd
```

Your password, settings, scan results and trash are kept.

### Change the web password

```powershell
.\setup.cmd -ChangePassword
```

### Make a backup of the database

```powershell
cmd /c "docker compose exec -T db pg_dump -U dupfinder dupfinder > dupfinder-backup.sql"
```

This creates the file `dupfinder-backup.sql` in the DupFinder folder. Keep it somewhere safe.

### Restore that backup

```powershell
docker compose stop server
docker compose exec -T db psql -U dupfinder -d dupfinder -c "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
cmd /c "docker compose exec -T db psql -U dupfinder -d dupfinder < dupfinder-backup.sql"
docker compose start server
```

(If you changed `POSTGRES_USER` or `POSTGRES_DB` in `.env`, use those names instead of `dupfinder`.)

### Use DupFinder from several PCs at home

See [Several PCs](../README.md#several-pcs) in the README. In short:

```powershell
.\setup.cmd -AllowNetwork                         # on the PC that runs DupFinder
.\setup.cmd -Join http://192.168.1.20:8080        # on each other PC (use the address it printed)
```

### Uninstall

```powershell
.\setup.cmd -Uninstall
```

This stops everything and removes the agent from Windows startup. Your data is kept.
To also delete all scan results and the database:

```powershell
docker compose down -v
```

Then you can delete the `dupfinder` folder.

---

## Part D: Something's wrong?

| What you see | What to do |
|---|---|
| `winget` is not recognized | Update **App Installer** from the Microsoft Store, then try again. |
| "Docker Desktop is not installed" or "Docker is not running" | Start Docker Desktop (Step 3) and wait for **Engine running**. Then run `.\setup.cmd` again. |
| "Python was not found" | Close PowerShell, open it again, and run `.\setup.cmd`. Still failing? Run `where.exe python` and then `.\setup.cmd -Python "C:\the\path\it\showed\python.exe"`. |
| "running scripts is disabled on this system" | Use `.\setup.cmd` (not `setup.ps1`). It's allowed to run. |
| The page http://localhost:8080 doesn't open | Run `docker compose ps`. If the server isn't **Up**, run `docker compose up -d` and wait one minute. |
| Top right says **Agent not running** | Run the "Start the agent" command in Part C. |
| "The server rejected the agent token" | Run `docker compose up -d` and then `dupfinder-agent init`. |
| I forgot my password | Run `.\setup.cmd -ChangePassword`. |
| "Too many wrong passwords" | Wait 5 minutes and try again. |
| A deletion says "Waiting for..." | Plug in the drive it names, and keep the agent running. |
| Anything else | Run `.\setup.cmd` again. It repairs most problems and never deletes your data. |

Still stuck? Open an issue at <https://github.com/amittkjain05/dupfinder/issues> and paste
the output of `docker compose logs --tail 50 server` (it contains no passwords).
