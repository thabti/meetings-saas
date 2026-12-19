# Meetings installer for Windows (PowerShell 5.1 or newer). Re-running it upgrades. It never deletes anything.
#
#   irm https://raw.githubusercontent.com/thabti/meetings/main/install.ps1 | iex
#   powershell -ExecutionPolicy Bypass -File .\install.ps1          (from a checkout; set MEETINGS_FROM_HERE=1)
#
# Settings come from environment variables (`irm | iex` cannot take parameters):
#   MEETINGS_REPO       GitHub "owner/name" to download from        (default thabti/meetings)
#   MEETINGS_REF        branch or tag                               (default main)
#   MEETINGS_PORT       dashboard port                              (default 8765, or the one chosen before)
#   MEETINGS_DRY_RUN=1  print every action, change nothing
#   MEETINGS_FROM_HERE=1  install from the folder this script is in instead of downloading
#   MEETINGS_NO_OPEN=1  do not open the browser at the end
#   MEETINGS_NO_GWSCLI=1  do not install Google's Workspace CLI (gwscli)
#   MEETINGS_HOME, MEETING_NOTES_DIR   app folder (default %LOCALAPPDATA%\Meetings) and notes folder
#
# What it does: gets uv and a private Python 3.12 through it, and Google's Workspace CLI (gwscli, from dl.google.com)
# when it is missing; puts the app into <app folder>\versions\<ref>-<time>
# and points <app folder>\app at it (a junction; older versions stay); creates the notes folders; registers the
# background jobs for your user in Task Scheduler (src/meetings/system/service.py, no admin rights); adds the `meetings` command
# (<app folder>\bin\meetings.cmd, put on your user PATH); waits for the dashboard and opens its setup page.

# the package folder inside an app folder: src\meetings (1.1.1+), meetings (1.1.0), $null for older versions
function Get-MeetingsPkg($Dir) {
    foreach ($p in @('src\meetings', 'meetings')) { $d = Join-Path $Dir $p; if (Test-Path (Join-Path $d '__main__.py')) { return $d } }
    return $null
}

function Install-Meetings {
    $ErrorActionPreference = 'Stop'
    $Repo = if ($env:MEETINGS_REPO) { $env:MEETINGS_REPO } else { 'thabti/meetings' }
    $Ref = if ($env:MEETINGS_REF) { $env:MEETINGS_REF } else { 'main' }
    $PortSet = [bool]$env:MEETINGS_PORT
    $Port = if ($env:MEETINGS_PORT) { [int]$env:MEETINGS_PORT } else { 8765 }
    # Native tools (uv, python, robocopy) report progress on stderr; their exit codes are checked instead
    $Dry = ($env:MEETINGS_DRY_RUN -eq '1' -or $env:MEETINGS_DRY_RUN -eq 'true')
    $FromHere = ($env:MEETINGS_FROM_HERE -eq '1' -or $env:MEETINGS_FROM_HERE -eq 'true')
    $NoOpen = ($env:MEETINGS_NO_OPEN -eq '1' -or $env:MEETINGS_NO_OPEN -eq 'true')

    function Step($t) { Write-Host ''; Write-Host $t -ForegroundColor Cyan }
    function Info($t) { Write-Host "  $t" }
    function DryNote($t) { Write-Host "  [dry-run] $t" -ForegroundColor Yellow }

    # ---- 1. system and folders (must match paths.py) ----
    Step '1/8 System'
    $AppHome = if ($env:MEETINGS_HOME) { $env:MEETINGS_HOME } else { Join-Path $env:LOCALAPPDATA 'Meetings' }
    Info "Windows $([Environment]::OSVersion.Version) $env:PROCESSOR_ARCHITECTURE; app folder: $AppHome"
    if ($Dry) { Info 'dry run: nothing is changed' }
    $OldApp = Join-Path $AppHome 'app'
    $OldVer = $null
    if ((Get-MeetingsPkg $OldApp) -or (Test-Path (Join-Path $OldApp 'server.py'))) {
        $OldVerFile = @(((Get-MeetingsPkg $OldApp) | ForEach-Object { Join-Path $_ 'VERSION' }), (Join-Path $OldApp 'VERSION')) | Where-Object { Test-Path $_ } | Select-Object -First 1
        $OldVer = if ($OldVerFile) { (Get-Content $OldVerFile -TotalCount 1).Trim() } else { 'an earlier version' }
        Write-Host "  Meetings $OldVer is installed here: this run upgrades it." -ForegroundColor Cyan
        Info "Your notes, settings and backups are kept; the current version stays in $AppHome\versions."
    } elseif (Test-Path (Join-Path $AppHome 'config.json')) {
        Info "Found settings from an earlier install ($AppHome\config.json): they are kept and used again."
    }
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    # ---- 2. uv ----
    Step '2/8 Tools (uv, Google Workspace CLI)'
    $Uv = $null
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { $Uv = $cmd.Source }
    elseif (Test-Path (Join-Path $env:USERPROFILE '.local\bin\uv.exe')) { $Uv = Join-Path $env:USERPROFILE '.local\bin\uv.exe' }
    if ($Uv) {
        Info "using $Uv ($(& $Uv --version))"
    } else {
        $Uv = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
        if ($Dry) { DryNote 'irm https://astral.sh/uv/install.ps1 | iex   (into %USERPROFILE%\.local\bin)' }
        else {
            # in a child PowerShell, so the uv installer cannot end this session
            $env:UV_INSTALL_DIR = Join-Path $env:USERPROFILE '.local\bin'
            $env:UV_NO_MODIFY_PATH = '1'
            powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
            if (-not (Test-Path $Uv)) { throw "uv was not installed (see the messages above)" }
        }
    }

    # Google Workspace CLI (gwscli): Drive, Calendar and Gmail read straight from Google, no AI needed. Google's own
    # installer from dl.google.com (we don't ship Google's binary); kept if present; a failure never stops this install
    $GwsDir = Join-Path $env:USERPROFILE '.local\bin'
    $Gws = Get-Command gwscli -ErrorAction SilentlyContinue
    if (-not $Gws -and (Test-Path (Join-Path $GwsDir 'gwscli.exe'))) { $Gws = Join-Path $GwsDir 'gwscli.exe' }
    if ($Gws) { Info "Google Workspace CLI: $(if ($Gws.Source) { $Gws.Source } else { $Gws })" }
    elseif ($env:MEETINGS_NO_GWSCLI) { Info "Google Workspace CLI: skipped (MEETINGS_NO_GWSCLI); Google goes through Claude's connectors" }
    elseif ($Dry) { DryNote "irm https://dl.google.com/workspace-cli/install.ps1 | iex   (into $GwsDir)" }
    else {
        try {
            # in a child PowerShell, so Google's installer cannot end this session
            $env:GWSCLI_INSTALL_DIR = $GwsDir
            powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://dl.google.com/workspace-cli/install.ps1 | iex' *> $null
            if (Test-Path (Join-Path $GwsDir 'gwscli.exe')) {
                $Gws = Join-Path $GwsDir 'gwscli.exe'
                Info "Google Workspace CLI: installed $Gws (sign in with Google on the setup page)"
                if (($env:Path -split ';') -notcontains $GwsDir) { $env:Path = "$($env:Path.TrimEnd(';'));$GwsDir" }
            } else { throw 'not installed' }
        } catch {
            Info "Google Workspace CLI could not be installed (no problem: Google goes through Claude's connectors;"
            Info '  to try again: irm https://dl.google.com/workspace-cli/install.ps1 | iex)'
        }
    }
    if ($Gws -and $env:MEETINGS_GWSCLI_CLIENT_FILE -and (Test-Path $env:MEETINGS_GWSCLI_CLIENT_FILE)) {
        $GwsExe = if ($Gws.Source) { $Gws.Source } else { $Gws }
        if ($Dry) { DryNote "$GwsExe auth setup --oauth_client_file=$($env:MEETINGS_GWSCLI_CLIENT_FILE)" }
        else {
            try {
                & $GwsExe auth setup "--oauth_client_file=$($env:MEETINGS_GWSCLI_CLIENT_FILE)" *> $null
                if ($LASTEXITCODE -eq 0) { Info 'Google Workspace CLI: OAuth client configured from MEETINGS_GWSCLI_CLIENT_FILE' }
                else { throw 'setup failed' }
            } catch { Info 'Google Workspace CLI: could not apply MEETINGS_GWSCLI_CLIENT_FILE (drop it on the setup page instead)' }
        }
    }

    # ---- 3. Python 3.12 ----
    Step '3/8 Python 3.12'
    $Py = $null
    $env:UV_PYTHON_PREFERENCE = 'only-managed'
    if ($Dry) {
        DryNote "$Uv python install 3.12"
        if (Test-Path $Uv) { $Py = (& $Uv python find 3.12) }
        if (-not $Py) { $c = Get-Command python -ErrorAction SilentlyContinue; if ($c) { $Py = $c.Source } }
        Info "python (for this preview): $Py"
    } else {
        & $Uv python install 3.12
        if ($LASTEXITCODE -ne 0) { throw 'uv python install 3.12 failed' }
        $Py = (& $Uv python find 3.12)
        if ($LASTEXITCODE -ne 0 -or -not $Py) { throw 'uv could not find Python 3.12' }
        $Py = "$Py".Trim()
        Info "python: $Py"
    }

    # ---- 4. the app: a new version folder, then switch the app pointer ----
    Step '4/8 App'
    $Stamp = Get-Date -Format 'yyyyMMddTHHmmss'
    $RefSafe = ($Ref -replace '[^A-Za-z0-9._-]', '-')
    $Src = $null
    if ($FromHere) {
        $Src = $PSScriptRoot
        if (-not $Src -or -not (Get-MeetingsPkg $Src)) {
            throw 'MEETINGS_FROM_HERE: run this script as a file from the checkout (powershell -File .\install.ps1)'
        }
        $Name = "local-$Stamp"; $Origin = "local:$Src"
    } else {
        $Name = "$RefSafe-$Stamp"; $Origin = "github:$Repo@$Ref"
    }
    $Versions = Join-Path $AppHome 'versions'
    $VDir = Join-Path $Versions $Name
    $K = 2; $Base = $Name
    while (Test-Path $VDir) { $Name = "${Base}_$K"; $VDir = Join-Path $Versions $Name; $K++ }   # two runs in one second
    if ($Dry) { DryNote "create $VDir" } else { New-Item -ItemType Directory -Force -Path $Versions | Out-Null }

    if ($FromHere) {
        Info "copying $Src -> $VDir"
        if ($Dry) { DryNote "robocopy `"$Src`" `"$VDir`" /E (without .git, __pycache__, config.json, .env)" }
        else {
            robocopy $Src $VDir /E /XD .git __pycache__ .ruff_cache /XF config.json .env *.tmp *.new /NFL /NDL /NJH /NJS /NP | Out-Null
            if ($LASTEXITCODE -ge 8) { throw "copy failed (robocopy exit $LASTEXITCODE)" }
            $global:LASTEXITCODE = 0
        }
    } else {
        $ZipUrl = "https://github.com/$Repo/archive/$Ref.zip"
        Info "downloading $ZipUrl"
        if ($Dry) { DryNote "download $ZipUrl and unpack it into $VDir" }
        else {
            $Tmp = Join-Path ([IO.Path]::GetTempPath()) "meetings-install-$Stamp"   # left for Windows to clean up
            New-Item -ItemType Directory -Path $Tmp | Out-Null
            $Zip = Join-Path $Tmp 'app.zip'
            try { Invoke-WebRequest -UseBasicParsing -Uri $ZipUrl -OutFile $Zip }
            catch { throw "download failed: $ZipUrl (is MEETINGS_REPO right?) $_" }
            $Unpacked = Join-Path $Tmp 'unpacked'
            Expand-Archive -Path $Zip -DestinationPath $Unpacked
            $Inner = Get-ChildItem -Path $Unpacked -Directory | Select-Object -First 1
            if (-not $Inner) { throw 'the download is empty' }
            Move-Item -Path $Inner.FullName -Destination $VDir   # $VDir does not exist yet
        }
    }
    if (-not $Dry) {
        if (-not (Get-MeetingsPkg $VDir)) { throw "$VDir does not look like Meetings (no src\meetings package)" }
        $SourceFile = Join-Path $VDir '.install-source'
        if (-not (Test-Path $SourceFile)) {
            [IO.File]::WriteAllLines($SourceFile, [string[]]@("source=$Origin", "repo=$Repo", "ref=$Ref", "installed=$Stamp"))
        }
    }

    $NewVerFile = @(((Get-MeetingsPkg $VDir) | ForEach-Object { Join-Path $_ 'VERSION' }), (Join-Path $VDir 'VERSION')) | Where-Object { Test-Path $_ } | Select-Object -First 1
    $NewVer = if ($NewVerFile) { (Get-Content $NewVerFile -TotalCount 1).Trim() } else { '?' }
    $Down = $false
    if ($OldVer) {
        if ($OldVer -eq $NewVer) { Info "reinstalling $NewVer (same version)" } else { Info "upgrading $OldVer -> $NewVer" }
        $a = $null; $b = $null
        if ([version]::TryParse($OldVer, [ref]$a) -and [version]::TryParse($NewVer, [ref]$b) -and $b -lt $a) {
            $Down = $true; Write-Host "  note: $NewVer is older than the installed $OldVer. Your data is kept either way." -ForegroundColor Yellow
        }
    }

    # the app pointer: a junction APP\app -> versions\<new>. An older junction is renamed aside (never deleted).
    $AppLink = Join-Path $AppHome 'app'
    $AppDir = $AppLink
    $Existing = Get-Item -LiteralPath $AppLink -Force -ErrorAction SilentlyContinue
    if ($Existing -and -not ($Existing.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "$AppLink exists and is not a link made by this installer; move it away yourself, then run again"
    }
    if ($Dry) {
        if ($Existing) { DryNote "rename the old link $AppLink -> app.old-$Stamp" }
        DryNote "junction $AppLink -> $VDir"
    } else {
        $OldPkg = Get-MeetingsPkg $AppLink; if (-not $OldPkg) { $OldPkg = Join-Path $AppLink 'meetings' }; $OldRun = Join-Path $AppLink 'run.py'; $OldBackup = Join-Path $AppLink 'backup.py'
        if ($Existing -and ((Test-Path (Join-Path $OldPkg '__main__.py')) -or (Test-Path $OldRun) -or (Test-Path $OldBackup))) {   # upgrading: back up first
            if (Test-Path (Join-Path $OldPkg '__main__.py')) { & $Py -X utf8 -I $OldPkg backup.py --now *> $null }
            elseif (Test-Path $OldRun) { & $Py -X utf8 -I $OldRun backup.py --now *> $null }
            else { & $Py -X utf8 -I $OldBackup --now *> $null }
            if ($LASTEXITCODE -eq 0) { Info 'backed up your notes before upgrading (Settings > Backup lists it)' }
            else { Info 'note: the backup before upgrading did not work; continuing (upgrades never touch your notes)' }
        }
        if ($Existing) {
            $Prev = $Existing.Target
            Rename-Item -LiteralPath $AppLink -NewName "app.old-$Stamp"
            Info "previous version kept: $Prev"
        }
        try {
            New-Item -ItemType Junction -Path $AppLink -Target $VDir | Out-Null
        } catch {
            # no junction possible (unusual file system): the jobs run the version folder itself
            $AppDir = $VDir
            [IO.File]::WriteAllText((Join-Path $AppHome 'app-path.txt'), "$VDir`r`n")
            Info "could not create the app link ($_); using $VDir directly (recorded in app-path.txt)"
        }
        # read by meetings.cmd (`set /p`): our own pointer file, replaced on every install; no byte-order mark
        [IO.File]::WriteAllText((Join-Path $AppHome 'python-path.txt'), "$Py`r`n")
    }

    # ---- 5. notes folders and background jobs ----
    if (-not $OldVer -and -not $PortSet -and -not (Test-Path (Join-Path $AppHome 'config.json'))) {
        foreach ($p in $Port..($Port + 39)) {   # a fresh install whose port is taken: the next free one
            $l = $null
            try { $l = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $p); $l.Start(); $l.Stop()
                  if ($p -ne $Port) { Write-Host "  port $Port is already in use on this computer; Meetings will use $p" -ForegroundColor Yellow; $Port = $p; $PortSet = $true }
                  break } catch { if ($l) { try { $l.Stop() } catch {} } }
        }
    }
    Step '5/8 Notes folders and background jobs'
    $SvcArgs = @('install', '--python', $Py)
    if ($PortSet) { $SvcArgs += @('--port', "$Port") }
    if ($Dry) {
        if ($Src -and $Py) {
            & $Py -X utf8 -I (Get-MeetingsPkg $Src) service.py @SvcArgs --dry-run --app-dir $AppDir
        } else { DryNote "$Py -X utf8 -I $AppDir\meetings service.py $($SvcArgs -join ' ')" }
    } else {
        & $Py -X utf8 -I (Get-MeetingsPkg $AppDir) service.py @SvcArgs --app-dir $AppDir
        if ($LASTEXITCODE -ne 0) { throw 'registering the background jobs failed (see above)' }
    }
    $InfoSvc = if ($Dry) { if ($Src) { Get-MeetingsPkg $Src } else { $null } } else { Get-MeetingsPkg $AppDir }
    $Notes = ''; $Logs = ''; $NotesN = ''; $Backups = ''; $BackupsN = ''; $SetupDone = $false
    if ($InfoSvc -and $Py) {
        $InfoArgs = @('info', '--app-dir', $AppDir)
        if ($PortSet) { $InfoArgs += @('--port', "$Port") }
        foreach ($line in (& $Py -X utf8 -I $InfoSvc service.py @InfoArgs)) {
            if ($line -like 'notes=*') { $Notes = $line.Substring(6) }
            elseif ($line -like 'logs=*') { $Logs = $line.Substring(5) }
            elseif ($line -like 'port=*') { $Port = [int]$line.Substring(5) }
            elseif ($line -like 'notes_count=*') { $NotesN = $line.Substring(12) }
            elseif ($line -like 'backups=*') { $Backups = $line.Substring(8) }
            elseif ($line -like 'backup_count=*') { $BackupsN = $line.Substring(13) }
            elseif ($line -eq 'setup_done=1') { $SetupDone = $true }
        }
    }

    # ---- 6. the meetings command ----
    Step "6/8 'meetings' command"
    $Bin = Join-Path $AppHome 'bin'
    $Shim = Join-Path $Bin 'meetings.cmd'
    $Ours = (Test-Path $Shim) -and ((Get-Content $Shim -Raw) -match 'created by the Meetings installer')
    if ((Test-Path $Shim) -and -not $Ours) { Info "$Shim exists and is not ours, kept" }
    elseif ($Dry) { DryNote "create $Shim" }
    else {
        New-Item -ItemType Directory -Force -Path $Bin | Out-Null
        $lines = @('@echo off', 'rem The Meetings command (created by the Meetings installer; safe to delete).')
        if ($env:MEETINGS_HOME) { $lines += "if not defined MEETINGS_HOME set `"MEETINGS_HOME=$env:MEETINGS_HOME`"" }
        if ($env:MEETING_NOTES_DIR) { $lines += "if not defined MEETING_NOTES_DIR set `"MEETING_NOTES_DIR=$env:MEETING_NOTES_DIR`"" }
        $lines += 'set /p MEETINGS_PY=<"%~dp0..\python-path.txt"'
        $lines += '"%MEETINGS_PY%" -X utf8 -I "%~dp0..\app\src\meetings" %*'
        Set-Content -Path $Shim -Encoding ASCII -Value $lines   # ours: created now, or updated from an earlier install
        Info $(if ($Ours) { "updated $Shim" } else { "created $Shim" })
    }
    $UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not $UserPath) { $UserPath = '' }
    if (($UserPath -split ';') -notcontains $Bin) {
        if ($Dry) { DryNote "add $Bin to your user PATH" }
        else {
            $NewPath = if ($UserPath) { "$($UserPath.TrimEnd(';'));$Bin" } else { $Bin }
            [Environment]::SetEnvironmentVariable('Path', $NewPath, 'User')
            Info "added $Bin to your user PATH"
        }
    }
    # this session too: `irm ... | iex` runs here, so `meetings` works right away (other open terminals need a restart)
    if (-not $Dry -and (($env:Path -split ';') -notcontains $Bin)) { $env:Path = "$($env:Path.TrimEnd(';'));$Bin" }

    # ---- 7. wait for the dashboard ----
    Step '7/8 Dashboard'
    $Up = $false
    if ($Dry) { DryNote "wait up to 30 s for http://127.0.0.1:$Port/api/version" }
    else {
        for ($i = 0; $i -lt 30; $i++) {
            try {
                $r = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$Port/api/version" -TimeoutSec 2
                if ($r.StatusCode -eq 200) { $Up = $true; break }
            } catch { Start-Sleep -Seconds 1 }
        }
        if ($Up) { Info "running on http://localhost:$Port/" }
        else { Info "not answering yet on port $Port. Check: meetings status, meetings logs" }
    }

    # ---- 8. open the setup page ----
    if ($OldVer -or $SetupDone) { Step '8/8 Dashboard'; $Setup = "http://localhost:$Port/" }
    else { Step '8/8 Setup page'; $Setup = "http://localhost:$Port/setup" }
    if ($NoOpen) { Info "open $Setup when you are ready" }
    elseif ($Dry) { DryNote "open $Setup in the browser" }
    elseif ($Up) {
        $Chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
                    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
                    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe") | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
        if ($Chrome) { Start-Process -FilePath $Chrome -ArgumentList $Setup } else { Start-Process $Setup }
        Info "opened $Setup"
    } else { Info "open $Setup once the dashboard runs" }

    Write-Host ''
    if ($OldVer -and $OldVer -eq $NewVer) { Write-Host "Reinstalled Meetings $NewVer." -ForegroundColor Green }
    elseif ($OldVer -and $Down) { Write-Host "Switched to Meetings $NewVer (was $OldVer)." -ForegroundColor Green }
    elseif ($OldVer) { Write-Host "Upgraded: Meetings $OldVer -> $NewVer." -ForegroundColor Green }
    else { Write-Host "Done: Meetings $NewVer is installed." -ForegroundColor Green }
    Info "Dashboard   http://localhost:$Port/"
    Info "App         $AppHome (version $Name)"
    if ($Notes) { Info ("Notes       $Notes" + $(if ($NotesN) { " ($NotesN notes, kept)" } else { '' })) }
    if ($Backups) { Info ("Backups     $Backups" + $(if ($BackupsN) { " ($BackupsN kept)" } else { '' })) }
    if ($Logs) { Info "Logs        $Logs" }
    Info 'Commands    meetings status | start | stop | open | logs | restore | upgrade | uninstall'
    Info "'meetings' not recognized? Open a new terminal (PATH changes reach only new ones), or run: $Shim version"
    Info "Check       meetings version   (should print: Meetings $NewVer)"
    Info "Upgrade     run this installer again (or: meetings upgrade); older versions stay in $Versions"
    Info 'Uninstall   meetings uninstall (guided: backs up first, keeps everything unless you choose)'
    Info "Claude Code (optional): claude mcp add --scope user meetings -- `"$Py`" -X utf8 -I `"$AppDir\src\meetings`" mcp_server.py"
}

Install-Meetings
