#!/bin/sh
# Meetings installer for macOS and Linux. Re-running it upgrades. It never deletes anything.
#
#   curl -fsSL https://raw.githubusercontent.com/thabti/meetings/main/install.sh | sh
#   ./install.sh --from-here            install from this checkout instead of downloading
#
# Flags: --dry-run (print every action, change nothing) --from-here --no-open --port N
# Environment: MEETINGS_REPO, MEETINGS_REF, MEETINGS_PORT, MEETINGS_HOME (app folder), MEETING_NOTES_DIR (notes),
#   MEETINGS_NO_MODIFY_PATH=1 (do not add ~/.local/bin to your shell's startup file),
#   MEETINGS_NO_GWSCLI=1 (do not install Google's Workspace CLI),
#   MEETINGS_GWSCLI_CLIENT_FILE=/path/to/client_secret.json (pre-configure gwscli's OAuth client for your org)
#
# What it does: gets uv (https://docs.astral.sh/uv/) and a private Python 3.12 through it, and Google's Workspace CLI
# (gwscli, from dl.google.com) when it is missing; puts the app into
# APP_HOME/versions/<ref>-<time> and points APP_HOME/app at it (older versions stay); creates the notes folders;
# registers the background jobs for your user (src/meetings/system/service.py: LaunchAgents / systemd --user, no admin rights); adds the
# `meetings` command to ~/.local/bin (and that folder to PATH in your shell's startup file); waits for the dashboard and opens its setup page.

MEETINGS_REPO="${MEETINGS_REPO:-thabti/meetings}"   # GitHub "owner/name" to download from
MEETINGS_REF="${MEETINGS_REF:-main}"               # branch or tag
PORT_SET="${MEETINGS_PORT:+1}"
MEETINGS_PORT="${MEETINGS_PORT:-8765}"

set -eu

# the whole script is a function called on the last line, so `curl | sh` runs nothing before it has all of it
main() {
  DRY=0; FROM_HERE=0; OPEN=1
  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run) DRY=1 ;;
      --from-here) FROM_HERE=1 ;;
      --no-open) OPEN=0 ;;
      --port) [ $# -ge 2 ] || die "--port needs a number"; MEETINGS_PORT="$2"; PORT_SET=1; shift ;;
      --port=*) MEETINGS_PORT="${1#--port=}"; PORT_SET=1 ;;
      -h|--help) sed -n '2,17p' "$0" 2>/dev/null || true; exit 0 ;;
      *) die "unknown option: $1 (try --help)" ;;
    esac
    shift
  done
  case "$MEETINGS_PORT" in ''|*[!0-9]*) die "port must be a number: $MEETINGS_PORT" ;; esac

  if [ -t 1 ]; then B=$(printf '\033[1m'); G=$(printf '\033[32m'); Y=$(printf '\033[33m'); N=$(printf '\033[0m')
  else B=""; G=""; Y=""; N=""; fi

  # ---- 1. system and folders (must match paths.py) ----
  step "1/8 System"
  OS=$(uname -s); ARCH=$(uname -m)
  case "$OS" in
    Darwin) PLAT=mac; DEF_HOME="$HOME/Library/Application Support/Meetings" ;;
    Linux) PLAT=linux; DEF_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/meetings" ;;
    *) die "$OS is not supported by this script. On Windows use install.ps1 (PowerShell)." ;;
  esac
  APP_HOME="${MEETINGS_HOME:-$DEF_HOME}"
  info "$OS $ARCH; app folder: $APP_HOME"
  [ "$DRY" = 1 ] && info "${Y}dry run: nothing is changed${N}"
  command -v tar >/dev/null 2>&1 || die "tar is needed"
  EXISTING=0; OLDVER=""
  if [ -L "$APP_HOME/app" ] && { [ -n "$(pkg_of "$APP_HOME/app")" ] || [ -f "$APP_HOME/app/server.py" ]; }; then
    EXISTING=1
    OLDVER=$(cat "$(pkg_of "$APP_HOME/app")/VERSION" 2>/dev/null || cat "$APP_HOME/app/VERSION" 2>/dev/null || echo "an earlier version")
    info "${B}Meetings $OLDVER is installed here: this run upgrades it.${N}"
    info "Your notes, settings and backups are kept; the current version stays in $APP_HOME/versions."
  elif [ -f "$APP_HOME/config.json" ]; then
    info "Found settings from an earlier install ($APP_HOME/config.json): they are kept and used again."
  fi

  # ---- 2. uv ----
  step "2/8 Tools (uv, Google Workspace CLI)"
  UV=$(command -v uv 2>/dev/null || true)
  [ -n "$UV" ] || { [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"; } || true
  if [ -n "$UV" ]; then
    info "using $UV ($("$UV" --version 2>/dev/null || echo '?'))"
  else
    command -v curl >/dev/null 2>&1 || die "curl is needed to install uv"
    if [ "$DRY" = 1 ]; then
      dry "curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=\"$HOME/.local/bin\" UV_NO_MODIFY_PATH=1 sh"
      UV="$HOME/.local/bin/uv"
    else
      curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh
      UV="$HOME/.local/bin/uv"
      [ -x "$UV" ] || die "uv was not installed (see the messages above)"
    fi
  fi

  # Google Workspace CLI (gwscli): Drive, Calendar and Gmail read straight from Google, no AI needed. Google's own
  # installer from dl.google.com (we don't ship Google's binary); kept if present; a failure never stops this install
  GWS=$(command -v gwscli 2>/dev/null || true)
  [ -n "$GWS" ] || { [ -x "$HOME/.local/bin/gwscli" ] && GWS="$HOME/.local/bin/gwscli"; } || true
  if [ -n "$GWS" ]; then
    info "Google Workspace CLI: $GWS"
  elif [ -n "${MEETINGS_NO_GWSCLI:-}" ]; then
    info "Google Workspace CLI: skipped (MEETINGS_NO_GWSCLI); Google goes through Claude's connectors"
  elif ! command -v bash >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
    info "${Y}Google Workspace CLI not installed (needs bash and curl).${N} Google goes through Claude's connectors."
  elif [ "$DRY" = 1 ]; then
    dry "curl -fsSL https://dl.google.com/workspace-cli/install.sh | GWSCLI_INSTALL_DIR=\"$HOME/.local/bin\" bash"
  elif curl -fsSL https://dl.google.com/workspace-cli/install.sh </dev/null | GWSCLI_INSTALL_DIR="$HOME/.local/bin" bash >/dev/null 2>&1 \
       && [ -x "$HOME/.local/bin/gwscli" ]; then
    GWS="$HOME/.local/bin/gwscli"
    info "Google Workspace CLI: installed $GWS (sign in with Google on the setup page)"
  else
    info "${Y}Google Workspace CLI could not be installed${N} (no problem: Google goes through Claude's connectors;"
    info "  to try again: curl -fsSL https://dl.google.com/workspace-cli/install.sh | bash)"
  fi
  if [ -n "$GWS" ] && [ -n "${MEETINGS_GWSCLI_CLIENT_FILE:-}" ] && [ -f "$MEETINGS_GWSCLI_CLIENT_FILE" ]; then
    if [ "$DRY" = 1 ]; then
      dry "$GWS auth setup --oauth_client_file=\"$MEETINGS_GWSCLI_CLIENT_FILE\""
    elif "$GWS" auth setup --oauth_client_file="$MEETINGS_GWSCLI_CLIENT_FILE" </dev/null >/dev/null 2>&1; then
      info "Google Workspace CLI: OAuth client configured from MEETINGS_GWSCLI_CLIENT_FILE"
    else
      info "${Y}Google Workspace CLI: could not apply MEETINGS_GWSCLI_CLIENT_FILE${N} (drop it on the setup page instead)"
    fi
  fi

  # ---- 3. Python 3.12 ----
  step "3/8 Python 3.12"
  PY=""
  if [ "$DRY" = 1 ]; then
    dry "$UV python install 3.12"
    [ -x "$UV" ] && PY=$(UV_PYTHON_PREFERENCE=only-managed "$UV" python find 3.12 2>/dev/null </dev/null || true)
    [ -n "$PY" ] || PY=$(command -v python3 || true)
    info "python (for this preview): ${PY:-none}"
  else
    "$UV" python install 3.12 </dev/null
    PY=$(UV_PYTHON_PREFERENCE=only-managed "$UV" python find 3.12 </dev/null) || die "uv could not find Python 3.12"
    info "python: $PY"
  fi

  # ---- 4. the app: a new version folder, then switch the app pointer ----
  step "4/8 App"
  STAMP=$(date +%Y%m%dT%H%M%S)
  REF_SAFE=$(printf '%s' "$MEETINGS_REF" | tr -c 'A-Za-z0-9._-' '-')
  if [ "$FROM_HERE" = 1 ]; then
    SRC=$(cd "$(dirname "$0")" && pwd)
    [ -n "$(pkg_of "$SRC")" ] || die "--from-here: no src/meetings/ package next to $0"
    NAME="local-$STAMP"; ORIGIN="local:$SRC"
  else
    SRC=""; NAME="$REF_SAFE-$STAMP"; ORIGIN="github:$MEETINGS_REPO@$MEETINGS_REF"
  fi
  VDIR="$APP_HOME/versions/$NAME"
  K=2; while [ -e "$VDIR" ]; do VDIR="$APP_HOME/versions/${NAME}_$K"; K=$((K + 1)); done   # two runs in one second (N is a colour)
  NAME=$(basename "$VDIR")
  if [ -e "$APP_HOME/app" ] && [ ! -L "$APP_HOME/app" ]; then
    die "$APP_HOME/app exists and is not a link made by this installer; move it away yourself, then run again"
  fi
  run mkdir -p "$VDIR"
  if [ "$FROM_HERE" = 1 ]; then
    info "copying $SRC -> $VDIR"
    if [ "$DRY" = 1 ]; then
      dry "tar -C \"$SRC\" --exclude .git --exclude config.json --exclude __pycache__ ... -cf - . | tar -C \"$VDIR\" -xf -"
    else
      (cd "$SRC" && tar --exclude ./.git --exclude ./config.json --exclude ./.env --exclude '__pycache__' --exclude ./__pycache__ \
        --exclude '*/__pycache__' --exclude ./.ruff_cache --exclude '*.tmp' --exclude '*.new' --exclude '*.new.*' -cf - .) | tar -C "$VDIR" -xf -
    fi
  else
    TGZ_URL="https://github.com/$MEETINGS_REPO/archive/$MEETINGS_REF.tar.gz"
    info "downloading $TGZ_URL"
    if [ "$DRY" = 1 ]; then
      dry "curl -fsSL $TGZ_URL -o <temp file>"
      dry "tar -xzf <temp file> -C \"$VDIR\" --strip-components=1"
    else
      command -v curl >/dev/null 2>&1 || die "curl is needed"
      TMPD=$(mktemp -d "${TMPDIR:-/tmp}/meetings-install.XXXXXX")   # left for the system to clean up
      curl -fsSL "$TGZ_URL" -o "$TMPD/app.tar.gz" || die "download failed: $TGZ_URL (is MEETINGS_REPO right?)"
      tar -xzf "$TMPD/app.tar.gz" -C "$VDIR" --strip-components=1
    fi
  fi
  if [ "$DRY" = 0 ]; then
    [ -n "$(pkg_of "$VDIR")" ] || die "$VDIR does not look like Meetings (no src/meetings/ package)"
    printf 'source=%s\nrepo=%s\nref=%s\ninstalled=%s\n' "$ORIGIN" "$MEETINGS_REPO" "$MEETINGS_REF" "$STAMP" \
      > "$VDIR/.install-source"   # a new file in the new version folder
  else
    dry "write $VDIR/.install-source"
  fi
  NEWVER=$(cat "$(pkg_of "$VDIR")/VERSION" 2>/dev/null || cat "$VDIR/VERSION" 2>/dev/null || echo "?"); DOWN=0
  if [ "$EXISTING" = 1 ]; then
    if [ "$OLDVER" = "$NEWVER" ]; then info "reinstalling $NEWVER (same version)"
    else info "upgrading $OLDVER -> $NEWVER"; fi
    if [ "$OLDVER" != "$NEWVER" ] && [ "$NEWVER" != "?" ] && [ "$OLDVER" != "an earlier version" ] \
       && [ "$(printf '%s\n%s\n' "$OLDVER" "$NEWVER" | sort -t. -k1,1n -k2,2n -k3,3n | head -n1)" = "$NEWVER" ]; then
      info "${Y}note: $NEWVER is older than the installed $OLDVER.${N} Your data is kept either way."; DOWN=1
    fi
  fi
  PREV=""
  [ -L "$APP_HOME/app" ] && PREV=$(readlink "$APP_HOME/app" || true)
  # upgrading: a fresh, verified backup with the version you have, before anything changes
  # the installed version's own backup: the meetings package (1.1+), or backup.py at the top (1.0.x)
  # (path and script name kept apart: the app folder's path may contain spaces, e.g. "Application Support")
  OLD_ENTRY=""; OLD_SCRIPT=""
  if [ -n "$(pkg_of "$APP_HOME/app")" ]; then OLD_ENTRY=$(pkg_of "$APP_HOME/app"); OLD_SCRIPT="backup.py"
  elif [ -f "$APP_HOME/app/run.py" ]; then OLD_ENTRY="$APP_HOME/app/run.py"; OLD_SCRIPT="backup.py"
  elif [ -f "$APP_HOME/app/backup.py" ]; then OLD_ENTRY="$APP_HOME/app/backup.py"; fi
  if [ -n "$PREV" ] && [ -n "$OLD_ENTRY" ]; then
    if [ "$DRY" = 1 ]; then
      dry "\"$PY\" -X utf8 -I \"$OLD_ENTRY\" $OLD_SCRIPT --now   (backup before upgrading)"
    elif "$PY" -X utf8 -I "$OLD_ENTRY" $OLD_SCRIPT --now >/dev/null 2>&1; then
      info "backed up your notes before upgrading (Settings → Backup lists it)"
    else
      info "note: the backup before upgrading did not work; continuing (upgrades never touch your notes)"
    fi
  fi
  # switch the pointers (links this installer owns): the app version and the Python the jobs use
  run ln -sfn "versions/$NAME" "$APP_HOME/app"
  [ -n "$PREV" ] && info "previous version kept: $APP_HOME/$PREV (switch back: ln -sfn \"$PREV\" \"$APP_HOME/app\")"
  if [ -e "$APP_HOME/python" ] && [ ! -L "$APP_HOME/python" ]; then
    die "$APP_HOME/python exists and is not a link made by this installer"
  fi
  run ln -sfn "$PY" "$APP_HOME/python"

  # ---- 5. notes folders and background jobs ----
  if [ "$EXISTING" = 0 ] && [ "$PORT_SET" != 1 ] && [ ! -f "$APP_HOME/config.json" ] && [ -n "$PY" ]; then
    FREE=$("$PY" -c 'import socket,sys
p0=int(sys.argv[1])
for p in range(p0, p0+40):
    s=socket.socket()
    try:
        s.bind(("127.0.0.1", p)); print(p); break
    except OSError: pass
    finally: s.close()' "$MEETINGS_PORT" 2>/dev/null || true)
    if [ -n "$FREE" ] && [ "$FREE" != "$MEETINGS_PORT" ]; then
      info "${Y}port $MEETINGS_PORT is already in use on this computer;${N} Meetings will use $FREE"
      MEETINGS_PORT="$FREE"; PORT_SET=1
    fi
  fi
  step "5/8 Notes folders and background jobs"
  set -- install
  [ "$PORT_SET" = 1 ] && set -- "$@" --port "$MEETINGS_PORT"
  if [ "$DRY" = 1 ]; then
    if [ -n "$SRC" ] && [ -n "$PY" ]; then  # preview with the checkout's service code, rendered for the real paths
      "$PY" -X utf8 -I "$(pkg_of "$SRC")" service.py "$@" --dry-run --app-dir "$APP_HOME/app" --python "$APP_HOME/python" </dev/null
    else
      dry "\"$APP_HOME/python\" -X utf8 -I \"$APP_HOME/app/src/meetings\" service.py $*"
    fi
  else
    "$APP_HOME/python" -X utf8 -I "$(pkg_of "$APP_HOME/app")" service.py "$@" --python "$APP_HOME/python" </dev/null
  fi
  INFO_PY="$APP_HOME/python"; INFO_SVC="$(pkg_of "$APP_HOME/app")"
  if [ "$DRY" = 1 ]; then INFO_PY="${PY:-python3}"; INFO_SVC="${SRC:+$(pkg_of "$SRC")}"; fi
  NOTES=""; LOGS=""; PORT="$MEETINGS_PORT"; NOTES_N=""; BACKUPS=""; BACKUPS_N=""; SETUP_DONE=0
  if [ -n "$INFO_SVC" ] && [ -f "$INFO_SVC/__main__.py" ]; then
    set -- info --app-dir "$APP_HOME/app"
    [ "$PORT_SET" = 1 ] && set -- "$@" --port "$MEETINGS_PORT"
    INFO=$("$INFO_PY" -X utf8 -I "$INFO_SVC" service.py "$@" </dev/null || true)
    NOTES=$(printf '%s\n' "$INFO" | sed -n 's/^notes=//p')
    LOGS=$(printf '%s\n' "$INFO" | sed -n 's/^logs=//p')
    PORT=$(printf '%s\n' "$INFO" | sed -n 's/^port=//p')
    NOTES_N=$(printf '%s\n' "$INFO" | sed -n 's/^notes_count=//p')
    BACKUPS=$(printf '%s\n' "$INFO" | sed -n 's/^backups=//p')
    BACKUPS_N=$(printf '%s\n' "$INFO" | sed -n 's/^backup_count=//p')
    SETUP_DONE=$(printf '%s\n' "$INFO" | sed -n 's/^setup_done=//p')
    PORT="${PORT:-$MEETINGS_PORT}"
  fi

  # ---- 6. the meetings command ----
  step "6/8 'meetings' command"
  BIN="$HOME/.local/bin"; SHIM="$BIN/meetings"
  # ours = made by a Meetings installer for THIS install (another install's command, e.g. a second copy, is left alone)
  OURS=0; [ -f "$SHIM" ] && grep -q "created by the Meetings installer" "$SHIM" 2>/dev/null && grep -qF "$APP_HOME/" "$SHIM" && OURS=1
  if { [ -e "$SHIM" ] || [ -L "$SHIM" ]; } && [ "$OURS" = 0 ]; then
    info "$SHIM exists and is not ours, kept"
  elif [ "$DRY" = 1 ]; then
    dry "write $SHIM (runs $APP_HOME/python -X utf8 -I $APP_HOME/app/src/meetings)"
  else
    mkdir -p "$BIN"
    {
      printf '#!/bin/sh\n# The Meetings command (created by the Meetings installer; safe to delete).\n'
      [ -n "${MEETINGS_HOME:-}" ] && printf 'MEETINGS_HOME=%s; export MEETINGS_HOME\n' "$(shq "$MEETINGS_HOME")"
      [ -n "${MEETING_NOTES_DIR:-}" ] && printf 'MEETING_NOTES_DIR=%s; export MEETING_NOTES_DIR\n' "$(shq "$MEETING_NOTES_DIR")"
      printf 'exec %s -X utf8 -I %s "$@"\n' "$(shq "$APP_HOME/python")" "$(shq "$(pkg_of "$APP_HOME/app")")"
    } > "$SHIM.new.$$"
    chmod +x "$SHIM.new.$$"
    if [ "$OURS" = 1 ]; then mv -f "$SHIM.new.$$" "$SHIM"; info "updated $SHIM"   # our own shim, made by an earlier install
    elif [ -e "$SHIM" ]; then info "$SHIM appeared meanwhile, kept; new one at $SHIM.new.$$"
    else mv "$SHIM.new.$$" "$SHIM"; info "created $SHIM"; fi
  fi
  ON_PATH=0; case ":$PATH:" in *":$BIN:"*) ON_PATH=1 ;; esac
  [ "$ON_PATH" = 1 ] || add_to_path "$BIN"

  # ---- 7. wait for the dashboard ----
  step "7/8 Dashboard"
  UP=0
  if [ "$DRY" = 1 ]; then
    dry "wait up to 30 s for http://127.0.0.1:$PORT/api/version"
  elif command -v curl >/dev/null 2>&1; then
    i=0
    while [ $i -lt 30 ]; do
      if curl -fsS -m 2 -o /dev/null "http://127.0.0.1:$PORT/api/version" 2>/dev/null; then UP=1; break; fi
      sleep 1; i=$((i + 1))
    done
    if [ "$UP" = 1 ]; then info "${G}running on http://localhost:$PORT/${N}"
    else info "${Y}not answering yet on port $PORT.${N} Check: meetings status, meetings logs"; fi
  fi

  # ---- 8. open the setup page ----
  if [ "$EXISTING" = 1 ] || [ "$SETUP_DONE" = 1 ]; then
    step "8/8 Dashboard"; SETUP="http://localhost:$PORT/"
  else
    step "8/8 Setup page"; SETUP="http://localhost:$PORT/setup"
  fi
  if [ "$OPEN" = 0 ]; then info "open $SETUP when you are ready"
  elif [ "$DRY" = 1 ]; then dry "open $SETUP in the browser"
  elif [ "$UP" = 1 ]; then open_browser "$SETUP"; info "opened $SETUP"
  else info "open $SETUP once the dashboard runs"; fi

  if [ "$EXISTING" = 1 ] && [ "$OLDVER" = "$NEWVER" ]; then printf '\n%sReinstalled Meetings %s.%s\n' "$B" "$NEWVER" "$N"
  elif [ "$EXISTING" = 1 ] && [ "$DOWN" = 1 ]; then printf '\n%sSwitched to Meetings %s (was %s).%s\n' "$B" "$NEWVER" "$OLDVER" "$N"
  elif [ "$EXISTING" = 1 ]; then printf '\n%sUpgraded: Meetings %s -> %s.%s\n' "$B" "$OLDVER" "$NEWVER" "$N"
  else printf '\n%sDone: Meetings %s is installed.%s\n' "$B" "$NEWVER" "$N"; fi
  printf '  Dashboard   http://localhost:%s/\n' "$PORT"
  printf '  App         %s (version %s)\n' "$APP_HOME" "$NAME"
  [ -n "$NOTES" ] && printf '  Notes       %s%s\n' "$NOTES" "${NOTES_N:+ ($NOTES_N notes, kept)}"
  [ -n "$BACKUPS" ] && printf '  Backups     %s%s\n' "$BACKUPS" "${BACKUPS_N:+ ($BACKUPS_N kept)}"
  [ -n "$LOGS" ] && printf '  Logs        %s\n' "$LOGS"
  printf '  Commands    meetings status | start | stop | open | logs | restore | upgrade | uninstall\n'
  if [ "$ON_PATH" = 0 ]; then
    printf '\n  %s"meetings: command not found"?%s This terminal started before %s was on your PATH.\n' "$Y" "$N" "$BIN"
    printf '  Open a new terminal, or run:  export PATH="%s:$PATH"\n' "$BIN"
    printf '  (or use the full path: %s version)\n' "$SHIM"
  fi
  [ "$NEWVER" != "?" ] && printf '  Check       meetings version   (should print: Meetings %s)\n' "$NEWVER"
  printf '  Upgrade     run this installer again (or: meetings upgrade); older versions stay in %s/versions\n' "$APP_HOME"
  printf '  Uninstall   meetings uninstall (guided: backs up first, keeps everything unless you choose)\n'
  printf '  Claude Code (optional): claude mcp add --scope user meetings -- %s -X utf8 -I %s\n' \
    "$(shq "$APP_HOME/python")" "$(shq "$APP_HOME/app/src/meetings") mcp_server.py"
}

# the package folder inside an app folder: src/meetings (1.1.1+), meetings (1.1.0), "" for older versions
pkg_of() { if [ -f "$1/src/meetings/__main__.py" ]; then printf '%s' "$1/src/meetings"
  elif [ -f "$1/meetings/__main__.py" ]; then printf '%s' "$1/meetings"; fi; }

# put the command's folder on PATH for new terminals: append one marked line to the shell's startup file
# (never rewrites the file; skipped when the line is already there or MEETINGS_NO_MODIFY_PATH=1)
add_to_path() {
  dir="$1"; line="export PATH=\"$dir:\$PATH\"  # added by the Meetings installer"
  if [ -n "${MEETINGS_NO_MODIFY_PATH:-}" ]; then
    info "${Y}$dir is not on your PATH.${N} Add it: echo 'export PATH=\"$dir:\$PATH\"' >> ~/.profile"; return 0
  fi
  case "$(basename "${SHELL:-sh}")" in
    zsh) files="${ZDOTDIR:-$HOME}/.zshrc" ;;
    bash) if [ "$(uname -s)" = Darwin ]; then files="$HOME/.bash_profile $HOME/.bashrc"; else files="$HOME/.bashrc"; fi ;;
    fish) files="${XDG_CONFIG_HOME:-$HOME/.config}/fish/conf.d/meetings.fish"
          line="fish_add_path -g $(shq "$dir")  # added by the Meetings installer" ;;
    *) files="$HOME/.profile" ;;
  esac
  for f in $files; do
    if [ -f "$f" ] && grep -qF "$dir" "$f" 2>/dev/null; then info "$f already adds $dir to PATH"; continue; fi
    if [ "$DRY" = 1 ]; then dry "append to $f: $line"; continue; fi
    mkdir -p "$(dirname "$f")" && printf '\n%s\n' "$line" >> "$f" && info "added $dir to your PATH in $f" \
      || info "${Y}could not write $f.${N} Add this line yourself: $line"
  done
}

step() { printf '\n%s%s%s\n' "$B" "$*" "$N"; }
info() { printf '  %s\n' "$*"; }
dry() { printf '  [dry-run] %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
# run a command, or only print it in a dry run
run() { if [ "$DRY" = 1 ]; then dry "$*"; else "$@"; fi; }
# single-quote a value for a shell script
shq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }

open_browser() {
  if [ "$PLAT" = mac ]; then
    if [ -d "/Applications/Google Chrome.app" ] || [ -d "$HOME/Applications/Google Chrome.app" ]; then
      open -a "Google Chrome" "$1" 2>/dev/null && return 0
    fi
    open "$1" 2>/dev/null || true
    return 0
  fi
  [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] || { info "no desktop session: open $1 yourself"; return 0; }
  for b in google-chrome-stable google-chrome; do
    if command -v "$b" >/dev/null 2>&1; then nohup "$b" "$1" >/dev/null 2>&1 & return 0; fi
  done
  if command -v xdg-open >/dev/null 2>&1; then xdg-open "$1" >/dev/null 2>&1 || true
  else info "open $1 in your browser"; fi
}

main "$@"
