# SPDX-License-Identifier: Apache-2.0
<#
.SYNOPSIS
    One-step setup for DupFinder on Windows. Safe to run again (e.g. after `git pull`).

.DESCRIPTION
    1. Checks that Docker Desktop and Python 3.10+ are available.
    2. Creates .env with a random AGENT_TOKEN and database password (keeps existing values).
    3. Builds and starts the server + database in Docker.
    4. Installs/updates the Windows agent and links it to the server (dupfinder-agent init).
    5. Starts the agent now and at every Windows login (Startup folder shortcut).
    6. Opens the web UI.

.PARAMETER NoAutostart
    Don't start the agent at Windows login (start it yourself with `dupfinder-agent watch`).

.PARAMETER AllowNetwork
    Let other PCs on your (Private) Wi-Fi network connect to this server, so they can join with
    `setup.cmd -Join`. Adds a Windows Firewall rule (asks for administrator permission once).

.PARAMETER LocalOnly
    Undo -AllowNetwork: only this PC can reach the server again.

.PARAMETER ChangePassword
    Choose a new password for the web UI.

.PARAMETER Join
    Run on ANOTHER PC: install only the agent and connect it to the DupFinder server at this
    address (shown on the server's PCs page), using a pairing code from the web UI.
    Example: .\setup.cmd -Join http://192.168.1.20:8080

.PARAMETER Python
    Full path to the python.exe to use, if setup can't find Python by itself.
    Example: .\setup.cmd -Python "C:\Users\me\anaconda3\python.exe"

.PARAMETER Uninstall
    Stop the agent, remove it from Windows login and stop the Docker containers.
    Your database and any DupFinder trash folders are kept.

.EXAMPLE
    .\setup.cmd
    .\setup.cmd -AllowNetwork
    .\setup.cmd -Join http://192.168.1.20:8080
    .\setup.cmd -ChangePassword
    .\setup.cmd -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$NoAutostart,
    [switch]$Uninstall,
    [switch]$AllowNetwork,
    [switch]$LocalOnly,
    [switch]$ChangePassword,
    [string]$Join = '',
    [Alias('Python')][string]$PythonPath = ''
)

# Native commands (docker, python) report failures through $LASTEXITCODE, which we check.
$ErrorActionPreference = 'Continue'
$Repo = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Repo
$EnvFile = Join-Path $Repo '.env'
$ShortcutPath = Join-Path ([Environment]::GetFolderPath('Startup')) 'DupFinder Agent.lnk'
$FirewallRule = 'DupFinder server'
$Placeholders = @('', 'change-me', 'replace-with-a-long-random-string', 'replace-with-a-db-password', 'generated-by-setup')

function Step([string]$Message) { Write-Host ''; Write-Host "==> $Message" -ForegroundColor Cyan }
function Info([string]$Message) { Write-Host "    $Message" }
function Fail([string]$Message) {
    Write-Host ''
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

function New-Secret {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes)
    $rng.Dispose()
    return ([Convert]::ToBase64String($bytes)).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

function Read-EnvFile([string]$Path) {
    $values = @{}
    if (Test-Path $Path) {
        foreach ($line in Get-Content -Path $Path) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
                $values[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'")
            }
        }
    }
    return $values
}

function Set-EnvValue([string]$Path, [string]$Key, [string]$Value, [string]$RenameFrom = '') {
    $out = New-Object System.Collections.Generic.List[string]
    $done = $false
    if (Test-Path $Path) {
        foreach ($line in Get-Content -Path $Path) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=') {
                $name = $Matches[1]
                if ($name -eq $Key -or ($RenameFrom -and $name -eq $RenameFrom)) {
                    if (-not $done) { $out.Add("$Key=$Value"); $done = $true }
                    continue
                }
            }
            $out.Add($line)
        }
    }
    if (-not $done) { $out.Add("$Key=$Value") }
    # UTF-8 without BOM, which Docker Compose reads correctly.
    [System.IO.File]::WriteAllLines($Path, $out.ToArray())
}

# Python code passed with -c must not contain double quotes: Windows PowerShell 5.1 strips
# them from native-command arguments, which breaks the code.
$VersionCode = 'import sys; print(sys.version_info[0], sys.version_info[1], sys.executable)'

function Test-PythonCandidate($Exe, [string[]]$Pre) {
    $out = & $Exe @($Pre + @('-c', $VersionCode)) 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    $parts = "$out".Trim().Split(' ', 3)
    if ($parts.Count -lt 3) { return $null }
    $major = 0; $minor = 0
    if (-not ([int]::TryParse($parts[0], [ref]$major) -and [int]::TryParse($parts[1], [ref]$minor))) { return $null }
    $version = "$major.$minor"
    if ($major -ne 3 -or $minor -lt 10) {
        $script:PythonTried += "$Exe (Python $version is too old; 3.10+ is needed)"
        return $null
    }
    return [pscustomobject]@{ Exe = $Exe; Pre = $Pre; Version = $version; Path = $parts[2].Trim() }
}

function Find-Python {
    $script:PythonTried = @()
    # 1. An explicit -Python path wins.
    if ($PythonPath) {
        if (-not (Test-Path $PythonPath)) { Fail "-Python: $PythonPath does not exist." }
        $found = Test-PythonCandidate $PythonPath @()
        if ($found) { return $found }
        Fail "-Python: $PythonPath did not run as Python 3.10 or newer."
    }
    # 2. Commands on PATH: the py launcher, then python.exe.
    foreach ($c in @(@('py', '-3'), @('python'))) {
        $exe = $c[0]
        $pre = @($c | Select-Object -Skip 1)
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { $script:PythonTried += "$exe (not on PATH)"; continue }
        $found = Test-PythonCandidate $exe $pre
        if ($found) { return $found }
        $script:PythonTried += "$exe (on PATH but did not run; may be the Microsoft Store placeholder)"
    }
    # 3. Usual install folders, incl. Anaconda/Miniconda, which are often not on PATH
    #    outside the Anaconda Prompt.
    $dirs = @()
    if ($env:CONDA_PREFIX) { $dirs += $env:CONDA_PREFIX }
    foreach ($base in @($env:USERPROFILE, $env:LOCALAPPDATA, $env:ProgramData, $env:ProgramFiles)) {
        if (-not $base) { continue }
        foreach ($name in @('anaconda3', 'miniconda3', 'Anaconda3', 'Miniconda3')) { $dirs += (Join-Path $base $name) }
    }
    foreach ($root in @((Join-Path $env:LOCALAPPDATA 'Programs\Python'), $env:ProgramFiles)) {
        if ($root -and (Test-Path $root)) {
            $dirs += @(Get-ChildItem -Path $root -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending | ForEach-Object { $_.FullName })
        }
    }
    foreach ($dir in $dirs) {
        $exe = Join-Path $dir 'python.exe'
        if (-not (Test-Path $exe)) { continue }
        $found = Test-PythonCandidate $exe @()
        if ($found) { return $found }
        $script:PythonTried += "$exe (did not run)"
    }
    return $null
}

function Use-CondaPaths($Python) {
    # Anaconda's Python needs its DLL folders on PATH (normally done by "conda activate"),
    # otherwise pip can't use SSL to download packages.
    $dir = Split-Path -Parent $Python.Path
    if (Test-Path (Join-Path $dir 'conda-meta')) {
        $extra = @($dir, "$dir\Library\mingw-w64\bin", "$dir\Library\usr\bin", "$dir\Library\bin", "$dir\Scripts")
        $env:PATH = ($extra -join ';') + ';' + $env:PATH
        Info 'Anaconda/Miniconda Python detected: using its folders for this setup'
    }
}

function Invoke-Python($Python, [string[]]$Arguments) {
    # Out-Host shows the output without making it part of the function's return value.
    & $Python.Exe @($Python.Pre + $Arguments) | Out-Host
    return $LASTEXITCODE
}

function Stop-Agent {
    $procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe' OR Name='dupfinder-agent.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'dupfinder[_-]agent' -and $_.CommandLine -match 'watch' }
    foreach ($p in $procs) {
        Invoke-CimMethod -InputObject $p -MethodName Terminate | Out-Null
        Info "Stopped the running agent (process $($p.ProcessId))"
    }
}

function Find-PythonOrFail {
    $py = Find-Python
    if (-not $py) {
        Write-Host '    Tried:'
        foreach ($t in $PythonTried) { Write-Host "      - $t" }
        Fail ('Python 3.10 or newer was not found. If it is installed, run setup with its full path, e.g.' +
              [Environment]::NewLine + '       .\setup.cmd -Python "C:\Users\you\anaconda3\python.exe"' +
              [Environment]::NewLine + '       (find it with:  where.exe python   or   py -0p). Otherwise install it from ' +
              'https://www.python.org/downloads/windows/ and tick "Add python.exe to PATH".')
    }
    Info "Python $($py.Version) found: $($py.Path)"
    Use-CondaPaths $py
    return $py
}

function Install-Agent($Python) {
    Step 'Installing the DupFinder agent'
    Stop-Agent
    $agentDir = Join-Path $Repo 'agent'
    $code = Invoke-Python $Python @('-m', 'pip', 'install', '--upgrade', '--quiet', '--disable-pip-version-check', $agentDir)
    if ($code -ne 0) {
        Info 'Retrying as a per-user install...'
        $code = Invoke-Python $Python @('-m', 'pip', 'install', '--user', '--upgrade', '--quiet', '--disable-pip-version-check', $agentDir)
        if ($code -ne 0) { Fail 'Installing the agent failed. See the messages above.' }
    }
}

function Start-AgentEverywhere($Python) {
    $pythonw = Join-Path (Split-Path -Parent $Python.Path) 'pythonw.exe'
    if (-not (Test-Path $pythonw)) { Fail "pythonw.exe not found next to Python ($pythonw)." }
    if ($NoAutostart) {
        if (Test-Path $ShortcutPath) { Remove-Item $ShortcutPath }
        Step 'Not adding the agent to Windows login (-NoAutostart)'
        Info 'Start it when you need it with:  dupfinder-agent watch'
    } else {
        Step 'Starting the agent at every Windows login'
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($ShortcutPath)
        $link.TargetPath = $pythonw
        $link.Arguments = '-m dupfinder_agent watch'
        $link.WorkingDirectory = $Repo
        $link.Description = 'DupFinder agent: finds duplicate files on your PC and USB drives'
        $link.Save()
        Info 'Added a shortcut to your Startup folder'
    }
    Step 'Starting the agent now'
    Start-Process -FilePath $pythonw -ArgumentList @('-m', 'dupfinder_agent', 'watch') -WorkingDirectory $Repo -WindowStyle Hidden
    Start-Sleep -Seconds 3
    Info "Agent log: $env:APPDATA\DupFinder\agent.log"
}

function Read-NewPassword {
    while ($true) {
        $p1 = Read-Host -AsSecureString '    Choose a password for the DupFinder web UI (8+ characters)'
        $p2 = Read-Host -AsSecureString '    Repeat it'
        $b1 = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($p1)
        $b2 = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($p2)
        try {
            $plain1 = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b1)
            $plain2 = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b2)
        } finally {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b1)
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b2)
        }
        if ($plain1 -ne $plain2) { Write-Host '    The passwords do not match. Try again.' -ForegroundColor Yellow; continue }
        if ($plain1.Length -lt 8) { Write-Host '    Please use at least 8 characters.' -ForegroundColor Yellow; continue }
        return $plain1
    }
}

function Get-LanAddress {
    # The address other PCs on the Wi-Fi use to reach this one.
    try {
        $ip = (Find-NetRoute -RemoteIPAddress '1.1.1.1' -ErrorAction Stop | Where-Object { $_.IPAddress } | Select-Object -First 1).IPAddress
        if ($ip) { return $ip }
    } catch { }
    $cand = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.InterfaceAlias -notmatch 'vEthernet|WSL|Docker|Loopback' } |
        Select-Object -First 1
    if ($cand) { return $cand.IPAddress }
    return $null
}

function Invoke-Elevated([string]$Command) {
    # Runs one PowerShell command as administrator (Windows asks for permission).
    try {
        $p = Start-Process powershell.exe -Verb RunAs -Wait -PassThru -WindowStyle Hidden `
            -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $Command)
        return ($p.ExitCode -eq 0)
    } catch {
        return $false
    }
}

# --------------------------------------------------------------------------- uninstall
if ($Uninstall) {
    Step 'Removing the DupFinder agent from this PC'
    Stop-Agent
    if (Test-Path $ShortcutPath) { Remove-Item $ShortcutPath; Info 'Removed it from Windows login' }
    if (Get-NetFirewallRule -DisplayName $FirewallRule -ErrorAction SilentlyContinue) {
        if (Invoke-Elevated "Remove-NetFirewallRule -DisplayName '$FirewallRule'") { Info 'Removed the firewall rule' }
    }
    if ((Test-Path (Join-Path $Repo 'docker-compose.yml')) -and (Test-Path $EnvFile) -and (Get-Command docker -ErrorAction SilentlyContinue)) {
        Step 'Stopping the Docker containers (your data is kept)'
        docker compose down
    }
    Write-Host ''
    Write-Host 'Done. To also delete the database:   docker compose down -v'
    Write-Host 'To remove the agent package:         py -m pip uninstall dupfinder-agent'
    exit 0
}

# --------------------------------------------------------------------------- join another server
if ($Join) {
    Step "Joining this PC to the DupFinder server at $Join"
    $Python = Find-PythonOrFail
    Install-Agent $Python
    Write-Host ''
    Write-Host '    On the server, open the web UI -> PCs -> "Add a PC" to get a pairing code.'
    $code = Read-Host '    Pairing code'
    $rc = Invoke-Python $Python @('-m', 'dupfinder_agent', 'join', $Join, '--code', $code.Trim())
    if ($rc -ne 0) { Fail 'Joining failed. See the message above, create a new code and run setup again.' }
    Start-AgentEverywhere $Python
    Write-Host ''
    Write-Host 'This PC has joined DupFinder.' -ForegroundColor Green
    Write-Host "  Web UI:   $Join   (log in with the admin password)"
    Write-Host '  Its drives appear on the Drives page within a few seconds.'
    Start-Process $Join
    exit 0
}

# --------------------------------------------------------------------------- 1. prerequisites
Step 'Checking prerequisites'
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Fail ('Docker Desktop is not installed. Install it from https://www.docker.com/products/docker-desktop/ and run setup again.' +
          [Environment]::NewLine + '       (Joining another PC that runs the server? Use:  .\setup.cmd -Join http://<server-address>:8080)')
}
docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Fail "Docker Desktop is not running. Start it, wait until it shows 'Engine running', then run setup again."
}
Info 'Docker Desktop is running'
$Python = Find-PythonOrFail

# --------------------------------------------------------------------------- 2. .env
Step 'Preparing settings (.env)'
if (-not (Test-Path $EnvFile)) {
    Copy-Item (Join-Path $Repo '.env.example') $EnvFile
    Info 'Created .env from .env.example'
}
$envValues = Read-EnvFile $EnvFile

if ($Placeholders -contains "$($envValues['AGENT_TOKEN'])") {
    if ($envValues.ContainsKey('API_KEY') -and -not ($Placeholders -contains "$($envValues['API_KEY'])")) {
        Set-EnvValue $EnvFile 'AGENT_TOKEN' $envValues['API_KEY'] 'API_KEY'
        Info 'Renamed API_KEY to AGENT_TOKEN (same value)'
    } else {
        Set-EnvValue $EnvFile 'AGENT_TOKEN' (New-Secret) 'API_KEY'
        Info 'Generated a new random AGENT_TOKEN'
    }
} else {
    Info 'Keeping the existing AGENT_TOKEN'
}
if ($Placeholders -contains "$($envValues['SESSION_SECRET'])") {
    Set-EnvValue $EnvFile 'SESSION_SECRET' (New-Secret)
}
if ($Placeholders -contains "$($envValues['POSTGRES_PASSWORD'])") {
    docker volume inspect dupfinder_pgdata *> $null
    if ($LASTEXITCODE -eq 0) {
        # The database was already created with this password; changing it would lock us out.
        Info 'Database already exists: keeping its current password'
    } else {
        Set-EnvValue $EnvFile 'POSTGRES_PASSWORD' (New-Secret)
        Info 'Generated a database password'
    }
}

# --------------------------------------------------------------------------- 3. agent + password
Install-Agent $Python

$envValues = Read-EnvFile $EnvFile
if ($ChangePassword -or -not $envValues['UI_PASSWORD_HASH']) {
    Step 'Web UI password'
    Info 'The web UI asks for this password (it is stored only as a salted hash in .env).'
    $plain = Read-NewPassword
    # Send it as UTF-8 so passwords with accents etc. hash the same way the browser sends them.
    $OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $env:PYTHONIOENCODING = 'utf-8'
    $plain | & $Python.Exe @($Python.Pre + @('-m', 'dupfinder_agent', 'set-password', '--env', $EnvFile, '--stdin')) | Out-Host
    $rc = $LASTEXITCODE
    $plain = $null
    if ($rc -ne 0) { Fail 'Saving the password failed. See the message above.' }
}

# --------------------------------------------------------------------------- 4. network access
$envValues = Read-EnvFile $EnvFile
$Port = if ($envValues['DUPFINDER_PORT']) { $envValues['DUPFINDER_PORT'] } else { '8080' }
if ($AllowNetwork) {
    Step 'Allowing other PCs on your network to connect'
    $ip = Get-LanAddress
    if (-not $ip) { Fail 'Could not find this PC''s network address. Is it connected to Wi-Fi?' }
    Set-EnvValue $EnvFile 'DUPFINDER_BIND' '0.0.0.0'
    Set-EnvValue $EnvFile 'DUPFINDER_LAN_URL' "http://$($ip):$Port"
    Info "Other PCs will use:  http://$($ip):$Port"
    $public = Get-NetConnectionProfile -ErrorAction SilentlyContinue | Where-Object { $_.NetworkCategory -eq 'Public' }
    if ($public) {
        Write-Host ("    Note: your network '" + ($public[0].Name) + "' is set to Public. Other PCs can only connect on a " +
                    'Private network (Settings -> Network & internet -> Wi-Fi -> your network -> Private).') -ForegroundColor Yellow
    }
    if (-not (Get-NetFirewallRule -DisplayName $FirewallRule -ErrorAction SilentlyContinue)) {
        Info 'Adding a Windows Firewall rule (Windows will ask for administrator permission)...'
        $cmd = "New-NetFirewallRule -DisplayName '$FirewallRule' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Private | Out-Null"
        if (Invoke-Elevated $cmd) { Info 'Firewall rule added (Private networks only)' }
        else { Write-Host '    Could not add the firewall rule. Other PCs may not be able to connect.' -ForegroundColor Yellow }
    } else {
        Info 'Firewall rule already present'
    }
} elseif ($LocalOnly) {
    Step 'Only this PC may connect again'
    Set-EnvValue $EnvFile 'DUPFINDER_BIND' '127.0.0.1'
    Set-EnvValue $EnvFile 'DUPFINDER_LAN_URL' ''
    if (Get-NetFirewallRule -DisplayName $FirewallRule -ErrorAction SilentlyContinue) {
        if (Invoke-Elevated "Remove-NetFirewallRule -DisplayName '$FirewallRule'") { Info 'Removed the firewall rule' }
    }
}
$envValues = Read-EnvFile $EnvFile
$Url = "http://localhost:$Port"

# --------------------------------------------------------------------------- 5. server
Step 'Starting the server and database in Docker (the first run takes a few minutes)'
docker compose up -d --build
if ($LASTEXITCODE -ne 0) { Fail 'docker compose failed. See the messages above.' }

Info "Waiting for $Url ..."
$ready = $false
for ($i = 0; $i -lt 60; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri "$Url/healthz" -UseBasicParsing -TimeoutSec 3
        if ($resp.StatusCode -eq 200) { $ready = $true; break }
    } catch { }
    Start-Sleep -Seconds 2
}
if (-not $ready) { Fail "The server did not start. Check the logs with:  docker compose logs server" }
Info 'Server is up'

Step 'Linking the agent to the server'
$code = Invoke-Python $Python @('-m', 'dupfinder_agent', 'init', '--env', $EnvFile)
if ($code -ne 0) { Fail 'dupfinder-agent init failed. See the messages above.' }

# --------------------------------------------------------------------------- 6. background agent
Start-AgentEverywhere $Python

# --------------------------------------------------------------------------- 7. done
Write-Host ''
Write-Host 'DupFinder is ready.' -ForegroundColor Green
Write-Host "  Web UI:   $Url   (log in with the password you chose)"
if ($envValues['DUPFINDER_LAN_URL']) {
    Write-Host "  Other PCs on your Wi-Fi: $($envValues['DUPFINDER_LAN_URL'])  -> web UI -> PCs -> Add a PC"
} else {
    Write-Host '  To add another PC later:  .\setup.cmd -AllowNetwork  (then PCs -> Add a PC in the web UI)'
}
Write-Host '  Next:     open Drives -> your PC drive -> tick the folders to scan -> Save -> Scan'
Start-Process $Url
exit 0
