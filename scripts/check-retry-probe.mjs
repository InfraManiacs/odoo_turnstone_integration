#!/usr/bin/env node
/**
 * check-retry-probe — prove BY CONTENT that the RUNNING Odoo process retries a
 * 404'd read, instead of assuming it from the mount, the branch or `git log`.
 *
 *   node scripts/check-retry-probe.mjs --ws ws-dev-1 --expect-turns 2
 *   node scripts/check-retry-probe.mjs --ws ws-dev-6 --expect-turns 2 \
 *        --login oti-user --password user
 *
 * WHY THIS EXISTS
 * ---------------------------------------------------------------------------
 * OTI-5995 found the dev stack serving 8a0118d on disk while the Python process
 * was 25 hours old and predated the very commits it was being reviewed against.
 * Two workers in a row had "proved" the stack current by reading files. A file
 * read cannot tell you which code a running process imported.
 *
 * So this is a BEHAVIOURAL check, of the one behaviour that changed: a GET that
 * 404s is retried once before the client believes it (OTI-5969,
 * `TurnstoneClient._request`, RETRY_ATTEMPTS = 3, backoff 0.5s then 1.5s).
 *
 * HOW IT MAKES THE 404 HAPPEN AND GO AWAY
 * ---------------------------------------------------------------------------
 *   1. snapshot the workstream out of the mock (`GET /admin/mock/state`) — this
 *      is also the exact payload it is restored from, so the probe is generic
 *      for any ws and cannot drift from the seed;
 *   2. `POST /admin/mock/expire/{ws}` — the mock now 404s every read surface,
 *      exactly as a server that has forgotten a workstream does;
 *   3. fire ONE `/turnstone/session/get` with `sync: true` into the running
 *      process. That runs the real `sync_from_server` and therefore the real
 *      client retry loop — no unit test, no transport double, the real thing;
 *   4. WATCH the mock's request log and, the instant the 404 for this ws lands,
 *      re-seed the workstream from the snapshot. The re-seed takes ~40ms and the
 *      client's first backoff is 500ms, so the retry finds it back.
 *
 * THE ANSWER IS THE STATUS ARRAY
 * ---------------------------------------------------------------------------
 *   stale process (no retry):   detail GETs = [404]
 *                               -> TurnstoneNotFound on attempt 1, `remote_gone`
 *                                  recorded, the view is CLEARED
 *   current process (retry):    detail GETs = [404, 200]
 *                               -> attempt 2 heals; `remote_gone` stays false
 *                                  and the transcript is untouched
 *
 * Exits 0 only on [404, 200] with remote_gone false and the turn count intact.
 * Exits 1 with the reason otherwise. Nothing outside the named session is read
 * or written, and the mock is left exactly as it was found.
 *
 * Requires the dev stack (scripts/dev-up.sh) up on 8169 with the mock on 8199.
 */
import process from "node:process";

const BASE = process.env.OTI_DEV_URL || "http://localhost:8169";
const MOCK = process.env.OTI_DEV_MOCK_URL || "http://localhost:8199";
const TOKEN = process.env.OTI_DEV_MOCK_TOKEN || "dev-local-mock-token";
const DB = process.env.OTI_DEV_DB || "turnstone_dev";

const arg = (n, d) => {
  const i = process.argv.indexOf(`--${n}`);
  return i > -1 ? process.argv[i + 1] : d;
};
const WS = arg("ws", "ws-dev-1");
const EXPECT_TURNS = arg("expect-turns", null);
// The caller must be able to SEE the session: `/turnstone/bootstrap` scopes the
// rail to the caller's own sessions even for a manager (`_session_list()` adds
// the owner term deliberately), so ws-dev-2/4/6 need the ordinary login.
// `--login oti-user --password user`.
const LOGIN = arg("login", process.env.OTI_DEV_ADMIN_LOGIN || "oti-admin");
const PASSWORD = arg("password", process.env.OTI_DEV_ADMIN_PASSWORD || "admin");

const H = { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function mock(method, path, body) {
  const res = await fetch(`${MOCK}/v1/api/admin/mock${path}`, {
    method,
    headers: H,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  let parsed;
  try { parsed = JSON.parse(text || "{}"); } catch { parsed = { raw: text }; }
  return { status: res.status, body: parsed };
}

// -- log in ------------------------------------------------------------------
const authRes = await fetch(`${BASE}/web/session/authenticate`, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ jsonrpc: "2.0", params: { db: DB, login: LOGIN, password: PASSWORD } }),
});
const cookies = (authRes.headers.getSetCookie?.() || []).map((c) => c.split(";")[0]).join("; ");
const authJson = await authRes.json();
if (!authJson.result?.uid) {
  console.error(`check-retry-probe: login as ${LOGIN} failed — is the stack up? ${JSON.stringify(authJson).slice(0, 200)}`);
  process.exit(2);
}
async function rpc(path, params) {
  const res = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Cookie: cookies },
    body: JSON.stringify({ jsonrpc: "2.0", params }),
  });
  return res.json();
}

const row = ((await rpc("/turnstone/bootstrap", {})).result?.sessions || []).find((s) => s.ws_id === WS);
if (!row) {
  const seen = ((await rpc("/turnstone/bootstrap", {})).result?.sessions || []).map((s) => s.ws_id).filter(Boolean);
  console.error(
    `check-retry-probe: ${LOGIN} cannot see ${WS} in /turnstone/bootstrap. It sees: ${seen.join(", ")}.\n` +
    `  The rail is scoped to the caller's OWN sessions (managers included), so the ordinary ` +
    `user's sessions need --login oti-user --password user.`);
  process.exit(2);
  process.exit(2);
}

const before = await rpc("/turnstone/session/get", { session_id: row.id, sync: false });
const turnsBefore = (before.result?.session?.message_ids || before.result?.session?.messages || []).length;

// -- 1. snapshot the workstream, so the restore is byte-faithful -------------
const state = await mock("GET", "/state");
const snapshot = (state.body?.workstreams || []).find((w) => w.id === WS);
if (!snapshot) {
  console.error(`check-retry-probe: the mock does not hold ${WS} — run scripts/dev-up.sh first`);
  process.exit(2);
}
// Re-seed body: the payload keys the seed endpoint accepts, minus the ones the
// store owns (id, timestamps, node). `messages` go back verbatim, so a heal can
// be compared to what was there rather than to what a script thinks should be.
const restore = {
  ws_id: WS,
  kind: snapshot.kind,
  name: snapshot.name,
  title: snapshot.title,
  state: snapshot.state,
  skill: snapshot.skill,
  persona: snapshot.persona,
  model_alias: snapshot.model_alias,
  parent_ws_id: snapshot.parent_ws_id,
  tokens: snapshot.tokens,
  tool_calls: snapshot.tool_calls,
  context_ratio: snapshot.context_ratio,
  activity: snapshot.activity,
  activity_state: snapshot.activity_state,
  messages: snapshot.messages || [],
  ...(snapshot.pending_approval_details?.length
    ? { pending_approval_details: snapshot.pending_approval_details }
    : {}),
};

const seedNow = (await mock("GET", "/requests?limit=1")).body?.requests?.[0]?.seq || 0;

// -- 2. kill it --------------------------------------------------------------
const exp = await mock("POST", `/expire/${WS}`, { reason: "check-retry-probe" });
if (exp.status !== 200) {
  console.error(`check-retry-probe: expire answered ${exp.status}: ${JSON.stringify(exp.body).slice(0, 200)}`);
  process.exit(2);
}

// -- 3/4. fire the sync and heal it inside the retry window ------------------
let reseedDelayMs = null;
let restoreStatus = null;
let watching = true;
const watcher = (async () => {
  while (watching) {
    const log = await mock("GET", `/requests?limit=40&path_prefix=/v1/api/cluster/ws/${WS}`);
    if ((log.body?.requests || []).some((e) => e.seq > seedNow && e.status === 404) && reseedDelayMs === null) {
      const t = Date.now();
      const restored = await mock("POST", "/seed", restore);
      restoreStatus = restored.status;
      reseedDelayMs = Date.now() - t;
    }
    await sleep(10);
  }
})();

const t0 = Date.now();
const syncRes = await rpc("/turnstone/session/get", { session_id: row.id, sync: true });
const elapsedMs = Date.now() - t0;
watching = false;
await watcher;
await sleep(1200);

// -- the answer --------------------------------------------------------------
const finalLog = await mock("GET", `/requests?limit=120&path_prefix=/v1/api/cluster/ws/${WS}`);
const mine = (finalLog.body?.requests || []).filter((e) => e.seq > seedNow);
const detailGets = mine
  .filter((e) => e.method === "GET" && e.path.endsWith(`/${WS}/detail`))
  .map((e) => e.status);

const after = await rpc("/turnstone/session/get", { session_id: row.id, sync: false });
const s = after.result?.session || {};
const turnsAfter = (s.message_ids || s.messages || []).length;

const healed = detailGets.length > 1 && detailGets[detailGets.length - 1] === 200;

console.log(JSON.stringify({
  ws: WS,
  odoo_session_id: row.id,
  sync_elapsed_ms: elapsedMs,
  reseed_took_ms: reseedDelayMs,
  reseed_status: restoreStatus,
  detail_get_statuses: detailGets,
  process_retried: detailGets.length > 1,
  healed,
  turns_before: turnsBefore,
  turns_after: turnsAfter,
  remote_gone: s.remote_gone,
  state: s.state,
  sync_note: s.sync_note || null,
}, null, 2));

const problems = [];
if (!healed) {
  problems.push(
    detailGets.length === 1
      ? `the process made ONE detail GET (${detailGets[0]}) and gave up — it is NOT running the retry code`
      : `detail GETs were [${detailGets.join(", ")}] and the last was not 200`,
  );
}
if (s.remote_gone) problems.push("remote_gone is true — the transcript was cleared");
if (turnsAfter !== turnsBefore) problems.push(`turns changed ${turnsBefore} -> ${turnsAfter}`);
if (EXPECT_TURNS !== null && turnsAfter !== Number(EXPECT_TURNS)) {
  problems.push(`expected ${EXPECT_TURNS} turns, found ${turnsAfter}`);
}
if (syncRes.error) problems.push(`sync returned an error: ${JSON.stringify(syncRes.error).slice(0, 200)}`);

if (problems.length) {
  console.error("\ncheck-retry-probe: FAILED\n  - " + problems.join("\n  - "));
  process.exit(1);
}
console.log(`\ncheck-retry-probe: OK — the running process retried the 404 ([${detailGets.join(", ")}]), healed on attempt 2, and kept ${turnsAfter} turn(s) with remote_gone=false.`);
