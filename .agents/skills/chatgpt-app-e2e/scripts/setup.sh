#!/usr/bin/env bash
# One-time provisioning of the ChatGPT desktop app (official Linux .deb) for e2e testing.
# Idempotent: skips the download/install when the app is already installed.
#   - the .deb comes from OpenAI's own package host (persistent.oaistatic.com)
#   - CHATGPT_INSTALL=extract (default): `dpkg-deb -x` into $E2E_HOME/app. No root,
#     no postinst, no apt repo added. Needs the app's runtime libraries present
#     already (the cloud image has them; setup.sh checks with ldd).
#   - CHATGPT_INSTALL=apt: system-wide install, which pulls the libraries in as
#     Depends (CI runners). Its postinst also adds OpenAI's signed apt repo, and a
#     fresh sandbox needs `apt-get update` first or apt reports "held broken packages"
#   - no ChatGPT login: configure_chatgpt.sh (run by up.sh) points the app's Codex
#     agent at OpenRouter
#
# PRECONDITION: persistent.oaistatic.com and openrouter.ai reachable (preflighted below).
set -euo pipefail
source "$(dirname "$0")/lib.sh"
# Deliberately unpinned: `latest` is the point of this tier. It exists to catch the
# real ChatGPT host changing under our apps, so a pinned build would hide exactly
# the breakage it should report. To hold a known-good build while bisecting, keep
# its install (reused below unless FORCE_REINSTALL=1) or point CHATGPT_DEB_URL at
# an HTTPS mirror of that .deb, instead of pinning here. The preflight still checks
# CHATGPT_DEB_URL first, so if the default URL is down, only the mirror works.
: "${CHATGPT_DEB_URL:=https://persistent.oaistatic.com/codex-app-prod/linux/deb/latest/chatgpt_amd64.deb}"
SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"

log "E2E_HOME=$E2E_HOME"
for t in xvfb-run node python3 curl uv; do
  command -v "$t" >/dev/null || { log "FATAL missing tool: $t"; exit 1; }
done

# Preflight the two hosts the run needs, so a network-policy gap fails here, loudly.
for u in "$CHATGPT_DEB_URL" https://openrouter.ai/api/v1/models; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 -I "$u" 2>/dev/null || true)
  case "$code" in 2*|3*|405) ;; *) log "FATAL $u -> HTTP $code (add its host to the network allowlist)"; exit 1;; esac
done

deb="$E2E_HOME/chatgpt_amd64.deb"
if [ -x "$CHATGPT_BIN" ] && [ "${FORCE_REINSTALL:-0}" != 1 ]; then
  log "ChatGPT app present at $CHATGPT_DIR (FORCE_REINSTALL=1 to refresh)"
else
  log "downloading $CHATGPT_DEB_URL (~500 MB)"
  curl -fsSL --retry 3 --max-time 900 -o "$deb" "$CHATGPT_DEB_URL"
  dpkg-deb -f "$deb" Package | grep -qx chatgpt || { log "FATAL $deb is not the chatgpt package"; exit 1; }
  if [ "$CHATGPT_INSTALL" = apt ]; then
    $SUDO apt-get update -qq
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$deb" >"$E2E_HOME/apt_install.log" 2>&1 \
      || { log "FATAL apt install"; tail -8 "$E2E_HOME/apt_install.log"; exit 1; }
    # Codex sandboxes its shell tool with bubblewrap (it falls back to a bundled one).
    command -v bwrap >/dev/null || $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq bubblewrap || true
  else
    rm -rf "$E2E_HOME/app" && mkdir -p "$E2E_HOME/app" && dpkg-deb -x "$deb" "$E2E_HOME/app"
  fi
  log "installed ChatGPT $(dpkg-deb -f "$deb" Version) at $CHATGPT_DIR"
fi
# ldd on a missing file prints nothing to grep, which would read as "no missing
# libraries": check the binary exists first.
[ -f "$CHATGPT_BIN" ] && [ -x "$CHATGPT_BIN" ] || { log "FATAL ChatGPT binary missing at $CHATGPT_BIN - the package layout changed"; exit 1; }
missing="$(ldd "$CHATGPT_BIN" 2>/dev/null | grep 'not found' || true)"
[ -z "$missing" ] || { log "FATAL missing runtime libraries (use CHATGPT_INSTALL=apt):"; echo "$missing"; exit 1; }
[ -x "$CODEX_BIN" ] || { log "FATAL bundled codex missing at $CODEX_BIN - the package layout changed"; exit 1; }
log "codex: $("$CODEX_BIN" --version)"
# ws: the WebSocket server behind cdp_webview_proxy.mjs (Node has no built-in one)
[ -f "$WS_MODULE" ] || npm install --prefix "$E2E_HOME" --no-save --silent ws@8 \
  || { log "FATAL npm install ws"; exit 1; }
log "SETUP DONE - next: bash up.sh"
