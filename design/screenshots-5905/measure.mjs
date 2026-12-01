#!/usr/bin/env node
// OTI-5905: pull the rail's computed values from the live DOM (dev stack).
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const BASE = "http://localhost:8169";
const OUT = new URL(".", import.meta.url).pathname;
const chrome = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"].find(existsSync);
const deadline = setTimeout(() => { console.error("timeout"); process.exit(1); }, 120000);
const profile = mkdtempSync(join(tmpdir(), "amp-rail-measure-"));
const proc = spawn(chrome, ["--headless=new", "--disable-gpu", "--remote-debugging-port=0",
  `--user-data-dir=${profile}`, "about:blank"], { stdio: ["ignore", "ignore", "pipe"] });
const browserWS = await new Promise((ok, fail) => {
  let buf = "";
  proc.stderr.on("data", (d) => { buf += d; const m = buf.match(/DevTools listening on (ws:\/\/\S+)/); if (m) ok(m[1]); });
  proc.on("exit", () => fail(new Error(buf.slice(-300))));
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
  if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails).slice(0, 300));
  return r.result?.value;
};
await s("Emulation.setDeviceMetricsOverride", { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
const loaded = once("Page.loadEventFired");
await s("Page.navigate", { url: `${BASE}/web/login` });
await loaded;
await evaluate(`new Promise(res => {
  const f = document.querySelector('form[action*="/web/login"]');
  f.querySelector('input[name="login"]').value = "oti-admin";
  f.querySelector('input[name="password"]').value = "admin";
  f.submit(); res(true);
})`);
await once("Page.loadEventFired", 20000);
await new Promise(r => setTimeout(r, 1200));
const loaded2 = once("Page.loadEventFired");
await s("Page.navigate", { url: `${BASE}/odoo/action-turnstone_integration.action_turnstone_chat` });
await loaded2;
await evaluate(`new Promise(res => {
  const t0 = Date.now();
  const tick = () => {
    if (document.querySelectorAll('.o_ts_rail_row').length >= 3) return res(true);
    if (Date.now() - t0 > 25000) return res(false);
    setTimeout(tick, 500);
  }; tick();
})`);
const data = await evaluate(`(() => {
  const pick = (sel, props) => {
    const el = document.querySelector(sel);
    if (!el) return { sel, missing: true };
    const cs = getComputedStyle(el);
    const out = { sel };
    for (const p of props) out[p] = cs[p];
    return out;
  };
  const props = ["fontSize","lineHeight","fontWeight","letterSpacing","textTransform","color","backgroundColor","padding","paddingTop","paddingBottom","marginTop","height","gap","columnGap","rowGap","width"];
  const rail = document.querySelector('.o_ts_rail');
  const rows = [...document.querySelectorAll('.o_ts_rail_row')];
  const gaps = [];
  for (let i = 1; i < Math.min(rows.length, 6); i++) {
    const a = rows[i-1].getBoundingClientRect(), b = rows[i].getBoundingClientRect();
    gaps.push(Math.round((b.top - a.bottom) * 100) / 100);
  }
  return {
    rail: pick('.o_ts_rail', ["width","backgroundColor","color","fontFamily"]),
    title: pick('.o_ts_rail_title', props),
    filter: pick('.o_ts_rail_filter', props),
    filterInput: pick('.o_ts_rail_filter input', props),
    filterPlaceholder: (() => {
      const el = document.querySelector('.o_ts_rail_filter input');
      const cs = getComputedStyle(el, '::placeholder');
      return { color: cs.color, fontSize: cs.fontSize };
    })(),
    filterNote: pick('.o_ts_rail_filter_note', props),
    groupLabel: pick('.o_ts_rail_group_label', props),
    body: pick('.o_ts_rail_body', ["padding","paddingTop","paddingBottom","paddingLeft","paddingRight"]),
    row: pick('.o_ts_rail_row', ["padding","gap","borderRadius"]),
    glyph: pick('.o_ts_rail_glyph', ["width","height","fontSize","backgroundColor","color"]),
    name: pick('.o_ts_rail_name', props),
    time: pick('.o_ts_rail_time', props),
    preview: pick('.o_ts_rail_preview', props),
    meta: pick('.o_ts_rail_meta', props),
    waiting: pick('.o_ts_rail_waiting', props),
    sub: pick('.o_ts_rail_sub', props),
    tag: pick('.o_ts_rail_tag', props),
    pill: pick('.o_ts_rail_pill', props),
    rowGaps: gaps,
    rowCount: rows.length,
    fontLoaded: [...document.fonts].map(f => f.family + '/' + f.status).slice(0,8),
  };
})()`);
writeFileSync(join(OUT, "computed.json"), JSON.stringify(data, null, 2));
console.log(JSON.stringify(data, null, 2));
clearTimeout(deadline);
ws.close();
await new Promise((ok) => { proc.once("exit", ok); proc.kill(); setTimeout(ok, 2000); });
try { rmSync(profile, { recursive: true, force: true }); } catch {}
