// CDP proxy that lets Playwright see the ChatGPT app's MCP App frame.
//
// The desktop app renders an MCP App in an Electron <webview> guest (a separate
// WebContents on *.web-sandbox.oaiusercontent.com), not in an <iframe> of the
// main window. CDP reports that guest as target type "webview", and Playwright's
// connectOverCDP only wraps "page" targets, so the app is invisible to
// page.frames(). This proxy sits between Playwright and the app's
// --remote-debugging-port and relabels "webview" targets as "page" (and widens
// any auto-attach filter to include webviews), so the guest shows up as an
// ordinary Page whose frames the driver can read and click like any other.
//
//   const url = await startWebviewProxy(9333, wsModulePath);
//   const browser = await chromium.connectOverCDP(url);
import http from "node:http";
import { appendFileSync } from "node:fs";
const LOG = process.env.CDP_PROXY_LOG; // debug: Target.* traffic
const dbg = (d, m) => { if (LOG && /Target\.|webview|"type":"page"/.test(m)) appendFileSync(LOG, `${d} ${m.slice(0, 600)}\n`); };

export async function startWebviewProxy(upstreamPort, wsModule) {
  const { WebSocket, WebSocketServer } = (await import(wsModule)).default ?? (await import(wsModule));
  const upstream = `127.0.0.1:${upstreamPort}`;
  const server = http.createServer(async (req, res) => {
    // /json/version etc.: forward, pointing every debugger URL back at us.
    try {
      const r = await fetch(`http://${upstream}${req.url}`);
      const body = (await r.text()).replaceAll(upstream, `127.0.0.1:${server.address().port}`);
      res.writeHead(r.status, { "content-type": "application/json" }).end(body);
    } catch (e) {
      res.writeHead(502).end(String(e));
    }
  });
  const wss = new WebSocketServer({ noServer: true });
  server.on("upgrade", (req, sock, head) =>
    wss.handleUpgrade(req, sock, head, (client) => {
      const up = new WebSocket(`ws://${upstream}${req.url}`, { perMessageDeflate: false });
      const pending = [];
      const send = (m) => (up.readyState === WebSocket.OPEN ? up.send(m) : pending.push(m));
      up.on("open", () => { for (const m of pending.splice(0)) up.send(m); });
      // Browser-level auto-attach never attaches <webview> guests, so discover
      // targets ourselves and attach each webview explicitly; Chromium then
      // emits Target.attachedToTarget to Playwright as if it had auto-attached.
      // Our own requests use ids far above Playwright's; their replies (and the
      // discovery events Playwright never asked for) are swallowed.
      let ownId = 1e9;
      const ours = new Set();
      const attached = new Set();
      let discovering = false;
      const own = (method, params) => { ours.add(++ownId); send(JSON.stringify({ id: ownId, method, params })); };
      client.on("message", (data) => {
        let msg = data.toString();
        let j = null;
        try { j = JSON.parse(msg); } catch { /* not JSON: pass through */ }
        if (j && Array.isArray(j.params?.filter) && /^Target\.(setAutoAttach|setDiscoverTargets|autoAttachRelated)$/.test(j.method)) {
          j.params.filter.unshift({ type: "webview" });
          msg = JSON.stringify(j);
        }
        dbg(">", msg);
        send(msg);
        if (j && j.method === "Target.setAutoAttach" && !j.sessionId && !discovering) {
          discovering = true;
          own("Target.setDiscoverTargets", { discover: true });
        }
      });
      up.on("message", (data) => {
        const raw = data.toString();
        let j = null;
        try { j = JSON.parse(raw); } catch { /* pass through */ }
        if (j && ours.has(j.id)) { ours.delete(j.id); dbg("<own", raw); return; }
        if (j && !j.sessionId && /^Target\.(targetCreated|targetInfoChanged|targetDestroyed)$/.test(j.method)) {
          const ti = j.params.targetInfo;
          if (ti && ti.type === "webview" && !ti.attached && !attached.has(ti.targetId)) {
            attached.add(ti.targetId);
            own("Target.attachToTarget", { targetId: ti.targetId, flatten: true });
          }
          if (j.method === "Target.targetDestroyed") attached.delete(j.params.targetId);
          return; // Playwright did not ask for discovery events
        }
        const m = raw.replaceAll('"type":"webview"', '"type":"page"');
        dbg("<", m);
        client.send(m);
      });
      const close = () => { client.close(); up.close(); };
      client.on("close", close); up.on("close", close);
      client.on("error", close); up.on("error", close);
    }),
  );
  await new Promise((ok) => server.listen(0, "127.0.0.1", ok));
  return { url: `http://127.0.0.1:${server.address().port}`, close: () => server.close() };
}
