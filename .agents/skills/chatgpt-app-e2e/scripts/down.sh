#!/usr/bin/env bash
# Teardown. Default: stop ephemeral test services, leaving the seeded DB + API
# key on disk for fast re-runs. --reset also drops the e2e DB + cached key.
#   down.sh            # stop the server, the ChatGPT app and xvfb
#   down.sh --reset    # also delete the e2e SQLite DB + cached API key
set -u
source "$(dirname "$0")/lib.sh"
for p in "$CHATGPT_DIR/" 'xvfb-run' 'Xvfb' 'daysurface-serve'; do
  pkill -9 -f "$p" 2>/dev/null || true
done
log "stopped test services (server/ChatGPT app/xvfb)"
if [ "${1:-}" = "--reset" ]; then
  rm -f "$E2E_DB" "$API_KEY_FILE"
  log "reset: dropped e2e DB + cached API key (re-run up.sh to reseed + reconfigure)"
fi
echo "teardown complete"
