---
name: chatgpt-app-e2e
description: Drive the real ChatGPT desktop app (Linux) as an MCP client, on GPT Luna via OpenRouter with no ChatGPT login, to end-to-end test DaySurface's MCP Apps - asserting the ui:// iframe renders and round-trips in a real host.
---

# ChatGPT-app end-to-end testing of the MCP Apps

Stands up the **official ChatGPT desktop app** (Linux .deb), whose built-in Codex
agent runs on **GPT Luna through OpenRouter** (`OPENROUTER_API_KEY`, no ChatGPT
login), with **DaySurface's `/mcp` mount** wired in as a streamable-HTTP MCP server.
A short, human prompt is typed into the real GUI; Playwright drives it over CDP and
decides PASS/FAIL from two records the model cannot fake: the **rendered iframe
DOM** and the **tool calls in the Codex session rollout** the turn wrote.

This closes the L4 "rendered iframe in a real host" gap from issue #37 - the layer
`tests/test_mcp_e2e.py` (wire) and the per-app vitest (component) deliberately
don't cover. It's ported from Edison-Watch's `chatgpt-app-e2e` harness, which
replaced its Goose-GUI one; this repo's tier followed.

```
  scenario JSON ──short human prompt──► ChatGPT app (Codex agent, Linux .deb)
                                              │ GPT Luna via openrouter.ai (no login)
                                              ▼
                                       DaySurface /mcp ──► enhancer attaches ui://daysurface/…
                                              │
  Playwright over CDP: types, finds the       ▼
  app iframe, drives `interact`,       sandboxed iframe (Settings / Inbox / Signer app)
  waits for Codex's `task_complete`           │
              assert: iframe DOM (pw_result) + tool calls ($CODEX_HOME/sessions/**.jsonl)
```

## Quickstart

```bash
cd .agents/skills/chatgpt-app-e2e/scripts   # or the symlink under .claude/skills/
export E2E_HOME="$HOME/chatgpt-e2e"         # working dir (default; override freely)
export OPENROUTER_API_KEY=...               # in the cloud env, the proxy can inject it

bash setup.sh                     # ONE TIME: download + extract the ChatGPT .deb (~500 MB; CHATGPT_INSTALL=apt for system-wide)
bash up.sh                        # seed e2e DB + API key; start DaySurface; write the app's Codex config
bash run_test.sh settings_render  # drive the GUI + assert -> PASS/FAIL, screenshot in $E2E_HOME
bash run_all.sh                   # run every scenario, print a summary
bash down.sh                      # stop test services  (down.sh --reset also drops the e2e DB + key)
```

`make test_apps_e2e` runs `up.sh && run_all.sh`. Each `run_test.sh` writes a
screenshot of the real app (with the MCP App rendered) to
`$E2E_HOME/shot_<scenario>.png`; scenarios with an `interact` block also write
`shot_<scenario>_before.png` (pre-click). Set `RECORD_VIDEO_DIR=<dir>` (alias
`VIDEO_DIR`) to film the Xvfb screen to `<dir>/<scenario>.mp4` (ffmpeg `x11grab`;
filming starts at the ready composer, holds 1.5 s on each captured state and
3 s on the result).

## Reporting a run (required)

The whole point of this tier is that a human can *see* the app rendered in a real
host. `run_all.sh`'s `7 passed, 0 failed` does not show that - it shows that a
script agreed with itself. So a run is only reported when the work is laid out in
this shape:

1. **State the run's provenance first**, in one line: the ChatGPT app version
   (`dpkg-query -W chatgpt`), the bundled `codex --version`, and the OpenRouter
   model (`$OPENROUTER_MODEL`). A verdict with no provenance can't be reproduced
   or trusted.
2. **A scenario table**, one row per scenario, in run order, with these columns:
   *Scenario* · *What the GUI is driven to do* · *What proves it* (iframe DOM,
   round-trip log, or both) · *Verdict*. Naming the proof is what separates this
   from a bare PASS - it says which of the two unfakeable records was consulted.
3. **Every screenshot surfaced inline, each with its own label.** Do not print a
   list of file paths and call it a preview - a path the reader has to go open is
   not a preview. Attach or embed the actual images (`$E2E_HOME/shot_<scenario>.png`,
   one per scenario) using whatever mechanism the running agent has for showing
   image files to the user. Each label names the scenario **and the state
   captured**, not just the filename - e.g. `settings_subscribe - after clicking
   "Add endpoint": signing secret rendered`, not `shot_settings_subscribe.png`.
   For scenarios with an `interact` block the label must say the post-interaction
   state, since that is the leg the screenshot is evidence for.
4. **Failures keep more evidence, not less.** A FAIL still gets its screenshot and
   label, plus `mcp_probe.py`'s reason line and the relevant `pw_scenario.mjs` /
   session-rollout excerpt (`python3 mcp_probe.py calls <session>`; the path is
   in `pw_result_<name>.json`). Never summarize a failure as a count.
5. **Report what was skipped.** If a scenario didn't run - stack down, seed
   missing, deliberately excluded - say so explicitly next to the ones that did.
   A table that silently omits a scenario reads as full coverage when it wasn't.

## Where this runs in the suite

Heavy tier - **not** in `make ci` (which stays Node/Electron-free):

- **Local / make:** `make test_apps_e2e` (after the one-time `setup.sh`).
- **Full pytest suite:** `tests/test_apps_e2e.py` is a collectable member, **skipped
  by default**; opt in with `RUN_APPS_E2E=1` (e.g. `RUN_APPS_E2E=1 uv run pytest
  tests/test_apps_e2e.py --no-cov`). It shells out to `up.sh` + `run_all.sh`.
  (`--no-cov` keeps a single-file run from tripping `pytest.ini`'s coverage gate.)
- **CI:** `.github/workflows/apps_e2e.yaml` - `workflow_dispatch` + weekly cron. It
  installs the app via `setup.sh` and runs the guarded pytest entry, with the
  `OPENROUTER_API_KEY` repository secret.

## Preconditions

- Network: `persistent.oaistatic.com` (the .deb) and `openrouter.ai` (the model)
  reachable; `setup.sh` preflights both. Refusals for `chat.openai.com` /
  `ab.chatgpt.com` in a proxy log are the app's own telemetry and harmless.
- `OPENROUTER_API_KEY` set (or proxy-injected); `xvfb-run`, `node`, `uv`,
  Playwright (the repo's, or the cloud image's global install).
- Install mode (`CHATGPT_INSTALL`, read by every script via `lib.sh`): `extract`
  (default) unpacks the .deb into `$E2E_HOME/app` with no root, no postinst and no
  apt repo, and needs the app's runtime libraries already present (`setup.sh`
  checks with `ldd`; the cloud image has them). `apt` installs system-wide and
  pulls them in as Depends - CI uses it.

## How the app runs without a login

`CODEX_HOME` defaults to an isolated `$E2E_HOME/codex-home` (`lib.sh`), so a run
never touches a developer's real `~/.codex`: the app honors `CODEX_HOME` from its
environment (verified: its config edits, state DBs and `sessions/` rollouts all
land there), and `pw_scenario.mjs` launches it with that value. Overriding
`CODEX_HOME` to a home that already holds a config is still safe:
`configure_chatgpt.sh` backs it up once to `config.toml.pre-e2e` (an existing
backup is never overwritten) and `down.sh` moves it back.

`configure_chatgpt.sh` (run by `up.sh`) writes `$CODEX_HOME/config.toml` - the app
and its bundled `codex` share it (the app also appends its own entries, e.g.
`[mcp_servers.node_repl]`): an `openrouter` model provider
(`wire_api = "responses"`), the `daysurface` MCP server at `$MCP_URL` with the
seeded key in an `X-API-KEY` header and tool approvals off, and a one-model
`model_catalog_json`. Read the script for the why of each catalog edit; the two
that bite:

| Without it | What happens |
|---|---|
| the catalog | the picker silently swaps in the app's default model |
| `tool_mode = None` | code mode calls MCP tools through a meta-tool by Codex-internal names, so the tool under test never appears by name |

## How a scenario works

A scenario is JSON in `scripts/scenarios/<name>.json`:

```json
{
  "prompt": "open my daysurface settings",
  "plan": [ { "match": "webhook_settings" } ],
  "app_uri": "ui://daysurface/settings",
  "expect": {
    "tool_called": "webhook_settings",
    "round_trip": true,
    "app_rendered": true,
    "dom_contains": ["Settings", "Gmail"]
  }
}
```

- `prompt` - typed verbatim into the app. Keep it short and low-effort, the way a
  person asks, never a step list - but it must carry anything the tool needs that
  the model can't discover (a thread id, a doc id, a signature position): the
  model, not the scenario, chooses the call and its arguments.
- `plan` - the call the prompt should lead to, with the arguments the fixtures
  expect. Documentation for whoever edits the scenario; nothing replays it. Pick an
  **app-returning** tool: `webhook_settings` → `ui://daysurface/settings` renders
  offline with zero external deps, and `gmail_get_thread` →
  `ui://daysurface/gmail_inbox` renders offline **because the stack sets
  `GMAIL_FAKE_BACKEND=1`** (see below).
- `expect` - checked by `mcp_probe.py`: `tool_called` + `round_trip` (from the
  session rollout, substring-matched, so `webhook_settings` matches however the
  build spells the server-qualified name), optional `result_contains` (strings
  that must all appear in one successful result of `tool_called`, for a headless
  tool whose answer never reaches the iframe) and `app_rendered` +
  `dom_contains` (from the rendered iframe).
- `seed` (optional) - a script in `scripts/` that `run_test.sh` runs before
  driving, for scenarios needing a fixture row the shared seed doesn't create
  (the `pdf_sign_*` scenarios use `seed_pdf_doc.py` for the `e2e-nda-doc` PDF).

### Rendering the Gmail apps offline (`GMAIL_FAKE_BACKEND`)

The `gmail_inbox` app normally needs a linked Google account:
`gmail_get_thread` → `_get_gmail_client()` raises `GmailNotConnectedError`
(`ConnectRequiredError`) with no token row, so the tool errors **before**
`send_app` and the iframe never mounts. To render them offline, `up.sh` starts
the server with `GMAIL_FAKE_BACKEND=1`, which makes `_get_gmail_client` return a
fixture-serving fake (`services/_gmail_fake/backend.py`) instead of hitting
Google - no linked account, OAuth, or network. The fixtures are raw-Gmail-API
shaped, so the *real* service parsing → Pydantic `GmailThread` runs end-to-end;
only the network boundary is faked. The flag is **hard-refused under
`DEV_ENV=prod`** (guard in `services.gmail_svc._maybe_fake_gmail_client`), so it
can never stand in for a real mailbox in production.

**Why the fake also serves the curated inbox:** the `gmail_inbox` app registers
its `ontoolresult` handler in a mount effect, and if the host delivers the thread
result *before* that runs, the app misses it and falls back to a curated-inbox
refresh (`gmail_inbox.refresh` → `gmail_curate_inbox`) after ~800ms. So a
thread-open renders the **reader** when it wins that race and the **curated list**
when it loses. The fake serves both paths from the same fixture thread, and
`gmail_thread_render` asserts on content present in both views, so the scenario is
deterministic instead of ~30% flaky. `gmail_get_thread`'s round-trip is still
proven independently via the tool-call log regardless of which view renders.

**Parameters are checked like the real client.** Each fake method rejects a
keyword its real Gmail method lacks, using the discovery document bundled with
`googleapiclient` (`services/_gmail_fake/params.py`), and raises the same
`TypeError`. Without it the fake's `**kwargs` hid a crash the real client hit.

**Drafts are real, only persistence is faked.** `_Drafts` keeps an in-memory
store keyed by draft id: `create`/`update` parse the base64url RFC 5322 message
the *real* MIME builder produced and re-emit it in `format=full` shape, so the
*real* response parser maps it back. That makes the composer's
create -> save -> reopen -> send loop honest end to end (`gmail_compose_send`),
with only the network boundary faked. The store is module-level, since
`_maybe_fake_gmail_client` builds a client per call and a draft must outlive the
request that created it; it resets when the server restarts.

### Optional: a click → `callServerTool` → re-render step

A scenario may add an `interact` block to drive a real control **inside** the app
iframe after it renders, exercising a **user-initiated** server round-trip (the
`settings_subscribe` fixture does this - clicks "Add endpoint" → `settings.subscribe`):

```json
"expect": { "...": "...", "interaction_rendered": true },
"interact": {
  "fill":  { "selector": "input[type=url]", "value": "https://webhook.example.com/e2e" },
  "check": { "selector": "input[type=checkbox]" },
  "click": { "text": "Add endpoint" },
  "expect_dom_contains": ["Signing secret", "webhook.example.com"]
}
```

`fill` and `check` are both optional and are applied together before the click
(`pdf_sign_ceremony` uses both - a typed name plus a consent box). Each takes one
spec or a list of them (`pdf_sign_witness` fills a name and an address and ticks
two boxes). `click` takes either a `"selector"` or a `"text"` substring.

For a flow with several screens, `interact.before` is a list of earlier legs, run
in order before the main one. Each has its own `fill` / `check` / `click` and must
re-render its own `expect_dom_contains` before the next leg starts; the screen it
produced is saved as `shot_<name>_leg<N>.png`, and `before_legs` in
`pw_result_<name>.json` records what each matched. Each leg re-reads its inputs
just before its click and re-applies them if a remount dropped them
(`before_click` / `reapplied` per leg, reported as DEGRADED like the main
leg's). `pdf_sign_witness` uses one
leg for the director, then the main leg is the witness on the same screen.

The iframe's `callServerTool` goes **app → host → `/mcp` directly, bypassing the
model**, so this round-trip need not appear in the session rollout - the re-rendered
DOM (`expect_dom_contains`, here the returned signing secret) is the only proof,
and only the server's real response can produce it. For post-interaction DOM that
plain text can't see, `interact` also accepts `"expect_selectors": ["css", ...]` -
CSS selectors that must each match at least one element (e.g.
`img[src^="data:image/png;base64,"]` to prove a fetched image's data URI was
written into the iframe DOM - presence, not paint). `interaction_rendered: true`
makes `mcp_probe.py` require it, and `pw_scenario.mjs` fails the drive if the
post-click DOM never matches. This needs the "Add endpoint" control, which renders
only when `push_available` is true - `up.sh` sets `GMAIL_PUBSUB_TOPIC` to ungate it
(no Pub/Sub is ever contacted).

#### Why the inputs are verified rather than trusted

Playwright's `fill` types through CDP into the *focused* element and never reads
the value back. Inside a sandboxed cross-origin iframe that can silently miss, so
a React-controlled input keeps its empty `value` - and these apps gate their
submit control on that state: `Settings.tsx` on `busy || !url.trim()`,
`Signer.tsx` on the typed name **and** the consent box **and** the phase. A gated
button absorbs both click paths without raising: the plain click fails its
enabled-actionability check, and a *forced* click dispatches nothing, because
browsers don't fire `click` on a disabled element. The leg fails as "interaction
did not re-render" and reads like a server problem (issue #28).

So `applyInputs` sets `fill` and `check` **together** and proves each landed,
falling back to the native value setter plus a bubbling `input` event - what
React's synthetic `onChange` listens for, and what its instance-level value shim
can't suppress. It runs again immediately before the click if a re-read shows the
state was lost (a host-triggered remount resets it), repairing every input rather
than just the text one - re-applying the name alone would leave `pdf_signer`'s
consent box unticked and the button still shut.

`inputs`, `click_enabled` and `click_landed` land in `pw_result_<name>.json` and
on `mcp_probe.py`'s always-printed summary line. `before_click` records what was
**observed**, before any repair, which is what makes these failure modes
distinguishable at all. `click_enabled` and `click_landed` are deliberately
separate, and the implication runs one way only: **enabled does not imply
landed.** An enabled control can still be missed - a detached node, unstable
coordinates, an overlay swallowing the hit - and `force` skips the hit-target
check, so Playwright reports a forced click as *sent* regardless. So
`click_landed` isn't inferred from the driver at all: a capture-phase listener
inside the iframe reports whether the event actually reached the target. Only
that means the app was asked to do something, and `mcp_probe.py` **fails** a
scenario whose expected DOM matched while `click_landed` is `false` - otherwise
text that was already on screen would grade as a round-trip.

| `inputs.after` | `inputs.before_click` | `click_enabled` / `click_landed` | Read it as |
| --- | --- | --- | --- |
| throws `inputs did not take` | - | `null` / `null` | the value never reached the app - driver-side plumbing |
| set | not satisfied (`reapplied: true`) | - | the app remounted between apply and click and reset its state |
| set | set | `false` / `false` | the control is gated on something else (a `busy` flag, a phase) |
| set | set | `true` / `false` | the control was fine but the click never arrived - overlay, or a stale hit target |
| set | set | `true` / `true` | input and click were fine - the round-trip or the re-render is the real failure |
| set | set | `true` / `null` | delivery undetermined: the click swapped the iframe, taking the acknowledgement with it. The **only** state that doesn't fail the leg - an unresolvable click target reads `false`, not `null` |
| any | any | `null` / `null` | the click step was never reached; check the `interaction ERROR` line |

**A repaired PASS is not a clean PASS.** `via: "native-setter"` or
`reapplied: true` means the harness drove the app harder than a user could - if
the control is genuinely undriveable, or the app really does drop typed input on
remount, that is a bug a real user hits. `mcp_probe.py` prints a `DEGRADED:` line
next to the PASS for exactly this reason; carry it into the run report rather than
reporting a bare pass.

The frame handle is re-resolved before each step (`liveFrame`), because the host
recreates the app iframe on message-list re-renders and auto-resizes. It matches
on the iframe **URL** captured at discovery, not on `expect.dom_contains`:
`findAppFrame`'s text heuristic is only valid for the initial discovery, since an
`interact` leg exists precisely to change that text (a signed document no longer
says "Awaiting your signature"), so a text-based re-resolve would fail exactly
when it is needed. It throws rather than returning a detached handle - every DOM
read is `.catch()`-guarded, so a dead handle would degrade into a silent "did not
re-render" and get blamed on the server.

## Why a PASS can't be faked

The model only writes a reply; the verdict is computed by `mcp_probe.py` from two
records it doesn't control:
- **the rendered iframe** - `pw_scenario.mjs` locates the app iframe among the
  real app's frames and asserts its text. The iframe only exists if the server
  returned the app resource and the host fetched + mounted it - a full round-trip.
- **the session rollout** - the MCP calls the app's Codex agent actually issued to
  `/mcp` and the results the server returned, as Codex logged them.

Two gates stop a no-op run from passing on stale data:
- **Drive must render.** `pw_scenario.mjs` exits non-zero unless the app iframe
  rendered with the expected DOM; `run_test.sh` checks it (`PIPESTATUS[0]`).
- **Records must be new.** `run_test.sh` deletes the scenario's old
  `pw_result_<name>.json` before driving, and `pw_scenario.mjs` snapshots the
  session files before sending the prompt and records only the one this turn
  created; `mcp_probe.py` FAILs when there is none.

## A real model can take another path

GPT Luna decides the calls, so a run can fail without a DaySurface bug: it may
search the inbox before opening the thread, ask a clarifying question instead of
acting, or pass different arguments than `plan` lists. Read the rollout
(`python3 mcp_probe.py calls <session>`) before filing a failure as a server or
app bug. If the model keeps missing, put the missing fact in the prompt rather
than turning the prompt into instructions.

Two facts the prompts carry for that reason. They **name the server** ("in
daysurface", "my daysurface settings"): the app also has its own settings, a browser
tool (`js`) and computer use, and a bare "open my settings" goes to those. And
the PDF prompts say the document is **already open**: given only a doc ID, the
model went looking for the PDF in Gmail instead of calling
`pdf_request_signature`.

## Does the host render MCP Apps?

Yes, given two things this harness now provides:

1. **Network.** The app loads its feature gates from Statsig at
   `ab.chatgpt.com`, and hosts each MCP server's app frame on its own
   `mcp-registration-<hash>.web-sandbox.oaiusercontent.com` subdomain. In the
   Claude Code cloud sandbox both are refused until the environment allows
   `ab.chatgpt.com` and `*.web-sandbox.oaiusercontent.com` (wildcard: the
   subdomain differs per server). Without them the tool call works but the
   tool row only shows the JSON result, and the app log has
   `mcp_app_sandbox.guest_load_failed ... ERR_TUNNEL_CONNECTION_FAILED`.
2. **A way in.** The app does not put the MCP App in an `<iframe>` of its
   window: it renders it in an Electron `<webview>` guest, which CDP reports as
   target type `webview`. Playwright only wraps `page` targets, and Chromium's
   auto-attach skips webview guests, so `page.frames()` never contains the app.
   `pw_scenario.mjs` therefore connects through `cdp_webview_proxy.mjs`, which
   discovers webview targets, attaches to them, and relabels them as pages. The
   app's frame (an `about:blank` child of the skybridge page) is then found and
   driven like any other. The proxy needs `ws` (`setup.sh` installs it into
   `$E2E_HOME`; `WS_MODULE` overrides the path); `CDP_PROXY_LOG=<file>` logs its
   `Target.*` traffic.

If a scenario fails with `app iframe NOT found`, grep the app log
(`shot_<name>.png.app.log`) for `mcp_app_sandbox.`: `widget_frame_committed`
means the host rendered and the driver missed it; `guest_load_failed` means a
host was blocked; no `mcp_app_sandbox` lines at all, with the tool call in the
rollout, means the host never tried (check the tool returned `_meta.ui`).

Each drive saves two screenshots: `shot_<name>.png` (the app itself) and
`shot_<name>.host.png` (the whole ChatGPT window, app inline in the chat).
Host-window shots (`.host.png`, `.final.png`, failure shots) are grabbed from the
whole X display with ffmpeg, like the video, so ffmpeg must be installed. Only
when there is no `DISPLAY` or ffmpeg fails does the driver fall back to
Playwright's `page.screenshot()` over CDP, and it logs that it did. Do not make
the CDP capture the primary grab again: it re-composites the MCP App `<webview>` at the
host's width and shows the app clipped at its slot when the real screen does not.
For the same reason the driver sets no emulated viewport on the host window.

## Sandbox gotchas already handled (do not re-discover)

| Symptom | Cause → handled by |
|---|---|
| `apt install ./chatgpt_amd64.deb` "held broken packages" | stale apt lists → `setup.sh` runs `apt-get update` first |
| Playwright `_electron.launch` times out | this build ignores Playwright's Electron hooks → app started with `--remote-debugging-port`, Playwright `connectOverCDP` |
| first launch in a fresh `CODEX_HOME` shows "Which best describes your work?" | onboarding (state lives in `CODEX_HOME`) → driver picks a role + Continue, then "Go to ChatGPT" / Skip until the composer appears |
| "model picker does not show GPT Luna" though the shot shows it | the label paints after the composer, and the first text match is a hidden copy → driver waits on the first *visible* match |
| app won't start: missing shared libraries | extract mode skips the .deb's Depends → `setup.sh` checks `ldd`; use `CHATGPT_INSTALL=apt` |
| needs a display | `xvfb-run` per test; `--no-sandbox --disable-gpu` |
| model shell call panics "bubblewrap is unavailable" | Codex sandboxes its shell with `bwrap` → `setup.sh` installs `bubblewrap` |
| every launch after the first: "no CDP endpoint" | single-instance app; a leftover helper holds the profile lock → driver kills its own app (the harness's `--user-data-dir`, `$CHATGPT_PROFILE`) before and after each drive |
| `/mcp` 401 | the server entry must send the seeded `X-API-KEY` header (`configure_chatgpt.sh`) |
| app iframe not found though the app log shows `widget_frame_committed` | the app is in a `<webview>`, invisible to Playwright → driver connects through `cdp_webview_proxy.mjs` |
| app iframe not found | assert only on an **app-returning** tool; the Settings app renders offline |
| a script hangs | all waits are bounded (`curl --retry`, `TURN_TIMEOUT_MS`, `timeout 300`) |

## Files

| File | Role |
|---|---|
| `lib.sh` | paths/ports (`E2E_HOME`, `CHATGPT_BIN`, `CODEX_BIN`, `CODEX_HOME` (default `$E2E_HOME/codex-home`), `CDP_PORT`) + bounded-wait/`setsid` helpers |
| `setup.sh` | one-time provisioning: download + extract (or apt-install) the official .deb |
| `seed.py` | create the e2e SQLite schema + one API key; prints the raw key |
| `up.sh` / `down.sh` | idempotent stack bring-up / teardown |
| `configure_chatgpt.sh` | `$CODEX_HOME/config.toml` + model catalog (OpenRouter, GPT Luna, the `daysurface` server at `/mcp`) |
| `pw_scenario.mjs` | the GUI driver (CDP, types the prompt, rendered-iframe DOM assertion, `interact`, `task_complete` wait) |
| `cdp_webview_proxy.mjs` | CDP proxy that exposes the app's `<webview>` guest to Playwright as a page |
| `mcp_probe.py` | assertion oracle - rendered iframe (`pw_result`) + tool calls (session rollout) |
| `run_test.sh` / `run_all.sh` | drive + assert one / all scenarios |
| `scenarios/settings_render.json` | the model opens the Settings app; assert it renders |
| `scenarios/settings_subscribe.json` | click "Add endpoint" → `settings.subscribe` → assert the re-render |
| `scenarios/gmail_thread_render.json` | the model opens a thread via `gmail_get_thread`; assert the gmail_inbox reader iframe renders (needs `GMAIL_FAKE_BACKEND`) |
| `scenarios/gmail_quote_fold.json` | a reply in modern Gmail markup (`gmail_quote gmail_quote_container`) renders with its quoted history folded behind `•••`; clicking it reveals the earlier message and flips the toggle to "Hide quoted text" (client-side re-render, fixture thread `t-1002`) |
| `scenarios/gmail_compose_send.json` | `gmail_reply_to_thread` opens the InlineComposer on the draft, then clicks Send in the iframe and asserts the terminal "Message sent" panel |
| `scenarios/gmail_remote_images.json` | remote-image pipeline - assert the blocked-by-default "Show images" banner, click it, assert the `gmail_inbox.fetch_image` round-trip re-renders as "Retry" (fixture URL is `.invalid`, so the SSRF guard rejects it deterministically) |
| `scenarios/pdf_open_gmail_attachment.json` | the model opens thread `t-1003`, calls `pdf_open` on the reply's PDF and requests a signature; assert the `pdf_signer` app renders `referral-agreement.pdf`. The fake re-mints that attachment's id on every fetch, as Gmail does, so a resolver that string-matches the id fails here |
| `scenarios/gmail_remove_attachment.json` | the model drafts an email with `notes.txt` attached via `gmail_compose`; clicking the chip's × calls `gmail_composer.remove_attachment` → assert "Saved at". The fake re-mints every draft attachment id on each read, as Gmail does, so a remove that string-matches the id fails here |
| `scenarios/gmail_list_drafts.json` | the model drafts an email via `gmail_compose` (composer iframe renders), then calls the headless `gmail_list_drafts`; `round_trip` grades the list call, so an `isError` result fails, and `result_contains` requires the listed draft. The fake rejects any parameter the real Gmail method lacks (`services/_gmail_fake/params.py`), which is what makes the old `metadataHeaders` crash visible here. `shot_<name>.final.png` captures the finished chat |
| `scenarios/pdf_sign_render.json` | `pdf_request_signature` → assert the `pdf_signer` app renders the awaiting-signature state |
| `scenarios/pdf_sign_ceremony.json` | type the legal name, tick consent, click "Sign document" → assert "Signed by …" plus both rendered page images |
| `scenarios/pdf_sign_witness.json` | director then witness on one screen: the model requests two ordered signers; leg 0 types the director's name and signs, then the witness types name + address, confirms presence and signs -> assert "Signed by" the witness. `shot_<name>_leg0.png` is the witness's turn |
| `scenarios/pdf_sign_cancel.json` | same render, click "Cancel" → assert the ceremony aborts with "Signing cancelled" |
| `seed_pdf_doc.py` | per-scenario seed for the pdf scenarios (the `seed` key); inserts the `e2e-nda-doc` fixture |

Also outside the skill: `tests/test_apps_e2e.py` (guarded pytest entry) and
`.github/workflows/apps_e2e.yaml` (opt-in CI).
