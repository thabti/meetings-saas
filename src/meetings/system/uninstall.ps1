# Meetings uninstaller for Windows: stops the background jobs (Task Scheduler), offers a fresh backup, then asks what to
# remove (the app, logs, the command and its PATH entry, your notes, your backups). Everything is kept unless you say so.
#   powershell -ExecutionPolicy Bypass -File <app>\src\meetings\system\uninstall.ps1   (or: meetings uninstall; MEETINGS_DRY_RUN=1 to preview)
function Uninstall-Meetings {
    $ErrorActionPreference = 'Stop'
    $AppHome = if ($env:MEETINGS_HOME) { $env:MEETINGS_HOME } else { Join-Path $env:LOCALAPPDATA 'Meetings' }
    $Py = $null
    $PyFile = Join-Path $AppHome 'python-path.txt'
    if (Test-Path $PyFile) { $Py = (Get-Content -Path $PyFile -TotalCount 1).Trim() }
    if (-not $Py -or -not (Test-Path $Py)) { $c = Get-Command python -ErrorAction SilentlyContinue; if ($c) { $Py = $c.Source } }
    if (-not $Py) { throw 'no Python found to run Meetings' }
    $AppDir = Join-Path $AppHome 'app'
    $AppPath = Join-Path $AppHome 'app-path.txt'
    if (-not (Test-Path (Join-Path $AppDir 'src\meetings\__main__.py')) -and -not (Test-Path (Join-Path $AppDir 'meetings\__main__.py')) -and (Test-Path $AppPath)) { $AppDir = (Get-Content -Path $AppPath -TotalCount 1).Trim() }
    $CliArgs = @('uninstall')
    if ($env:MEETINGS_DRY_RUN -eq '1' -or $env:MEETINGS_DRY_RUN -eq 'true') { $CliArgs += '--dry-run' }
    if ($env:MEETINGS_KEEP_ALL -eq '1') { $CliArgs += '--keep-all' }
    Set-Location $env:USERPROFILE   # not inside the app folder, so it can be removed
    $Pkg = if (Test-Path (Join-Path $AppDir 'src\meetings\__main__.py')) { Join-Path $AppDir 'src\meetings' } else { Join-Path $AppDir 'meetings' }
    & $Py -X utf8 -I $Pkg @CliArgs
}
Uninstall-Meetings
