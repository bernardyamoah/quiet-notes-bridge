#!/bin/bash
# Installs the Apple Notes to Quiet copy as a background job for this user.
#   install.sh               install or update
#   install.sh --uninstall   remove the job and the program, keep its records
set -euo pipefail

LABEL="io.github.bernardyamoah.quiet-notes-bridge"
DATA="$HOME/Library/Application Support/quiet-notes-bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/quiet-notes-bridge.log"
HERE="$(cd "$(dirname "$0")" && pwd)"
PYTHON=/usr/bin/python3
SHORTCUT="Quiet Bridge Files"

stop_job() {
  launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
}

[[ "$(uname)" == "Darwin" ]] || { echo "This runs on macOS only." >&2; exit 1; }
[[ "$EUID" -ne 0 ]] || { echo "Run this as yourself, without sudo." >&2; exit 1; }

case "${1:-}" in
  "") ;;
  --uninstall)
    stop_job
    rm -f "$PLIST" "$DATA/bridge.py" "$DATA/notes.js" "$DATA/lock" "$DATA/$SHORTCUT.shortcut"
    echo "Removed the background job and its program files."
    echo "Kept, so a later install does not copy every note twice:"
    echo "  $DATA"
    echo "It holds the titles of your notes. Delete that folder to remove everything."
    echo "The shortcut \"$SHORTCUT\" is still in the Shortcuts app; you can delete it there."
    echo "Your documents in Quiet, your notes and $LOG are untouched."
    exit 0
    ;;
  *) echo "usage: install.sh [--uninstall]" >&2; exit 2 ;;
esac

# Without the developer tools /usr/bin/python3 only opens an install window.
if ! xcode-select -p >/dev/null 2>&1; then
  echo "Python is missing. Run: xcode-select --install   Then run this again." >&2
  exit 1
fi

if [[ ! -x "$HOME/.local/bin/quiet" &&
      ! -x "$HOME/Applications/Quiet.app/Contents/MacOS/quiet" &&
      ! -x "/Applications/Quiet.app/Contents/MacOS/quiet" ]]; then
  echo "Quiet is not installed. Get it from https://quiet.md, open it once, then run this again." >&2
  exit 1
fi

mkdir -p "$DATA" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
chmod 700 "$DATA"
install -m 755 "$HERE/bridge.py" "$DATA/bridge.py"
install -m 644 "$HERE/notes.js" "$DATA/notes.js"

echo
echo "macOS will ask for permission, possibly twice: now for this terminal, and in a"
echo "minute for the background job (python3 or osascript). Allow both. The job asks to"
echo "control Notes, and to open the Documents folder if your Quiet library is there."
echo
first=yes
[[ ! -e "$PLIST" && ! -e "$DATA/state.json" ]] || first=""
if listed="$(osascript -l JavaScript "$DATA/notes.js" list)"; then
  if [[ "$listed" == '{"folder":false}' ]]; then
    if osascript -e 'tell application "Notes" to make new folder with properties {name:"Quiet"}' >/dev/null; then
      echo "Made the folder \"Quiet\" in Notes."
    else
      echo "Could not make the folder \"Quiet\" in Notes. Make it there yourself." >&2
    fi
  elif [[ -n "$first" ]]; then
    # Quiet syncs to its cloud, so this cannot be taken back: ask.
    count="$(printf '%s' "$listed" | "$PYTHON" -I -c 'import json, sys; d = json.load(sys.stdin); print(len(d["notes"]) + d["failed"])')"
    if [[ "$count" != 0 ]]; then
      echo "Notes already has a folder named \"Quiet\", with this many notes: $count"
      echo "They will be copied into Quiet, which syncs them to its own cloud."
      printf 'Copy them? [y/N] '
      IFS= read -r answer || answer=""
      if [[ "$answer" != [yY]* ]]; then
        echo "Nothing was copied. Rename that folder in Notes, or move notes out of it, then run this again."
        exit 1
      fi
    fi
  fi
elif [[ -n "$first" ]]; then
  echo "Could not read Notes, so nothing was installed. Allow it in System Settings, Privacy &" >&2
  echo "Security, Automation, then run this again." >&2
  exit 1
else
  echo "Could not read Notes. Allow it in System Settings, Privacy & Security, Automation," >&2
  echo "and make sure Notes has a folder named \"Quiet\". Updating the job anyway." >&2
fi

# Notes hides PDFs from scripts; this shortcut hands them over.
if shortcuts list 2>/dev/null | grep -Fx "$SHORTCUT" >/dev/null; then
  rm -f "$DATA/$SHORTCUT.shortcut"
elif "$PYTHON" "$HERE/build-shortcut.py" "$DATA" && open "$DATA/$SHORTCUT.shortcut"; then
  echo "The Shortcuts app opens with \"$SHORTCUT\", which copies the PDFs in your notes."
  echo "Click Add Shortcut. When macOS later asks whether it may use your notes and files,"
  echo "click Always Allow."
else
  echo "Could not make the shortcut \"$SHORTCUT\": PDFs are mentioned, not copied." >&2
  echo "Everything else works. Run install.sh again to retry." >&2
fi

"$PYTHON" -I - "$PLIST" "$LABEL" "$DATA/bridge.py" "$LOG" <<'PY'
import plistlib, sys
path, label, program, log = sys.argv[1:]
with open(path, "wb") as file:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": ["/usr/bin/python3", program, "run"],
        "StartInterval": 60,
        "RunAtLoad": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, file)
PY

# Only now, so that nothing above can leave an older job unloaded.
stop_job
# bootout finishes a moment after it returns, and bootstrap fails until then.
for attempt in 1 2 3 4 5; do
  launchctl bootstrap "gui/$UID" "$PLIST" 2>/dev/null && break
  if [[ "$attempt" == 5 ]]; then
    echo "macOS did not accept the background job. Run this again." >&2
    exit 1
  fi
  sleep 1
done

echo "Installed. Notes in the folder \"Quiet\" are copied into Quiet every minute."
echo "Last run:  $PYTHON \"$DATA/bridge.py\" status"
echo "Log:       $LOG"
