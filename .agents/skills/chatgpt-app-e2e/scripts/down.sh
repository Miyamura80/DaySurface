#!/usr/bin/env bash
# Teardown. Default: stop ephemeral test services, leaving the seeded DB + API
# key on disk for fast re-runs. --reset also drops the e2e DB + cached key.
#   down.sh            # stop the server, the ChatGPT app and xvfb
#   down.sh --reset    # also delete the e2e SQLite DB + cached API key
set -u
source "$(dirname "$0")/lib.sh"
# Only what this harness started (see harness_pids): a developer's own ChatGPT app,
# Xvfb or dev server on the same machine is left alone.
pids="$(harness_pids)"
[ -n "$pids" ] && kill -9 $pids 2>/dev/null
log "stopped test services (server/ChatGPT app/xvfb)"
# Only set when CODEX_HOME was overridden to a home that already held a config
# (configure_chatgpt.sh backs it up once); the default isolated home never has one.
if [ -e "$CODEX_HOME/config.toml.pre-e2e" ]; then
  mv -f "$CODEX_HOME/config.toml.pre-e2e" "$CODEX_HOME/config.toml"
  log "restored $CODEX_HOME/config.toml from its pre-e2e backup"
fi
if [ "${1:-}" = "--reset" ]; then
  rm -f "$E2E_DB" "$API_KEY_FILE"
  log "reset: dropped e2e DB + cached API key (re-run up.sh to reseed + reconfigure)"
fi
echo "teardown complete"
