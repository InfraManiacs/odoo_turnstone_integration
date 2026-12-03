# Turnstone retained-history behaviour, from SOURCE (OTI-5964)

**Question on the record:** what are Turnstone's real retained-history semantics — TTL/GC,
what `/cluster/ws/{id}/detail` returns for an unknown/expired `ws_id`, what else a 404 can
mean, and what retry/keep-alive the source actually implements. This ticket decides nothing;
it records the facts so the next person does not guess. The owner's decision
(#retry404, #keepalive) stands on its own.

**Source read:** `https://github.com/InfraManiacs/turnstone` (fork of
`turnstonelabs/turnstone`), default branch `dev`, HEAD `36e8d4db`, cloned and read
**2026-12-02**. Every `file:line` below is that tree. No production calls, no mock probing.

**Contrast:** `discoveries/turnstone-docs-retention.md` (OTI-5906, docs-only) found the
OpenAPI spec **silent** on retention/TTL/GC. The source is not silent. The docs also
documented **no** delete-workstream endpoint; the source has a full delete path (§1.3).

---

## 1. Retention / TTL / GC — YES, a real one exists

### 1.1 The mechanism and its knob

- **Setting `session.retention_days`** — int, **default 90**, `min_value=0`, help text:
  *"Days to keep unnamed workstreams (0 = no age pruning; empty unnamed workstreams are
  still removed after a two-hour grace)"* — `turnstone/core/settings_registry.py:169-177`.
  Read at startup as `config_store.get("session.retention_days")`
  (`turnstone/core/config_store.py:110-121` falls back to the registry default when unset).
- **What runs it — startup only, no timer:**
  - Node server boot: `prune_workstreams(retention_days=..., log_fn=print)` under the comment
    *"Prune stale / empty workstreams on startup"* — `turnstone/server.py:6317-6320`.
  - Interactive CLI boot: same call — `turnstone/cli.py:1702-1705`.
  - The background **scheduler does NOT prune workstreams** — it prunes task runs (90 d),
    usage events (90 d) and audit events (365 d) on a ~1 h cadence
    (`turnstone/console/scheduler.py:120, 241-252`), and never touches workstream rows.
    There is **no periodic workstream GC anywhere else in the source** (verified by
    caller search). So a row becomes "expired" only when a prune pass next runs —
    process start or CLI boot — not after a fixed wall-clock age.

### 1.2 What the prune deletes (and what it never touches)

`prune_workstreams_shared` — `turnstone/core/storage/_utils.py:2375-2471`; wrapper
`turnstone/core/memory.py:523-546`; PostgreSQL impl `turnstone/core/storage/_postgresql.py:1030-1046`.

Two categories, both excluding rows with a live owner lease (`_utils.py:2391-2395`) and
`state = 'creating'` (`_utils.py:2415, 2457`):

1. **Orphans** — zero conversation rows, `alias IS NULL`, `updated` older than
   `ORPHAN_PRUNE_GRACE_SECONDS = 2 * 60 * 60` (2 h) — `_utils.py:2372`, predicate
   `_utils.py:2413-2440`.
2. **Stale** — `alias IS NULL`, `updated` older than `retention_days` —
   `_utils.py:2455-2470`. `retention_days <= 0` disables this category only.

**Named (aliased) workstreams are never auto-pruned** — an aliased workstream with zero rows
"lives until explicitly deleted" (`_utils.py:2400-2403`). Retention age is measured on the
`updated` column, so a workstream that keeps being touched is never "stale".

### 1.3 Transcripts: no separate TTL — they go with the row

- Deletion removes the **conversation rows in the same transaction**:
  `conn.execute(sa.delete(conversations).where(conversations.c.ws_id == ws_id))` —
  `turnstone/core/storage/_postgresql.py:1616-1654` (delete at `:1634`), plus config,
  overrides, memory-index snapshots, structured memories, and refcounted attachments
  (`:1618-1633`).
- **No per-message / per-transcript ageing exists in the source.** The only removal of
  conversation rows is the cascade above (verified by search). So "retention on the
  workstream row" **is** "retention on the transcript": a pruned workstream's history is
  gone, and nothing ages out a transcript while its row lives.
- Close is not delete: `close` unloads from memory and keeps storage
  (`docs-retention.md` §2 confirms live); hard delete is
  `POST /v1/api/workstreams/{ws_id}/delete` / the route-proxy delete
  (`turnstone/console/server.py:3017`).

### 1.4 Adjacent windows that are NOT retention (do not confuse them)

- **Idle eviction** — `server.workstream_idle_timeout`, default **120 minutes**, `0` =
  disabled (`turnstone/core/settings_registry.py:404-412`, wired `turnstone/server.py:6717`).
  `mgr.close_idle` runs at `timeout/4` cadence (`turnstone/server.py:5320-5356`); it evicts
  the **session from memory** only. The row + transcript survive and a later detail GET
  lazy-rehydrates (`turnstone/core/session_routes.py:4851-4855`).
- **Stale-create reservation GC** — 2 h grace, 5 min sweep
  (`turnstone/core/session_manager.py:202-204`), only for hidden `state='creating'` rows.
- Auth/JWT/cookie TTLs (`turnstone/core/auth.py:1006-1034, 1474-1491`) govern credentials,
  not history.

---

## 2. `GET /cluster/ws/{id}/detail` for an unknown or expired `ws_id`

Handler `cluster_ws_detail` — `turnstone/console/server.py:1025`; route
`Route("/api/cluster/ws/{ws_id}/detail", cluster_ws_detail)` — `turnstone/console/server.py:17378`
(served on the console's `/v1` surface). The caller path in-source is
`{base}/v1/api/cluster/ws/{ws_id}/detail` (`turnstone/console/coordinator_client.py:2098`).

As the source writes it:

| Case | Status | Body |
|---|---|---|
| Malformed `ws_id` (regex `_VALID_WS_ID_RE`) | **400** | `{"error": "invalid ws_id"}` — `console/server.py:1056-1058` |
| Unknown / expired / pruned `ws_id` (no row) | **404** | `{"error": "workstream not found"}` — `console/server.py:1104-1105` |
| Row exists, caller not owner/creator/member of its private project | **404** | `{"error": "workstream not found"}` (identical) — `console/server.py:1107-1113` |
| Storage read fails | **500** | `{"error": "failed to read workstream (internal error). correlation_id=<8 hex>"}` — `console/server.py:1087-1102` |
| Success (incl. owning node unreachable) | **200** | `{"persisted": <row>, "live": <obj\|null>, "messages": [...]}`; live-merge failure downgrades to `live: null`, never an error status — `console/server.py:1036-1039, 1115-1125` |

Details worth pinning:

- **"Expired" in the source means "row gone"** — pruned (§1), or explicitly deleted. There is
  no separate "expired" state or error body. `get_workstream` returns `None` only when no row
  exists (`turnstone/core/storage/_postgresql.py:1354-1361, 4407-4437` — no state filter).
- **404 is existence-masked by design**: *"404 masks ownership failures (match
  make_detail_handler)"* (`console/server.py:1043`) and *"a permitted admin who isn't the
  owner/creator/member sees a 404, same existence masking as an unknown ws_id below (no
  private-project oracle)"* (`console/server.py:1061-1066`).
- `messages` is tail-N: `?limit=` (canonical) or `?message_limit=` (transitional), default 20,
  clamped `0..200` — `console/server.py:1073-1081`.
- `cluster_ws_detail` does **not** filter `state in {creating, deleted}`; the node-side
  shared handler `make_detail_handler` (`turnstone/core/session_routes.py:4848-4940`) does:
  it 404s missing rows, kind mismatch and `state in {creating, deleted}`
  (`session_routes.py:4917-4924`, and "``mgr.open`` returns None for missing rows, kind
  mismatch, and tombstoned rows — all surface as 404" `:4933-4936`).

---

## 3. Can a 404 mean anything other than "expired/gone"? — YES, several

1. **Existence masking (row exists, caller may not see it).** Identical body
   `{"error": "workstream not found"}` — `console/server.py:1061-1066, 1107-1113`. A 404 from
   `/detail` is **not** proof of "gone".
2. **Routing / ownership miss through the route proxy.** On the `/v1/api/route/*` proxy:
   *"Transparent retry on 404 (at most once): the selected node doesn't have the workstream
   loaded. Refresh membership + overrides and re-route … a node that does not host it answers
   404, never a lease refusal"* — `console/server.py:2973-2981`. And
   *"A 404 may come from stale membership or overrides, so refresh first"* —
   `console/server.py:2650-2653`. So a proxy-path 404 can be a routing miss that **heals on
   one retry**, not a gone workstream. (If the route cannot move, the node's 404 passes
   through unchanged — `console/server.py:2982-3002`.)
3. **Wrong-kind / provisional rows.** Node-side detail 404s with a **per-kind label**:
   `"coordinator not found"` (`console/server.py:17235`) vs `"Workstream not found"`
   (`console/server.py:17294`, `turnstone/server.py:3560, 5849`; label contract
   `turnstone/core/session_routes.py:380-382`) for missing rows, kind mismatch and
   `state in {creating, deleted}` (`session_routes.py:4917-4924`). Asking a
   `/history`/`/export` coord surface for an interactive id gives
   `404 {"error":"coordinator not found"}` — observed live in
   `discoveries/turnstone-docs-retention.md` (OTI-5912 probe).
4. **Coordinator masking on other verbs.** *"an unknown, provisional or invisible
   private-project coordinator answers one 404 before ``admin.coordinator`` is checked, so
   the route reveals nothing about coordinators the caller cannot see"* —
   `console/server.py:2741-2745`; the delete path answers `{"error": "Workstream not found"}`
   for a row that does not exist (`console/server.py:2727-2730, 2766-2767`).
5. **"Node not found"** — same 404 status, different body and meaning, on node-scoped
   endpoints — `console/server.py:1282, 1866, 3434`.
6. **Routing 404 for the wrong server / unmatched path.** `/cluster/ws/{id}/detail` is
   **coord-only** — *"the coord-only surface in the Stage 2 history/detail verb lift"*
   (`turnstone/api/server_spec.py:337-344`); the node server registers **no** `cluster/ws`
   routes (absent from `turnstone/server.py`). The route table has no catch-all and no custom
   exception handler (`console/server.py:17870-17969`, none in `turnstone/server.py`), so an
   unmatched path gets the framework's default plain-text 404 — **source silent** on any
   custom body for that case.
7. **A deployment proxy answering first** — **source silent**. The console proxies node
   UI/API under `/node/{node_id}/...` (`console/server.py:17956-17969`) and relays node
   responses verbatim, SSE keepalives included (`console/server.py:3730-3731`), but nothing
   in the repo models an infra proxy's own error pages in front of Turnstone.

---

## 4. Retry / keep-alive on the client side — what the source actually does

The owner's question ("a proper client that retries instead of a hard fail") is answerable
from the code, and the answer is nuanced: **keep-alive exists; retry-with-backoff does not.**

### 4.1 The Python clients do NOT retry — they hard-fail or degrade

- `CoordinatorClient` builds a plain `httpx.Client(timeout=timeout)` with **no retry
  transport** — `turnstone/console/coordinator_client.py:541`.
- `_post_url` (all mutating ops) is **single-shot**: on transport error it returns
  `{"error": "upstream unreachable: <err>", "status": 0}` — `coordinator_client.py:607-623`.
  That is the "hard fail" behaviour: one attempt, error surfaced to the model, no backoff.
- The `/cluster/ws/{id}/detail` consumer `_fetch_cluster_live` uses a **1.0 s** timeout and
  degrades to `live: null` on `httpx.HTTPError`, non-2xx, or bad JSON —
  `coordinator_client.py:2095-2110` — with a **2 s** per-ws result cache
  (`_LIVE_CACHE_TTL_SECONDS = 2.0`, `coordinator_client.py:292`). Best-effort by design:
  *"an error / non-2xx / missing ``live`` key all fall back to ``None`` so a node outage never
  breaks ``inspect``"* (`coordinator_client.py:2071-2074`).
- **No retry/backoff code exists in `sdk/`, `turnstone/core/mcp_registry.py`, or
  `turnstone/core/rerank.py`** either (searched; zero hits).

### 4.2 The ONE retry in the source: the console route proxy

- On a node's 404: refresh membership, re-route, resend **at most once**
  (`console/server.py:2973-3002`; `_resend_if_route_moved` `:2671-2710`,
  `_prepare_reroute` `:2650-2668`). Unreachable upstream →
  `502 {"error": "upstream node <id> unreachable"}` (`console/server.py:2955-2961`) or
  `502 {"error": "retry node <id> unreachable"}` (`:2710-2718`). **No exponential backoff,
  no second re-route** — the retry is a fixed single re-route.

### 4.3 Keep-alive / heartbeat intervals that ARE in the source

| Mechanism | Interval | Against what window | Cite |
|---|---|---|---|
| SSE keep-alive ping | **5 s** (`EventSourceResponse(..., ping=5)`) | keeps idle SSE connections alive; no idle-close of the stream in source | `turnstone/server.py:1521`, `turnstone/console/server.py:1519` |
| Node → service-registry heartbeat | **30 s** (`await asyncio.sleep(30)` in `_heartbeat_loop`) | **120 s** liveness window (`_NODES_HEARTBEAT_WINDOW_S = 120`; `list_services("server", max_age_seconds=120)`) — ~4 missed beats before a node reads gone | `turnstone/server.py:5580-5607` (tick `:5595`), `coordinator_client.py:1555-1558, 1604`, `turnstone/server.py:2570` |
| Coordinator wait-loop "heartbeat" | **2.0 s** max block between liveness ticks (`WAIT_HEARTBEAT_INTERVAL`) | progress heartbeat emission floor **5.0 s** (`progress_heartbeat_s`) | `coordinator_client.py:76-103, 1385-1394`, `turnstone/core/session.py:24150-24174` |
| Live-block cache on the `/detail` caller | **2.0 s** (`_LIVE_CACHE_TTL_SECONDS`) | bounds staleness of `live` in `inspect` output | `coordinator_client.py:292, 2088-2094` |

**SSE reconnect:** the browser UI uses native `EventSource` auto-reconnect with `Last-Event-ID`
cursor replay (`turnstone/ui/static/app.js:1954-1963`), leaves transient errors to native
reconnect (*"EventSource auto-reconnect handles them"*, `app.js:2093-2101`), and adds a
defensive `_reconnectDeadSSEs()` on `visibilitychange`/`focus`
(`app.js:2724-2751`). **The reconnect backoff itself is browser-native — the source sets no
SSE `retry:` field, so the exact retry interval is source silent.**

**The idle window a client must survive** is a different axis: `server.workstream_idle_timeout`
(default 120 min, §1.4) only evicts memory; row + transcript persist and `/detail`
rehydrates (`session_routes.py:4851-4855`). A dropped connection therefore never costs
history in the source's model.

---

## Summary table

| # | Question | Answer | Key cite |
|---|---|---|---|
| 1 | TTL/GC on workstreams or transcripts? | Yes: `prune_workstreams`, `session.retention_days` default 90 d (0 disables age pruning) + 2 h empty-orphan grace; runs at **startup/CLI only** (no timer); aliased ws never auto-pruned; transcripts deleted only with their row — no separate transcript TTL | `settings_registry.py:169-177`, `server.py:6317-6320`, `storage/_utils.py:2372-2471`, `storage/_postgresql.py:1634` |
| 2 | `/detail` on unknown/expired ws_id? | **404 `{"error": "workstream not found"}`** (`:1104-1105`); malformed id → 400 `invalid ws_id` (`:1058`); visibility-denied row → same 404 (`:1113`); storage failure → 500 + correlation id (`:1101`); node down → 200 with `live: null` | `turnstone/console/server.py:1025-1131` |
| 3 | Other 404 meanings? | Yes: existence masking (`:1113`), routing/ownership miss healed by one re-route (`:2973-2981`), wrong-kind/tombstone with per-kind label (`session_routes.py:4917-4924`), coordinator masking (`:2741-2745`), "Node not found" (`:1282`), framework 404 on wrong server/unmatched path (coord-only surface, `server_spec.py:337-344`); outer-proxy 404s **source silent** | see §3 |
| 4 | Retry/keep-alive on the client? | Keep-alive yes (SSE ping 5 s; registry heartbeat 30 s vs 120 s window; wait heartbeat 2 s vs 5 s emission floor). Retry-with-backoff **no**: Python clients are single-shot hard-fail/degrade (`coordinator_client.py:541, 617-623, 2095-2110`); the only retry is the route proxy's **one** re-route on 404 (`console/server.py:2973-3002`); SSE reconnect interval **source silent** (browser-native) | see §4 |
