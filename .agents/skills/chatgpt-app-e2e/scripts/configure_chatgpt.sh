#!/usr/bin/env bash
# Write $CODEX_HOME/config.toml (+ a one-model catalog) so the ChatGPT desktop app
# runs its Codex agent on GPT Luna through OpenRouter - no ChatGPT login - with
# DaySurface's /mcp mount (the system under test) wired in as the `daysurface`
# streamable-HTTP MCP server, authenticating with the seeded API key.
#
#   OPENROUTER_API_KEY=... configure_chatgpt.sh      (up.sh runs it)
#
# Why the catalog: the app's model picker only offers models from its catalog and
# silently swaps in its default for an unknown `model`. The catalog is the app's
# own GPT-6-Luna entry from the codex binary, renamed to the OpenRouter alias,
# minus the OpenAI-only transport bits (websockets, priority tier).
set -euo pipefail
source "$(dirname "$0")/lib.sh"
: "${OPENROUTER_MODEL:=~openai/gpt-luna-latest}"
API_KEY="${API_KEY:-$(cat "$API_KEY_FILE" 2>/dev/null || true)}"
[ -n "$API_KEY" ] || { echo "FATAL: no API key (run up.sh first to seed one)"; exit 1; }
[ -n "${OPENROUTER_API_KEY:-}" ] || { echo "FATAL: OPENROUTER_API_KEY is not set"; exit 2; }
[ -x "$CODEX_BIN" ] || { echo "FATAL: $CODEX_BIN missing - run setup.sh"; exit 2; }
mkdir -p "$CODEX_HOME"
catalog="$CODEX_HOME/openrouter_models.json"

python3 - "$CODEX_BIN" "$catalog" "$OPENROUTER_MODEL" <<'PY'
import json, sys
binary, out, slug = sys.argv[1:4]
blob = open(binary, "rb").read()
start = blob.rfind(b"{", 0, blob.rfind(b'"models": [', 0, blob.find(b'"shell_type"')))
models = json.JSONDecoder().raw_decode(blob[start:start + 20_000_000].decode("utf8", "replace"))[0]["models"]
luna = next(m for m in models if m["slug"] == "gpt-6-luna")
luna.update(slug=slug, display_name="GPT Luna (OpenRouter)", description="GPT Luna via OpenRouter",
            prefer_websockets=False, use_responses_lite=False, default_service_tier=None,
            service_tiers=[], additional_speed_tiers=[], priority=1, default_reasoning_level="low",
            tool_mode=None)  # direct MCP calls; code mode routes them through a meta-tool by Codex-internal names
luna.pop("available_in_plans", None)
json.dump({"models": [luna]}, open(out, "w"), indent=1)
PY
[ -s "$catalog" ] || { echo "FATAL: could not build the model catalog from $CODEX_BIN"; exit 1; }

# CODEX_HOME defaults to the isolated $E2E_HOME/codex-home (lib.sh). If it was
# overridden to a home holding a config this script did not write (e.g. a real
# ~/.codex), keep a one-time backup first; an existing backup is never overwritten.
cfg="$CODEX_HOME/config.toml"
marker="# written by chatgpt-app-e2e configure_chatgpt.sh"
if [ -s "$cfg" ] && ! head -1 "$cfg" | grep -qF "$marker" && [ ! -e "$cfg.pre-e2e" ]; then
  # copy then rename, so a failed copy never leaves a partial backup that a retry
  # would skip and down.sh would restore
  bak_tmp="$(mktemp "$cfg.pre-e2e.XXXXXX")" \
    && cp -p "$cfg" "$bak_tmp" && mv "$bak_tmp" "$cfg.pre-e2e" \
    || { rm -f "${bak_tmp:-}"; echo "FATAL: could not back up $cfg - not overwriting it"; exit 1; }
  echo "backed up existing $cfg -> $cfg.pre-e2e"
fi

# The API key goes in a header the /mcp mount checks (X-API-KEY), not in the URL.
# The file holds the key, so it must never be readable by others, not even for a
# moment: write a fresh 0600 file (umask 077 + mktemp) and rename it over the old
# config. Writing into an existing config in place would keep that file's mode.
umask 077
tmp_cfg="$(mktemp "$cfg.XXXXXX")"
trap 'rm -f "$tmp_cfg"' EXIT
cat > "$tmp_cfg" <<TOML
$marker
model_provider = "openrouter"
model = "$OPENROUTER_MODEL"
model_catalog_json = "$catalog"
approval_policy = "never"

# MCP Apps rendering is behind a Codex feature flag (\`codex features list\`:
# enable_mcp_apps, "under development", off by default). Without it the app logs
# the tool's ui:// resource in the rollout but shows the result as plain text.
[features]
enable_mcp_apps = true

[model_providers.openrouter]
name = "OpenRouter"
base_url = "https://openrouter.ai/api/v1"
env_key = "OPENROUTER_API_KEY"
wire_api = "responses"

[mcp_servers.daysurface]
url = "$MCP_URL"
http_headers = { "X-API-KEY" = "$API_KEY" }
default_tools_approval_mode = "approve"
tool_timeout_sec = 300
TOML
chmod 600 "$tmp_cfg"
mv -f "$tmp_cfg" "$cfg"
echo "configured: ChatGPT app -> OpenRouter $OPENROUTER_MODEL; MCP daysurface -> $MCP_URL"
