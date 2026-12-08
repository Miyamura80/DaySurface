#!/usr/bin/env bash
# Idempotent bring-up of the persistent e2e stack for DaySurface:
#   DaySurface server (FastAPI + /mcp mount), then the ChatGPT app's Codex config.
# Xvfb + the app are NOT started here - xvfb-run + pw_scenario.mjs own them per test.
# Safe to re-run: only starts what's down; recovers idle-reaped services.
set -u
source "$(dirname "$0")/lib.sh"

# 1) seed the e2e DB + API key (once; key cached in $API_KEY_FILE)
if [ ! -s "$API_KEY_FILE" ]; then
  log "seeding e2e DB + API key (uv run python seed.py)"
  ( cd "$REPO" && DEV_ENV=dev BACKEND_DB_URI="$BACKEND_DB_URI" E2E_USER_ID="$E2E_USER_ID" \
      uv run python "$SCRIPT_DIR/seed.py" ) | tail -1 > "$API_KEY_FILE" \
    || { log "FATAL seed"; rm -f "$API_KEY_FILE"; exit 1; }
  [ -s "$API_KEY_FILE" ] || { log "FATAL: seed produced no key"; exit 1; }
else
  # The DB outlives the key cache: re-apply the fixture rows (idempotent) so a
  # stack seeded by an older harness still has every row the scenarios expect.
  ( cd "$REPO" && DEV_ENV=dev BACKEND_DB_URI="$BACKEND_DB_URI" E2E_USER_ID="$E2E_USER_ID" \
      E2E_SEED_FIXTURES_ONLY=1 uv run python "$SCRIPT_DIR/seed.py" ) >/dev/null \
    || { log "FATAL seed fixtures"; exit 1; }
fi
API_KEY="$(cat "$API_KEY_FILE")"; export API_KEY
log "API key: ${API_KEY:0:12}..."

# 2) DaySurface server (FastAPI + MCPServer /mcp mount). SQLite persists on disk.
# GMAIL_PUBSUB_TOPIC is a real config field (common/global_config.py) - setting it
# flips push_available true so the Settings app renders its "Add endpoint" control,
# which the settings_subscribe scenario clicks. No Pub/Sub is ever contacted (there
# is no connected Gmail account); it only ungates the webhook UI.
# GMAIL_FAKE_BACKEND=1 makes _get_gmail_client serve fixture threads instead of
# hitting Google, so the gmail_thread_render scenario can render the reader iframe
# with no linked account / OAuth / network. Hard-refused under DEV_ENV=prod; here
# DEV_ENV=dev so it's active. No Gmail tool ever reaches Google in this stack.
if ! is_up_http "$SRV_URL/health"; then
  log "DaySurface server down -> starting daysurface-serve"
  start_detached mcp-server \
    "cd $REPO && exec env DEV_ENV=dev BACKEND_DB_URI=$BACKEND_DB_URI SENTRY_DSN= GMAIL_PUBSUB_TOPIC=projects/mcp-e2e/topics/gmail-e2e GMAIL_FAKE_BACKEND=1 uv run daysurface-serve"
  wait_http "$SRV_URL/health" 90 1 && log "server healthy" || { log "FATAL server"; tail -12 "$E2E_HOME/mcp-server.log"; exit 1; }
fi

# 3) point the ChatGPT app's Codex agent at OpenRouter (GPT Luna) + the /mcp mount
bash "$SCRIPT_DIR/configure_chatgpt.sh" || { log "FATAL configure_chatgpt"; exit 1; }

log "STACK READY"
printf 'server:%s mcp:%s\n' \
  "$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 $SRV_URL/health)" \
  "$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 $MCP_URL)"
