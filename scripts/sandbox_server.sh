#!/usr/bin/env bash
# A throwaway audiobook page (with its Workflows, Merge forms and Filters views) on a spare port,
# over a fresh copy of the real data (metalm operations.md, "Sandbox script"). For trying a page
# change, or a state the real data lacks, without touching the owner's work. It runs this checkout's
# code, so a worktree tests its own branch.
#   scripts/sandbox_server.sh [port] [manuscript the page opens on]      (default 8899 SMSTTD)
#
# What keeps it away from the real thing:
# - the database is a sqlite .backup, and each manuscript's folder path in it is rewritten to the
#   copy. Manuscripts under the home folder are copied (cloned, so quick); the ones on another
#   drive get an empty folder;
# - HOME, the workspace, the config and the shared library (lenses, filters, styles, workflow) all
#   point into the copy;
# - the environment starts empty: no API keys, no Google token, no Google client secret, and no
#   `claude` to find. Nothing done in the page can reach a Doc, spend money or send anything.
# Ctrl-C stops it and deletes the copy.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
port="${1:-8899}"
manuscript="${2:-SMSTTD}"
real_port=8792
case "$port" in ''|*[!0-9]*) echo "usage: $0 [port] [manuscript]" >&2; exit 2;; esac
if [ "$port" -eq "$real_port" ]; then
  echo "declined: $real_port is the real server's port" >&2; exit 1
fi
if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "declined: port $port is in use" >&2; exit 1
fi

python="$(command -v python3)"
real_home="$(cd "$HOME" && pwd -P)"
export PYTHONPATH="$repo/authorlm${PYTHONPATH:+:$PYTHONPATH}"
real_db="$(cd "$repo/authorlm" && "$python" -c 'from authorlm import api; print(api.db_path())')"
[ -f "$real_db" ] || { echo "no database at $real_db" >&2; exit 1; }
real="$(cd "$(dirname "$real_db")" && pwd -P)"

sandbox="$(mktemp -d "${TMPDIR:-/tmp}/authorlm-sandbox.XXXXXX")"
sandbox="$(cd "$sandbox" && pwd -P)"
trap 'rm -rf "$sandbox"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
case "$sandbox/" in "$real"/*) echo "declined: the sandbox is inside $real" >&2; exit 1;; esac

mkdir -p "$sandbox/.authorlm" "$sandbox/manuscripts" "$sandbox/bin"
sqlite3 "$real_db" ".backup '$sandbox/.authorlm/authorlm.db'"
cp -R "$repo/authorlm/library" "$sandbox/library"
: > "$sandbox/empty.env"
grep -vE '^[[:space:]]*(client_secret|claude_binary)[[:space:]]*=' "$repo/authorlm/config.toml" \
  > "$sandbox/config.toml"

"$python" - "$sandbox" "$real_home" <<'PY'
import sqlite3
import subprocess
import sys
from pathlib import Path

sandbox, home = Path(sys.argv[1]), Path(sys.argv[2])
db = sqlite3.connect(sandbox / ".authorlm" / "authorlm.db")
for i, (key, name, path) in enumerate(db.execute("SELECT id, name, path FROM manuscripts").fetchall()):
    source, copy = Path(path), sandbox / "manuscripts" / str(i)
    if source.is_dir() and source.resolve().is_relative_to(home):
        # -c clones on APFS; -L follows links, so no link in the copy leads back to a real file.
        if subprocess.run(["cp", "-RLc", str(source), str(copy)], capture_output=True).returncode:
            subprocess.run(["cp", "-RL", str(source) + "/.", str(copy)], check=True)
    else:
        copy.mkdir()
        print(f"  {name}: left empty (not under the home folder)")
    db.execute("UPDATE manuscripts SET path = ? WHERE id = ?", (str(copy), key))
db.commit()
db.close()
PY

# The page is built with the real HOME (npm's cache), before the environment is emptied.
(cd "$repo/authorlm" && "$python" -c 'from authorlm import web_pages; web_pages.rebuild_if_stale("audiobook")')

# Only the programs the page needs, so `claude` (and its sign-in) is not on PATH.
for tool in ffmpeg ffprobe pandoc; do
  found="$(command -v "$tool" || true)"
  if [ -n "$found" ]; then ln -s "$found" "$sandbox/bin/$tool"; fi
done

echo "sandbox copy: $sandbox"
echo "sandbox page: http://127.0.0.1:$port/ (Ctrl-C stops it and deletes the copy)"
cd "$repo/authorlm"
env -i HOME="$sandbox" PATH="$sandbox/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
  TMPDIR="${TMPDIR:-/tmp}" LANG="${LANG:-en_US.UTF-8}" PYTHONUNBUFFERED=1 \
  PYTHONPATH="$PYTHONPATH" PYTHONUSERBASE="$real_home/.local" \
  AUTHORLM_WORKSPACE="$sandbox" AUTHORLM_ENV="$sandbox/empty.env" \
  AUTHORLM_CONFIG="$sandbox/config.toml" AUTHORLM_SKIP_WEB_BUILD=1 \
  AUTHORLM_LENS_LIBRARY="$sandbox/library/lenses" AUTHORLM_FILTER_LIBRARY="$sandbox/library/filters" \
  AUTHORLM_WORKFLOW_LIBRARY="$sandbox/library/workflow" \
  AUTHORLM_STYLE_DEFAULTS="$sandbox/library/style-defaults.toml" \
  "$python" -m authorlm.cli -m "$manuscript" audio serve --no-open --port "$port" &
server=$!
trap 'kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; rm -rf "$sandbox"' EXIT
wait "$server"
