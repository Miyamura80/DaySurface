#!/usr/bin/env bash
# Shared helpers + paths for the ChatGPT-app e2e harness (DaySurface edition).
# Ported from Edison-Watch's chatgpt-app-e2e skill; adapted to test THIS repo's
# MCP Apps (the ui:// iframe dashboards) rendered inside the real ChatGPT desktop app.
#
# Encodes the hard-won sandbox lessons so callers never re-hit them:
#   - NEVER an unbounded curl (the 1-hour-hang class): every wait is bounded.
#   - Sleep-free HTTP readiness via `curl --retry` (foreground `sleep` is flaky here).
#   - Detached services via `setsid ... & disown` so they survive across tool calls.
#
# Paths are parameterized around two roots so this is portable to any session:
#   SCRIPT_DIR : where these scripts live (the skill's scripts/ dir)
#   E2E_HOME   : working dir for the ephemeral stuff (the .deb, logs, shots, the
#                e2e SQLite DB). Default: $HOME/chatgpt-e2e - override with `export E2E_HOME=...`.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${E2E_HOME:=$HOME/chatgpt-e2e}"
mkdir -p "$E2E_HOME"

# The repo under test (DaySurface). Two levels up from scripts/ is the skill
# dir; the repo root is wherever the skill is checked out. Resolve it robustly.
: "${REPO:=$(cd "$SCRIPT_DIR/../../../.." && pwd)}"

# the ChatGPT desktop app (official .deb, installed by setup.sh) and its bundled Codex.
# The app and `codex` share CODEX_HOME: config.toml (written by configure_chatgpt.sh)
# and sessions/**.jsonl, the per-turn rollout mcp_probe.py reads the tool calls from.
# Isolated under $E2E_HOME by default so a run never touches a developer's real
# ~/.codex (config.toml would be overwritten, and the app appends its own entries).
# The app honors CODEX_HOME from its environment; pw_scenario.mjs launches it with this one.
: "${CHATGPT_INSTALL:=extract}"   # extract: no root, into $E2E_HOME/app | apt: system-wide
if [ -z "${CHATGPT_DIR:-}" ]; then
  if [ "$CHATGPT_INSTALL" = apt ]; then CHATGPT_DIR=/usr/lib/chatgpt
  else CHATGPT_DIR="$E2E_HOME/app/usr/lib/chatgpt"; fi
fi
: "${CHATGPT_BIN:=$CHATGPT_DIR/ChatGPT}"
: "${CODEX_BIN:=$CHATGPT_DIR/resources/codex}"
: "${CODEX_HOME:=$E2E_HOME/codex-home}"
# The app's own profile (--user-data-dir), so a run never shares the single-instance
# lock or state with a developer's real ChatGPT app, and teardown can find its helpers.
: "${CHATGPT_PROFILE:=$E2E_HOME/chatgpt-profile}"
# Every process the harness starts carries E2E_TAG in its environment (children
# inherit it); teardown kills those and nothing else. Not exported: only what the
# harness launches gets it, so this shell and its tools are never matched.
: "${E2E_TAG:=chatgpt-e2e:$E2E_HOME}"
: "${SCENARIO_DIR:=$SCRIPT_DIR/scenarios}"

# e2e SQLite DB for the DaySurface server + the fixed user the API key belongs to
: "${E2E_DB:=$E2E_HOME/daysurface_e2e.db}"
: "${BACKEND_DB_URI:=sqlite:///$E2E_DB}"
: "${E2E_USER_ID:=e2e-user}"
: "${API_KEY_FILE:=$E2E_HOME/api_key.txt}"

# ports / hosts. NB: these leak into `uv run` for the DaySurface server + seed, and
# pydantic-settings is case-insensitive - so an env var named SERVER/HOST/PORT/GMAIL
# would be misread as a config field and crash boot. Keep the SRV_ prefix.
: "${CDP_PORT:=9333}"        # the app's --remote-debugging-port (Playwright attaches here)
: "${SRV_PORT:=8080}"        # DaySurface's FastAPI + /mcp mount (daysurface-serve default)
: "${SRV_URL:=http://127.0.0.1:$SRV_PORT}"
: "${MCP_URL:=$SRV_URL/mcp}"

# Playwright for pw_scenario.mjs: the repo's own install when there is one, else
# the sandbox's global one (the cloud image ships it; `require('playwright')`
# resolves from any directory there).
if [ -z "${PLAYWRIGHT:-}" ]; then
  for cand in "$REPO/node_modules/playwright/index.js" \
              "$(npm root -g 2>/dev/null)/playwright/index.js"; do
    [ -f "$cand" ] && { PLAYWRIGHT="$cand"; break; }
  done
fi
: "${PLAYWRIGHT:=playwright}"
# `ws` for cdp_webview_proxy.mjs (the MCP App lives in a <webview> Playwright
# can't see directly); setup.sh installs it into $E2E_HOME.
: "${WS_MODULE:=$E2E_HOME/node_modules/ws/index.js}"

export SCRIPT_DIR E2E_HOME REPO CHATGPT_INSTALL CHATGPT_DIR CHATGPT_BIN CODEX_BIN CODEX_HOME CHATGPT_PROFILE \
       SCENARIO_DIR E2E_DB BACKEND_DB_URI E2E_USER_ID API_KEY_FILE CDP_PORT \
       SRV_PORT SRV_URL MCP_URL PLAYWRIGHT WS_MODULE

log(){ echo "[$(printf '%(%H:%M:%S)T' -1)] $*"; }

# wait_http URL [tries] [delay] - sleep-free bounded readiness poll (curl does the waiting)
wait_http(){ curl -sf --retry "${2:-40}" --retry-delay "${3:-1}" --retry-connrefused --retry-all-errors --max-time 5 -o /dev/null "$1"; }
# is_up_http URL - single bounded check (up == not 000)
is_up_http(){ [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 "$1" 2>/dev/null)" != "000" ]; }
# start_detached NAME "CMD_STRING" - long-lived service surviving the calling shell.
# Put `exec` before the final binary in CMD (e.g. "cd X && exec foo"); never `exec` a `cd`.
start_detached(){ setsid env E2E_TAG="$E2E_TAG" bash -c "$2" >"$E2E_HOME/${1}.log" 2>&1 & disown; log "started $1 (pid $!)"; }
# harness_pids - PIDs of processes this harness started, and nothing else on the
# machine: those whose environment holds E2E_TAG, plus the ChatGPT app's helpers,
# which Chromium's zygotes start with a cleared environment but which all carry the
# harness's own --user-data-dir. Matched as exact NUL-separated /proc entries, with
# the needle read from a file so grep's own argv never matches itself.
harness_pids(){
  { grep -lzxFf <(printf '%s\n' "E2E_TAG=$E2E_TAG") /proc/[0-9]*/environ
    grep -lzxFf <(printf '%s\n' "--user-data-dir=$CHATGPT_PROFILE") /proc/[0-9]*/cmdline
  } 2>/dev/null | cut -d/ -f3 | sort -un
}
