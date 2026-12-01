#!/usr/bin/env node
// Rail readability audit (OTI-5905): log into the dev stack and screenshot the
// session rail at 1440 and 390, light and dark, before proposing anything.
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const OUT = new URL(".", import.meta.url).pathname;
mkdirSync(OUT, { recursive: true });
const BASE = "http://localhost:8169";
const LOGIN = "oti-admin", PASSWORD = "admin";

const chrome = process.env.CHROME || [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
].find(existsSync);
if (!chrome) { console.error("no Chrome"); process.exit(1); }

const deadline = setTimeout(() => { console.error("timed out after 180s"); process.exit(1); }, 180000);
const profile = mkdtempSync(join(tmpdir(), "amp-rail-audit-"));
const proc = spawn(chrome, ["--headless=new", "--disable-gpu", "--hide-scrollbars",
  "--remote-debugging-port=0", `--user-data-dir=${profile}`, "about:blank"],
  { stdio: ["ignore", "ignore", "pipe"] });
const browserWS = await new Promise((ok, fail) => {
  let buf = "";
  proc.stderr.on("data", (d) => { buf += d; const m = buf.match(/DevTools listening on (ws:\/\/\S+)/); if (m) ok(m[1]); });
  proc.on("exit", () => fail(new Error("Chrome exited: " + buf.slice(-300))));
});
const ws = new WebSocket(browserWS);
await new Promise((ok) => ws.addEventListener("open", ok, { once: true }));
let seq = 0;
const pending = new Map(), waiters = [];
ws.addEventListener("message", (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.fail(new Error(m.error.message)) : p.ok(m.result); }
  else if (m.method) for (const w of [...waiters]) if (w.method === m.method) { waiters.splice(waiters.indexOf(w), 1); w.ok(m.params); }
});
const send = (method, params = {}, sessionId) => new Promise((ok, fail) => {
  const id = ++seq; pending.set(id, { ok, fail }); ws.send(JSON.stringify({ id, method, params, sessionId }));
});
const once = (method, ms = 20000) => new Promise((ok) => { const w = { method, ok }; waiters.push(w); setTimeout(() => ok(null), ms); });

const { targetId } = await send("Target.createTarget", { url: "about:blank" });
const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
const s = (m, p) => send(m, p, sessionId);
await s("Page.enable");
const evaluate = async (expression) => {
  const r = await s("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true, timeout: 15000 });
  if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails).slice(0, 400));
  return r.result?.value;
};

async function navigate(url) {
  const loaded = once("Page.loadEventFired");
  await s("Page.navigate", { url });
  await loaded;
}

async function setViewport(width) {
  const mobile = width < 600;
  await s("Emulation.setDeviceMetricsOverride", { width, height: mobile ? 844 : 1000, deviceScaleFactor: mobile ? 2 : 1, mobile });
}

async function login() {
  await navigate(`${BASE}/web/login`);
  await evaluate(`new Promise(res => {
    const f = document.querySelector('form[action*="/web/login"]') || document.querySelector("form");
    f.querySelector('input[name="login"]').value = ${JSON.stringify(LOGIN)};
    f.querySelector('input[name="password"]').value = ${JSON.stringify(PASSWORD)};
    f.submit(); res(true);
  })`);
  await once("Page.loadEventFired", 20000);
  await new Promise(r => setTimeout(r, 1500));
}

async function openChat() {
  // Client action URL; wait for the rail to render its rows.
  await navigate(`${BASE}/odoo/action-turnstone_integration.action_turnstone_chat`);
  const ok = await evaluate(`new Promise(res => {
    const t0 = Date.now();
    const tick = () => {
      const rows = document.querySelectorAll('.o_ts_rail_row').length;
      if (rows >= 3) return res({ rows });
      if (Date.now() - t0 > 25000) return res({ rows, timeout: true, html: !!document.querySelector('.o_ts_rail') });
      setTimeout(tick, 500);
    };
    tick();
  })`);
  console.log("rail rows:", JSON.stringify(ok));
  await evaluate("document.fonts ? document.fonts.ready.then(() => true) : true");
  await new Promise(r => setTimeout(r, 600));
}

async function shot(width, theme) {
  await evaluate(`(() => {
    const root = document.querySelector('.o_turnstone_chat');
    if (root) root.setAttribute('data-bs-theme', '${theme}');
    document.documentElement.setAttribute('data-bs-theme', '${theme}');
    return new Promise(r => requestAnimationFrame(() => setTimeout(r, 400)));
  })()`);
  const { cssContentSize } = await s("Page.getLayoutMetrics");
  const h = Math.ceil(Math.min(cssContentSize.height, 12000));
  const shot = await s("Page.captureScreenshot", { format: "png", captureBeyondViewport: true,
    clip: { x: 0, y: 0, width, height: h, scale: 1 } });
  const file = join(OUT, `before-${width}-${theme}.png`);
  writeFileSync(file, Buffer.from(shot.data, "base64"));
  console.log(file);
}

await setViewport(1440);
await login();
await openChat();
for (const theme of ["light", "dark"]) await shot(1440, theme);
await setViewport(390);
await openChat();
for (const theme of ["light", "dark"]) await shot(390, theme);

clearTimeout(deadline);
ws.close();
await new Promise((ok) => { proc.once("exit", ok); proc.kill(); setTimeout(ok, 3000); });
try { rmSync(profile, { recursive: true, force: true }); } catch {}
