#!/bin/sh
# Meetings uninstaller for macOS and Linux: stops the background jobs, offers a fresh backup, then asks what to remove
# (the app, logs, the command, your notes, your backups). Everything is kept unless you say otherwise.
#   sh <app>/src/meetings/system/uninstall.sh [--dry-run] [--keep-all]      (or simply: meetings uninstall)
set -eu
case "$(uname -s)" in
  Darwin) DEF_HOME="$HOME/Library/Application Support/Meetings" ;;
  *) DEF_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/meetings" ;;
esac
APP_HOME="${MEETINGS_HOME:-$DEF_HOME}"
PY="$APP_HOME/python"
[ -x "$PY" ] || PY=$(command -v python3 || true)
[ -n "$PY" ] || { echo "error: no Python found to run Meetings" >&2; exit 1; }
CLI="$APP_HOME/app/src/meetings"                                     # the package folder (src/meetings/__main__.py)
[ -f "$CLI/__main__.py" ] || CLI="$APP_HOME/app/meetings"             # versions before the src/ layout
[ -f "$CLI/__main__.py" ] || CLI="$(cd "$(dirname "$0")/.." && pwd)"  # this script's own package
[ -f "$CLI/__main__.py" ] || { echo "error: the meetings package was not found in $APP_HOME/app" >&2; exit 1; }
# read answers from the terminal even when this script itself was piped in (curl … | sh)
if [ ! -t 0 ] && (exec </dev/tty) 2>/dev/null; then exec "$PY" -X utf8 -I "$CLI" uninstall "$@" </dev/tty; fi
exec "$PY" -X utf8 -I "$CLI" uninstall "$@"
