// Drive one MCP-App e2e scenario through the real ChatGPT desktop app (Linux
// build) via Playwright over CDP, then ASSERT ON THE RENDERED ui:// IFRAME - the
// L4 gap that motivated DaySurface issue #37.
//   node pw_scenario.mjs <scenario.json> <shotPath>
//
// Flow: type the prompt -> the app's Codex agent (GPT Luna via OpenRouter, wired by
// configure_chatgpt.sh) calls an app-returning DaySurface tool -> the server returns
// the CallToolResult with _meta.ui -> the app fetches the ui:// resource and renders
// it in a sandboxed iframe -> we locate that iframe and assert its DOM. The render
// is proof of the full round-trip (server returned the app + the iframe received
// its ontoolresult payload); nothing the model writes can produce the app's DOM.
//
// The app is launched with a CDP debug port and Playwright attaches over CDP:
// Playwright's _electron.launch() times out on this build. The turn is over when
// Codex writes `task_complete` to the session log it creates under
// $CODEX_HOME/sessions - a signal from the app itself, not from the model. That
// session file is also the tool-call record mcp_probe.py grades.
//
// Writes $E2E_HOME/pw_result_<name>.json for the oracle (mcp_probe.py) and a
// screenshot. Exits non-zero on any drive/render failure so run_test.sh aborts
// before grading (a no-op run must FAIL, never fall through to a stale verdict).
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, openSync, readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { startWebviewProxy } from "./cdp_webview_proxy.mjs";

const PW = process.env.PLAYWRIGHT || "playwright";
const pkg = (await import(PW)).default ?? (await import(PW));
const { chromium } = pkg;

const E2E_HOME = process.env.E2E_HOME;
const BIN = process.env.CHATGPT_BIN || "/usr/lib/chatgpt/ChatGPT";
const PORT = process.env.CDP_PORT || "9333";
// The MCP App lives in a <webview> guest Playwright can't see; connect through
// a proxy that relabels it as a page (cdp_webview_proxy.mjs). Needs `ws`.
const WS_MODULE = process.env.WS_MODULE || "ws";
const TURN_TIMEOUT_MS = Number(process.env.TURN_TIMEOUT_MS || 180000);
// Isolated Codex home (lib.sh default), never the developer's ~/.codex. The app is
// launched with it in its env, so its config and rollouts both land here.
const CODEX_HOME = process.env.CODEX_HOME || path.join(E2E_HOME, "codex-home");
const SESSIONS = path.join(CODEX_HOME, "sessions");
const scenarioPath = process.argv[2];
const shot = process.argv[3];
const sc = JSON.parse(readFileSync(scenarioPath, "utf8"));
const name = path.basename(scenarioPath).replace(/\.json$/, "");
const resultPath = path.join(E2E_HOME, `pw_result_${name}.json`);

const expect = sc.expect || {};
const want = expect.dom_contains || [];
const log = (...a) => console.log("[scenario]", ...a);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const interact = sc.interact || null;
// Optional earlier legs, run in order before the main one: each applies its own
// inputs, clicks, and must re-render its own expected text before the next leg
// starts. pdf_sign_witness uses one: the director signs, then the main leg is
// the witness on the same screen.
const beforeLegs = (interact && interact.before) || [];
// `fill` and `check` each take one spec or a list of them.
const asList = (x) => (x ? (Array.isArray(x) ? x : [x]) : []);
const wantI = (interact && interact.expect_dom_contains) || [];
// Optional CSS-selector assertions for post-interaction DOM that plain text
// can't see (e.g. an <img src="data:image/..."> painted after a fetch).
const wantSel = (interact && interact.expect_selectors) || [];
const result = {
  scenario: name, session: null, turn_complete: false, rendered: false, matched: [], missing: want, app_uri: sc.app_uri || null, frames: 0,
  // Second-scenario (click -> callServerTool -> re-render) fields. `interacted` is
  // the proof of a USER-initiated round-trip: the iframe called /mcp through the
  // host (bypassing the model) and the returned data re-rendered into the DOM.
  interacted: interact ? false : null, interact_matched: [], interact_missing: wantI,
  // One entry per `interact.before` leg: what it matched, and whether it clicked.
  before_legs: [],
  interact_sel_matched: [], interact_sel_missing: wantSel,
  // Input-plumbing diagnostics for the interact leg. `after` is what the inputs
  // held once applied; `before_click` is what they held when re-read at click
  // time, recorded BEFORE any repair so a remount stays visible; `reapplied`
  // says whether that repair ran. SKILL.md has the table for reading them.
  inputs: interact && (interact.fill || interact.check)
    ? { via: null, after: null, before_click: null, reapplied: false } : null,
  // Two DIFFERENT facts, kept apart on purpose: `click_enabled` is whether the
  // control was gated, `click_landed` is whether the click actually reached it
  // (observed in-page, not inferred from the driver). Enabled does NOT imply
  // landed - an enabled control can still miss on a detached node, unstable
  // coordinates, or an overlay - and conflating them is how a click that never
  // fired gets read as "input was fine, blame the round-trip".
  // click_enabled null = the click step was never reached; click_landed null =
  // that, or delivery couldn't be determined (the frame was swapped by the click).
  click_enabled: null, click_landed: null,
};
const writeResult = () => writeFileSync(resultPath, JSON.stringify(result, null, 2));

// Every page of every context on the CDP connection. The MCP App iframe can be
// out-of-process; Playwright's Chromium CDP attach still lists it in frames().
let browser = null;
let proxy = null;
const allPages = () => (browser ? browser.contexts().flatMap((c) => c.pages()) : []);

// Codex session rollouts (*.jsonl), newest last. The drive snapshots this set
// before sending the prompt, so only a file THIS turn created is ever graded.
function sessionFiles() {
  const out = [];
  const walk = (d) => {
    if (!existsSync(d)) return;
    for (const e of readdirSync(d, { withFileTypes: true })) {
      const p = path.join(d, e.name);
      if (e.isDirectory()) walk(p);
      else if (e.name.endsWith(".jsonl")) out.push(p);
    }
  };
  walk(SESSIONS);
  return out.sort((x, y) => statSync(x).mtimeMs - statSync(y).mtimeMs);
}
const newSession = (before) => sessionFiles().filter((f) => !before.has(f)).pop() || null;
const turnDone = (f) => readFileSync(f, "utf8").includes('"type":"task_complete"');

// Scan every frame of every app page for the MCP App iframe. It renders in a
// *child* sandboxed iframe, so we skip each page's main frame (the host's own
// chrome, which can also contain words like "Settings") and require ALL expected
// texts - which uniquely identifies the app, not the host UI. Sandboxed
// cross-origin iframes are still readable via Playwright over CDP.
async function findAppFrame() {
  for (const win of allPages()) {
    const main = win.mainFrame();
    for (const frame of win.frames()) {
      if (frame === main) continue; // the host's own renderer, not the app iframe
      try {
        const txt = await frame.locator("body").innerText({ timeout: 1500 });
        if (txt && want.length && want.every((w) => txt.includes(w))) return frame;
      } catch { /* frame detached / navigating / not yet ready */ }
    }
  }
  return null;
}

// The host recreates the app iframe on its own schedule (message-list re-render,
// auto-resize), detaching the Frame handle we captured. Re-resolve by the URL
// captured at discovery, NOT by findAppFrame: that matches on the scenario's
// pre-interaction `dom_contains`, and an interact leg exists precisely to change
// that text - a signed document no longer says "Awaiting your signature" - so a
// text-based re-resolve would fail exactly when it is needed. Throw rather than
// return a dead handle: every DOM read below is .catch()-guarded, so a detached
// frame would degrade into a silent "did not re-render" and get blamed on the
// server.
let appFrameUrl = null;
async function liveFrame(frame) {
  if (frame && !frame.isDetached()) return frame;
  const hits = [];
  for (const w of allPages())
    for (const f of w.frames())
      if (f !== w.mainFrame() && !f.isDetached() && f.url() === appFrameUrl) hits.push(f);
  // A srcdoc/blank app iframe can share its URL with host chrome frames; fall
  // back to the text heuristic only when the URL doesn't single one out.
  const next = hits.length === 1 ? hits[0] : await findAppFrame();
  if (!next) throw new Error(`app iframe detached and not re-resolvable (url=${appFrameUrl})`);
  log(`app frame was swapped by the host; re-resolved via ${hits.length === 1 ? "url" : "dom text"}`);
  return next;
}

// Apply every input the scenario declares, and PROVE each reached the app's
// state rather than just the DOM node - see SKILL.md, "Why the inputs are
// verified rather than trusted", for why an unverified `fill` fails the leg
// silently and gets blamed on the server (issue #28). Idempotent, and it covers
// `fill` AND `check` together: the apps gate their submit control on all of that
// state at once. Throws if an input still hasn't taken, so the leg reports a
// plumbing failure instead of clicking a control it can't enable.
async function applyInputs(frame, interact) {
  let via = null;
  for (const f of asList(interact.fill)) {
    const el = frame.locator(f.selector).first();
    await el.waitFor({ state: "visible", timeout: 6000 });
    await el.fill(f.value, { timeout: 6000 })
      .catch((e) => log("fill threw:", e.message.split("\n")[0]));
    if (via === null) via = "fill";
    if ((await el.inputValue().catch(() => "")) !== f.value) {
      await el.evaluate((node, v) => {
        if (!(node instanceof HTMLInputElement) && !(node instanceof HTMLTextAreaElement))
          throw new Error(`fill selector matched <${node.tagName.toLowerCase()}>, not a text control`);
        const proto = node instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(proto, "value").set.call(node, v);
        node.dispatchEvent(new Event("input", { bubbles: true }));
      }, f.value);
      via = "native-setter";
    }
  }
  for (const c of asList(interact.check)) {
    // The host auto-resizes the iframe while pages render, so a coordinate-based
    // click can land stale; fall back to a DOM-dispatched click, which fires the
    // same change event React listens to.
    const box = frame.locator(c.selector).first();
    await box.check({ timeout: 6000, force: true }).catch(() => box.evaluate((el) => el.click()));
  }
  const got = await readInputs(frame, interact);
  if (!satisfied(got, interact)) throw new Error(`inputs did not take: ${JSON.stringify(got)}`);
  return { via, values: got };
}

// Read back what the declared inputs currently hold. Kept separate from
// applyInputs so the value observed at click time can be RECORDED before any
// repair overwrites it - otherwise "the app remounted and reset its state" is
// indistinguishable from "the value never landed". A single spec reads back as
// a single value; a list reads back as a list.
async function readInputs(frame, interact) {
  const got = {};
  const one = (spec, vals) => (Array.isArray(spec) ? vals : vals[0]);
  if (interact.fill) {
    const vals = [];
    for (const f of asList(interact.fill))
      vals.push(await frame.locator(f.selector).first().inputValue().catch(() => null));
    got.fill = one(interact.fill, vals);
  }
  if (interact.check) {
    const vals = [];
    for (const c of asList(interact.check))
      vals.push(await frame.locator(c.selector).first().isChecked().catch(() => null));
    got.check = one(interact.check, vals);
  }
  return got;
}

const satisfied = (got, interact) =>
  asList(interact.fill).every((f, i) => asList(got.fill)[i] === f.value) &&
  asList(interact.check).every((_, i) => asList(got.check)[i] === true);

// Drive one `interact.before` leg to completion: inputs, click, then wait for
// the leg's own expected text. Throws if any of that fails, so the main leg
// never runs on a screen the earlier step didn't produce.
async function runBeforeLeg(frame, leg, idx, win, snap) {
  const rec = { leg: idx, inputs: null, before_click: null, reapplied: false, clicked: false,
    matched: [], missing: leg.expect_dom_contains || [] };
  result.before_legs.push(rec);
  frame = await liveFrame(frame);
  if (leg.fill || leg.check) rec.inputs = (await applyInputs(frame, leg)).values;
  frame = await liveFrame(frame);
  if (leg.fill || leg.check) {
    // Same order as the main leg: observe, then repair, then click - an
    // iframe remount between apply and click would leave the button gated.
    rec.before_click = await readInputs(frame, leg);
    rec.reapplied = !satisfied(rec.before_click, leg);
    if (rec.reapplied) {
      log(`before leg ${idx}: inputs lost before click; re-applying`);
      await applyInputs(frame, leg);
      frame = await liveFrame(frame);
    }
  }
  const btn = leg.click.selector
    ? frame.locator(leg.click.selector).first()
    : frame.getByText(leg.click.text, { exact: false }).first();
  rec.clicked = await btn.click({ timeout: 6000 }).then(() => true)
    .catch(() => btn.click({ timeout: 6000, force: true }).then(() => true).catch(() => false));
  const want = leg.expect_dom_contains || [];
  for (let i = 0; i < 40; i++) {
    frame = await liveFrame(frame);
    const body = await frame.locator("body").innerText({ timeout: 2000 }).catch(() => "");
    rec.matched = want.filter((t) => body.includes(t));
    rec.missing = want.filter((t) => !body.includes(t));
    if (!rec.missing.length) break;
    await win.waitForTimeout(700);
  }
  log(`before leg ${idx}: clicked=${rec.clicked} matched [${rec.matched}] missing [${rec.missing}]`);
  if (!rec.clicked || rec.missing.length) throw new Error(`before leg ${idx} did not re-render`);
  // Evidence for the screen this leg produced, e.g. the witness's turn.
  // Shoot the window that owns the CURRENT frame: a host that swapped the
  // iframe may have moved it, and the screen this leg produced is in there.
  if (shot) await snap(shot.replace(/\.png$/, `_leg${idx}.png`), frame).catch(() => {});
  return frame;
}

// The app is single-instance: a leftover renderer or helper from the previous
// scenario keeps the profile lock, so a new launch hands off to it and exits with
// no CDP port. Kill the previous drive's app first, and this one at the end; only
// processes of this harness's app are matched (its own --user-data-dir in argv, or
// the E2E_APP_PROFILE env it is launched with), never a developer's real app.
const PROFILE = process.env.CHATGPT_PROFILE || path.join(E2E_HOME, "chatgpt-profile");
const APP_ARG = `--user-data-dir=${PROFILE}`, APP_ENV = `E2E_APP_PROFILE=${PROFILE}`;
const procHas = (pid, file, entry) => {
  try { return readFileSync(`/proc/${pid}/${file}`, "utf8").split("\0").includes(entry); } catch { return false; }
};
const appPids = () => readdirSync("/proc").filter((p) => /^\d+$/.test(p) && +p !== process.pid
  && (procHas(p, "cmdline", APP_ARG) || procHas(p, "environ", APP_ENV)));
const killApp = () => { for (const p of appPids()) try { process.kill(+p, "SIGKILL"); } catch {} };
killApp();
for (let i = 0; i < 20; i++) {
  if (appPids().length === 0) break;
  await sleep(500);
}
const app = spawn(BIN, [
  "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
  `--remote-debugging-port=${PORT}`, "--window-size=1400,900", APP_ARG,
], {
  env: { ...process.env, CODEX_HOME, E2E_APP_PROFILE: PROFILE, LIBGL_ALWAYS_SOFTWARE: "1" }, detached: true,
  // The app's own log, for when a launch never opens its CDP port.
  stdio: ["ignore", ...Array(2).fill(openSync(`${shot || path.join(E2E_HOME, name)}.app.log`, "w"))],
});

// RECORD_VIDEO_DIR=<dir> (alias VIDEO_DIR) records the Xvfb screen to <dir>/<scenario>.mp4 (ffmpeg x11grab).
// CDP-attached Playwright cannot use recordVideo, so the display itself is filmed;
// 1280x820 is the app window at the top-left of the Xvfb screen (VIDEO_SIZE overrides).
// Filming starts once the composer is ready, so the clip skips the launch spinner.
const VIDEO_DIR = process.env.RECORD_VIDEO_DIR || process.env.VIDEO_DIR;
// Host-window screenshots come from the X display itself, like the video, not
// from Playwright over CDP. A CDP capture of the host page re-composites the
// MCP App's <webview> guest at the host's width (~1400px), so it showed the app
// clipped at its 736px slot while the real screen showed it laid out correctly.
// It grabs the whole display (no -video_size), so it never crops the window.
// Falls back to the CDP capture, loudly, when there is no display or ffmpeg
// fails: that image can show the app clipped when it is not.
async function screenShot(page, file) {
  if (process.env.DISPLAY) {
    const r = spawnSync("ffmpeg", [
      "-y", "-loglevel", "error", "-f", "x11grab",
      "-i", process.env.DISPLAY, "-frames:v", "1", file,
    ]);
    if (r.status === 0) return;
    log(`x11grab screenshot failed (${r.error?.code ?? `exit ${r.status}`}); CDP fallback, may show the app clipped: ${file}`);
  } else {
    log(`no DISPLAY; CDP fallback screenshot, may show the app clipped: ${file}`);
  }
  await page?.screenshot({ path: file });
}

// While recording, hold each captured state 1.5s so a human can follow it.
const linger = (w) => (recorder && w ? w.waitForTimeout(1500).catch(() => {}) : Promise.resolve());
let recorder;
const startRecording = () => {
  if (!VIDEO_DIR || !process.env.DISPLAY) return;
  mkdirSync(VIDEO_DIR, { recursive: true });
  const out = path.join(VIDEO_DIR, `${name}.mp4`);
  recorder = spawn("ffmpeg", [
    "-y", "-loglevel", "error", "-f", "x11grab", "-framerate", "15",
    "-video_size", process.env.VIDEO_SIZE || "1280x820", "-i", process.env.DISPLAY,
    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", out,
  ], { stdio: ["pipe", "ignore", "inherit"] });
  log("recording ->", out);
};
const stopRecording = async () => {
  if (!recorder) return;
  recorder.stdin.write("q"); // ffmpeg finalises the mp4 on 'q'
  await new Promise((r) => { recorder.on("exit", r); setTimeout(r, 10000); });
};

let ok = false;
let win = null;
let before = new Set();
try {
  for (let i = 0; i < 60 && !browser; i++) {
    proxy ??= await startWebviewProxy(PORT, WS_MODULE);
    browser = await chromium.connectOverCDP(proxy.url).catch(() => null);
    if (!browser) await sleep(1000);
  }
  if (!browser) throw new Error(`no CDP endpoint on :${PORT} (see ${shot}.app.log)`);
  for (let i = 0; i < 60 && !win; i++) {
    win = allPages().find((p) => p.url().startsWith("app://"));
    if (!win) await sleep(1000);
  }
  if (!win) throw new Error("app window never opened");
  // No setViewportSize: an emulated viewport that differs from the real window
  // makes CDP captures and clicks disagree with what is on screen.

  // First launch in a fresh CODEX_HOME walks through onboarding: "Which best
  // describes your work?" (no Skip: pick a role, Continue), a "Skip setup?" dialog
  // ("Go to ChatGPT"), "Import work from other AI apps" (Skip). The state persists
  // in CODEX_HOME, so later launches go straight in.
  // Visible match only: the app ships more than one new-chat layout, and in
  // the "What should we build?" one the first editable in DOM order is hidden,
  // so a bare .first() waits 30s on it while the real composer sits on screen.
  const box = win.locator('[contenteditable="true"], textarea').filter({ visible: true }).first();
  for (let i = 0; i < 10; i++) {
    if (await box.isVisible().catch(() => false)) break;
    const go = win.getByText("Go to ChatGPT", { exact: true }).first();
    const skip = win.getByText("Skip", { exact: true }).first();
    if (await go.isVisible().catch(() => false)) await go.click();
    else if (await skip.isVisible().catch(() => false)) await skip.click();
    else {
      const role = win.getByText("Operations", { exact: true }).first();
      if (await role.isVisible().catch(() => false)) await role.click();
      const cont = win.getByRole("button", { name: "Continue", exact: true }).first();
      if (await cont.isEnabled({ timeout: 1000 }).catch(() => false)) await cont.click().catch(() => {});
    }
    await win.waitForTimeout(2500);
  }
  await win.getByText("New chat", { exact: true }).first().click({ timeout: 10000 }).catch(() => {});
  await box.waitFor({ timeout: 30000 });
  // The picker label paints after the composer, so wait for it rather than sample it.
  const model = await win.getByText("GPT Luna", { exact: false }).filter({ visible: true }).first()
    .waitFor({ timeout: 15000 }).then(() => true).catch(() => false);
  if (!model) throw new Error("model picker does not show GPT Luna - rerun configure_chatgpt.sh");

  startRecording();
  await win.waitForTimeout(500);
  before = new Set(sessionFiles());
  await box.click();
  await win.keyboard.insertText(sc.prompt);
  await win.keyboard.press("Enter");
  log("prompt sent:", sc.prompt);

  // Poll for the app iframe to render (model turn + tool round-trip + ui:// fetch
  // + mount). A real model is slower than the old mock, so this shares the turn
  // budget; once the turn has completed with no frame, a short grace window
  // covers a host that mounts the iframe just after the reply paints.
  let frame = null;
  const frameDeadline = Date.now() + TURN_TIMEOUT_MS;
  let doneAt = null;
  while (!frame && Date.now() < frameDeadline) {
    frame = await findAppFrame();
    if (frame) break;
    const f = newSession(before);
    if (f && turnDone(f)) {
      doneAt ??= Date.now();
      if (Date.now() - doneAt > 15000) break;
    }
    await win.waitForTimeout(1000);
  }
  result.frames = allPages().reduce((n, w) => n + w.frames().length, 0);

  if (frame) {
    const body = await frame.locator("body").innerText({ timeout: 4000 }).catch(() => "");
    result.matched = want.filter((t) => body.includes(t));
    result.missing = want.filter((t) => !body.includes(t));
    result.rendered = result.matched.length === want.length && want.length > 0;
    appFrameUrl = frame.url(); // identity for re-resolution if the host swaps the iframe
    log(`app iframe found (${appFrameUrl.slice(0, 80)}); matched [${result.matched}] missing [${result.missing}]`);
    // Screenshot the app iframe's owning window so the shot shows the rendered
    // app. Resolved fresh at each shot: `frame` is re-resolved during the
    // interact leg and can end up in a different window, and a PASS filed
    // against a screenshot of unrelated chrome is worse than no screenshot.
    const ownWin = () => allPages().find((w) => w.frames().includes(frame)) || win;
    await linger(win);
    if (shot) {
      await ownWin().screenshot({ path: shot });
      // With an interact leg the main shot is overwritten post-click; keep the
      // pre-click state too so the before/after pair is reviewable.
      if (interact) await ownWin().screenshot({ path: shot.replace(/\.png$/, "_before.png") }).catch(() => {});
      // the whole host window too: the app in context, inline in the chat
      await screenShot(win, shot.replace(/\.png$/, ".host.png")).catch(() => {});
      log("screenshot ->", shot);
    }

    // --- optional in-iframe interaction (scenario 2: click -> re-render) ---
    // Drive a real control INSIDE the sandboxed app iframe, then assert the DOM
    // that only the server's response can produce. The iframe's callServerTool
    // goes app -> host -> /mcp directly (NOT through the model), so a matched
    // re-render is proof of a genuine user-initiated round-trip - unfakeable here.
    if (result.rendered && interact) {
      try {
        for (const [i, leg] of beforeLegs.entries()) frame = await runBeforeLeg(frame, leg, i, win, (p, f) => (allPages().find((w) => w.frames().includes(f)) || ownWin()).screenshot({ path: p }));
        if (result.inputs) {
          frame = await liveFrame(frame);
          const applied = await applyInputs(frame, interact);
          result.inputs.via = applied.via;
          result.inputs.after = applied.values;
          log(`inputs applied via ${applied.via}: ${JSON.stringify(applied.values)}`);
        }
        if (interact.click) {
          frame = await liveFrame(frame);
          // Re-read the inputs immediately before the click, and record what was
          // OBSERVED before repairing any of it - that reading is the only thing
          // separating "the value never landed" from "the app remounted and
          // dropped it", and a repair-first order would erase the difference.
          if (result.inputs) {
            result.inputs.before_click = await readInputs(frame, interact);
            result.inputs.reapplied = !satisfied(result.inputs.before_click, interact);
            if (result.inputs.reapplied) {
              log(`inputs lost before click (${JSON.stringify(result.inputs.before_click)}); re-applying`);
              // Keep the repair's `via`: applyInputs is the only place that can
              // detect the native-setter fallback, and a re-apply that needed it
              // is exactly the run worth reporting. Never downgrade - "fill
              // worked the first time" doesn't undo a harder second attempt.
              const again = await applyInputs(frame, interact);
              if (again.via === "native-setter") result.inputs.via = "native-setter";
            }
          }
          const btn = interact.click.selector
            ? frame.locator(interact.click.selector).first()
            : frame.getByText(interact.click.text, { exact: false }).first();
          // Ask the PAGE whether the click arrived, rather than inferring it
          // from the driver. Nothing on this side can prove delivery: `force`
          // skips the hit-target check, so Playwright reports a forced click as
          // sent even when an overlay swallowed it, and isEnabled() only reads
          // the disabled attribute. A capture-phase listener testing
          // composedPath is the one signal that says the event reached the
          // target - and "the app was asked to do something" is the whole
          // premise the interact leg's verdict rests on.
          // Key the listener on the target's SHAPE (tag + text), not on the node
          // itself. These apps re-render while we work - pdf_signer swaps nodes
          // as page images arrive - so a listener closing over the element sees
          // a click on its replacement and reports a false negative, which the
          // grading rule below would turn into a spurious red.
          const ackKey = await btn
            .evaluate((el) => ({ tag: el.tagName, text: (el.textContent || "").trim().slice(0, 80) }))
            .catch(() => null);
          if (ackKey)
            await frame.evaluate((k) => {
              window.__ackClick = false;
              document.addEventListener("click", (e) => {
                for (const n of e.composedPath())
                  if (n instanceof Element && n.tagName === k.tag &&
                      (n.textContent || "").trim().slice(0, 80) === k.text) {
                    window.__ackClick = true;
                    return;
                  }
              }, true);
            }, ackKey).catch(() => {});
          // The plain click already waits up to 6s for the control to be
          // enabled, so don't hand-roll that poll. What it does not do is say
          // WHY it gave up - hence the isEnabled() reading on the failure path.
          // The forced retry exists because the host auto-resizes the iframe, so
          // a first click can land on stale coordinates.
          let clicked = await btn.click({ timeout: 6000 }).then(() => true).catch(() => false);
          if (clicked) {
            result.click_enabled = true;
          } else {
            result.click_enabled = await btn.isEnabled().catch(() => false);
            if (!result.click_enabled)
              log("click target DISABLED after its actionability wait - a forced click cannot fire on it");
            clicked = await btn.click({ timeout: 6000, force: true }).then(() => true)
              .catch((e) => { log("forced click failed:", e.message.split("\n")[0]); return false; });
          }
          // Three ways to end up without an acknowledgement, and they are NOT
          // the same verdict.
          //   - No listener armed AND no click ever succeeded: there was nothing
          //     to click. A definite non-delivery, so `false`, so the leg fails.
          //     Folding this into "undetermined" would let a scenario with a
          //     stale click selector pass whenever its expected text happened to
          //     be on screen already.
          //   - No listener armed but a click DID succeed: arming resolves the
          //     locator before the click, so a target that only mounts in
          //     between leaves us un-armed on a click that really landed.
          //     Unknowable, not a non-delivery - `false` here would be a
          //     spurious red on a good run.
          //   - Detached frame: the click may well have landed and taken
          //     `__ackClick` with it when the host swapped the iframe.
          if (!ackKey) {
            result.click_landed = clicked ? null : false;
            log(clicked
              ? "target unresolvable when arming but a click succeeded; delivery undetermined"
              : "click target never resolved and no click succeeded - there was nothing to click");
          } else if (frame.isDetached()) {
            result.click_landed = null;
            log("frame swapped during the click; delivery undetermined");
          } else {
            result.click_landed = await frame
              .evaluate(() => window.__ackClick === true).catch(() => null);
          }
          if (result.click_landed === false)
            log("NO CLICK REACHED THE TARGET - the app was never asked to do anything");
        }
        let ibody = "";
        for (let i = 0; i < 30 && (result.interact_missing.length || result.interact_sel_missing.length); i++) {
          frame = await liveFrame(frame);
          ibody = await frame.locator("body").innerText({ timeout: 2000 }).catch(() => "");
          result.interact_matched = wantI.filter((t) => ibody.includes(t));
          result.interact_missing = wantI.filter((t) => !ibody.includes(t));
          const selHits = [];
          for (const sel of wantSel)
            selHits.push(await frame.locator(sel).count().catch(() => 0) > 0 ? sel : null);
          result.interact_sel_matched = wantSel.filter((s, j) => selHits[j] === s);
          result.interact_sel_missing = wantSel.filter((s, j) => selHits[j] !== s);
          if (!result.interact_missing.length && !result.interact_sel_missing.length) break;
          await win.waitForTimeout(700);
        }
        result.interacted =
          (wantI.length > 0 || wantSel.length > 0) &&
          result.interact_missing.length === 0 &&
          result.interact_sel_missing.length === 0;
        log(`interaction: matched [${result.interact_matched}] missing [${result.interact_missing}]` +
          (wantSel.length ? ` selectors matched [${result.interact_sel_matched}] missing [${result.interact_sel_missing}]` : "") +
          (result.inputs ? ` inputs=${JSON.stringify(result.inputs)}` : "") +
          (interact.click ? ` click_enabled=${result.click_enabled} click_landed=${result.click_landed}` : ""));
        await linger(win);
        if (shot) { await ownWin().screenshot({ path: shot }); } // reshoot the post-interaction DOM
      } catch (e) {
        log("interaction ERROR", e.message.split("\n")[0]);
      }
    }
  } else {
    log("app iframe NOT found in any window/frame; dumping frame tree:");
    for (const w of allPages()) {
      for (const f of w.frames()) {
        let snip = "";
        try { snip = (await f.locator("body").innerText({ timeout: 1500 })).replace(/\s+/g, " ").slice(0, 120); } catch (e) { snip = `<no-text: ${e.message.split("\n")[0]}>`; }
        log(`  frame url=${f.url().slice(0, 80)} main=${f === w.mainFrame()} text="${snip}"`);
      }
    }
    if (shot) { await screenShot(win, shot).catch(() => {}); }
  }

  // The tool-call record: the session file this turn created, once Codex has
  // marked it complete (bounded; an unfinished file is still recorded, and the
  // oracle grades whatever calls it holds).
  const turnDeadline = Date.now() + 60000;
  while (Date.now() < turnDeadline) {
    const f = newSession(before);
    if (f && turnDone(f)) { result.turn_complete = true; break; }
    await win.waitForTimeout(1000);
  }
  result.session = newSession(before);
  log(`session: ${result.session} (turn_complete=${result.turn_complete})`);
  // The finished chat, for tools whose answer is the model's reply rather than
  // the iframe (e.g. a headless call made after the app rendered).
  if (shot) await screenShot(win, shot.replace(/\.png$/, ".final.png")).catch(() => {});
  if (recorder) await win.waitForTimeout(3000); // end the clip on the result, not the close

  writeResult();
  ok = result.rendered && (!interact || result.interacted);
  const why = !result.rendered
    ? "app not rendered / DOM mismatch"
    : interact && !result.interacted
      ? "interaction did not re-render"
      : interact ? "app rendered + interaction re-rendered" : "app rendered";
  console.log(ok ? `DRIVE: OK (${why})` : `DRIVE: FAIL (${why})`);
} catch (e) {
  console.log("DRIVE: ERROR", e.message.split("\n")[0]);
  result.session = newSession(before);
  writeResult();
  try { if (shot) await screenShot(win, shot); } catch {}
} finally {
  await stopRecording();
  await browser?.close().catch(() => {});
  proxy?.close();
  try { process.kill(-app.pid, "SIGKILL"); } catch {}
  killApp();
}
process.exit(ok ? 0 : 1);
