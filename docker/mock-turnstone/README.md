# Mock Turnstone server

A stand-in for a Turnstone console, so this addon can be exercised without one.
It is **stdlib only** — no pip install, no requirements file, no vendored
packages — and it performs **no agent work**: no model call, no tool execution,
no timing simulation. It answers the HTTP paths
`addons/turnstone_integration/models/turnstone_client.py` actually calls, with
the response shapes that client parses, and keeps everything in memory.

It exists because the addon has no automated tests and no way to prove
behaviour without a live Turnstone, and because the failure modes that matter
most (an empty message tail, a 200 body containing `{"error": …}`, a create that
returns no `ws_id`) are impossible to trigger against a healthy real server.
See `discoveries/session-persistence-investigation.md` in the project KB for the
shapes that investigation had to simulate by hand — this server is the
reusable version of that stub.

## Run it

```sh
python docker/mock-turnstone/server.py
```

No arguments, no `.env`, no install. It binds `0.0.0.0:8099`, prints the two
lines you need (config summary, then the bound address), and answers:

```sh
curl -H 'Authorization: Bearer mock-token' http://localhost:8099/health
# {"status":"ok","versions":["mock-turnstone/0.1"],"mock":true,...}
```

`python3` and `python` both work; it is written for Python 3.9+ (no match
statements, no third-party imports).

`--help` prints the module docstring and `--version` prints the mock's version.
There are no other flags — everything that shapes behaviour is an environment
variable, because a compose service and a container healthcheck can only pass
env. An unrecognised argument exits 2 with a message rather than being silently
ignored, so a typo does not leave you with a server running the wrong shape.

### In-process, for a test that can import it

`server.py` is importable, and `make_server()` returns a bound-but-not-serving
`HTTPServer`, so a test can run one on an ephemeral port in a background thread
and read back the real port. Configuration is per server, so two mocks with
different tokens can exist in one process:

```python
import sys, threading
sys.path.insert(0, "docker/mock-turnstone")
import server

cfg = server.Config({"MOCK_TURNSTONE_HOST": "127.0.0.1", "MOCK_TURNSTONE_PORT": "0",
                     "MOCK_TURNSTONE_TOKEN": "test-token"})
srv = server.make_server(cfg)
threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                 daemon=True).start()
base_url = "http://127.0.0.1:%d" % srv.server_address[1]
...
srv.shutdown()
```

State is process-wide (`state.STORE`), not per server: two in-process servers
share one store. That is deliberate — the store is the thing a test resets, and
having two would make `state.reset()` ambiguous. An Odoo test case runs in a
different container and uses `POST /v1/api/admin/mock/reset` instead.

## Configuration

All read from the environment **at startup**, so restart after changing one.

| Variable | Default | Meaning |
|---|---|---|
| `MOCK_TURNSTONE_HOST` | `0.0.0.0` | bind address. `0.0.0.0` so an Odoo container can reach it; use `127.0.0.1` to keep it off your network |
| `MOCK_TURNSTONE_PORT` | `8099` | bind port. Deliberately not `8069` (Odoo) |
| `MOCK_TURNSTONE_TOKEN` | `mock-token` | the bearer token **every** request must present (except `/health` when made public, below) |
| `MOCK_TURNSTONE_HEALTH_PUBLIC` | `0` | `1` lets `GET /health` skip the token check, for a container `HEALTHCHECK`. Default keeps health token-protected like everything else |
| `MOCK_TURNSTONE_PERMISSIONS` | 7 mock scopes | comma-separated permissions reported by `/v1/api/auth/whoami`; set it to pretend the token is weaker than it is |
| `MOCK_TURNSTONE_LOG_LEVEL` | `INFO` | one line per request goes to stderr at `INFO`; `WARNING` silences the access log, `DEBUG` adds BaseHTTPRequestHandler's own line |
| `MOCK_TURNSTONE_RETENTION_MAX` | *unset* | keep at most N workstreams, dropping the least recently active first. Unset (the default) means the mock **never forgets** — the behaviour every suite written before OTI-5908 assumes |
| `MOCK_TURNSTONE_RETENTION_AGE_SECONDS` | *unset* | expire a workstream this many seconds after its last write. Unset means no age limit. Both limits may be set; either alone works. `0` counts as unset |
| `MOCK_TURNSTONE_REPLY` | `state.DEFAULT_REPLY` | the assistant text **every** prompt gets, verbatim. This server runs no model, so a reply a test can predict is the only honest one. Set it to prove a transcript assertion is reading configuration and not a constant buried in a handler; a blank value is refused at startup. Two in-process servers can answer differently, which is how the "it really is configuration" claim is testable |

The token is never printed and never logged. Point an Odoo `turnstone.connection`
at this server with base URL `http://mock-turnstone:8099` (compose) or
`http://localhost:8099` (host) — the client appends `/v1/api` itself, so do
**not** include it.

## Authentication and error contract

* Missing or wrong bearer token → **401** `{"error": "missing or invalid bearer token"}`
  with a `WWW-Authenticate` header.
* Unknown path → **404** `{"error": "not found", "path": …}`.
* Known path, wrong method → **405** `{"error": "method not allowed", "allowed": [...]}`
  with an `Allow` header.
* Malformed JSON body → **400** `{"error": "invalid JSON body: …"}`.
* A path declared here whose behaviour belongs to a later ticket → **501**
  `{"error": "not implemented in the mock yet: …", "owner": "OTI-####"}`. 501 and
  not 404 on purpose: the URL is right, the behaviour is not there yet, and the
  body names the ticket that fills it.
* Server-side surprise → **500** `{"error": "mock server error: …"}`.

**Path resolution happens before authentication.** An unknown path answers 404
even with no token; a known one answers 401. The route table is published below,
so this leaks nothing, and it means "unknown path" and "bad token" are each
testable without the other in the way.

Every error body is an object with an `error` key because that is what the Odoo
client looks for when a body arrives at HTTP 200 (`turnstone_session._sync_from_server`
treats such a body as an empty session today — see OTI-5744). Responses are sent
exactly as the handler wrote them: a top-level JSON list stays a list, because
`TurnstoneClient.skills()`/`personas()` branch on `isinstance(data, list)`.

## Implemented paths

Route table as of OTI-5954: **29 of 41 declared paths do something, the rest
answer 501 naming their owner** (all 12 remaining are unclaimed).
`python3 -c "import sys; sys.path.insert(0,'docker/mock-turnstone'); import server;
print(sum(r.implemented for r in server.ROUTES), '/', len(server.ROUTES))"`
recounts it from the source if this line has drifted. The live table is always available from the
running process:

```sh
curl -H 'Authorization: Bearer mock-token' http://localhost:8099/v1/api/admin/mock/routes
```

### Working now

| Method | Path | Notes |
|---|---|---|
| GET | `/health` | **outside** `/v1/api`, which is where the client calls it. Returns `status`, `versions` (printed by `action_test_connection`), `node_id`, `uptime_s`, and a `mock: true` marker |
| GET | `/v1/api/auth/whoami` | `username`, `user_id`, `permissions` (comma-joined, as `action_test_connection` splits it), `auth_type`, `scopes` |
| GET | `/v1/api/admin/skills` | bare JSON **list**. The admin endpoint, not `/skills`, because the public one omits `kind` and kind decides whether a session can delegate |
| GET | `/v1/api/admin/personas` | bare JSON list |
| GET | `/v1/api/models` | `{"models": [...]}`. Inert in the addon today (aliases come from the cluster feed) but the client has the method, so the mock answers it |
| GET | `/v1/api/cluster/overview` | `workstreams`, `nodes`, `states.{idle,thinking,attention,error,closed}`, `aggregate.{tokens,tool_calls,total_tool_calls,total_tokens}` — the keys `turnstone_live.xml` renders |
| POST | `/v1/api/workstreams/new` | **console create, coordinators only.** `name`, `skill`, `persona`, `initial_message`. Returns `ws_id`, `node_id`, `kind`, the rest of the row, and the whole record under `workstream`. There is no `kind` field on this endpoint: send one and you get a coordinator anyway (it is recorded under `meta.kind` so the mistake is visible) |
| POST | `/v1/api/route/workstreams/new` | **proxy create, interactive only.** Accepts `kind` (default `interactive`), `model`, `judge_model`, `client_type` and the auto-approve fields. Refuses `kind: "coordinator"` with a 400 naming the console path. Same response shape as the console |
| GET | `/v1/api/cluster/workstreams` | The cluster feed: `workstreams[]`, `total`, `page`, `per_page`. Query: `page`, `per_page`, `state` (exact), `search` (id/name/title, case-insensitive). Rows carry `id` **and** `ws_id`, `parent_ws_id`, `model_alias` **and** `model`, `node` **and** `node_id`, counters — and **no** transcript |
| GET | `/v1/api/cluster/ws/{ws_id}/detail` | One session of either kind: `persisted` (row: `ws_id`, kind, parent, persona, node, state, title, model), `live` (state, tokens, tool_calls, context_ratio, activity, activity_state, `pending_approval_details`) and `messages` — always present, `[]` when empty. `message_limit` bounds the tail when you ask for one |
| GET | `/v1/api/workstreams/{ws_id}/history` | **A coordinator's transcript**, oldest first: `ws_id`, `messages`, and `cursor`/`handoff_token` (both `null`; they belong to the SSE handoff this mock has none of). `limit` bounds the tail (max 500) |
| GET | `/v1/api/route/workstreams/{ws_id}/history` | The same transcript for an **interactive** session, through its own surface. Identical body |
| POST | `/v1/api/workstreams/{ws_id}/rewind` (+ `/route/` twin) | Drop the last N **user turns** and everything answering them: `{"turns": N}`, clamped to what the session has. Answers `{"status":"ok","dropped":…,"remaining":…}` |
| POST | `/v1/api/workstreams/{ws_id}/send` (+ `/route/` twin) | **A prompt, and its canned reply.** Body `{"message": …}` (required; optional `client_send_id`, `attachment_ids`). Appends **exactly two** rows — the user turn and one assistant turn from `MOCK_TURNSTONE_REPLY` — moves the token counter, and leaves the session `idle`. No model is called and nothing is timed. Answers 1.8.3's `SendResponse` (`status: "ok"`), plus the two appended rows and the post-send counters. A closed session is `409`; a session seeded with `force_approval` parks in `attention` instead of returning to idle; a session armed with `meta.force_queued`/`meta.queue_status` **holds** the message and answers `queued`/`queue_full`/`attachments_busy` with a real `msg_id` (see "Queueing a send") |
| DELETE | `/v1/api/workstreams/{ws_id}/send` (+ `/route/` twin) | **Retract a queued message.** Body is 1.8.3's `DequeueRequest`, `{"msg_id": …}` — required, and the id a `queued` send answered with. Answers 200 `{"status":"removed"}` when the queue had it and 200 `{"status":"not_found"}` when it did not (already dequeued, another workstream's id, never existed). **400** for a missing/blank/non-string `msg_id`. The session's `state` is untouched: removing a message does not stop the turn it was queued behind |
| POST | `/v1/api/workstreams/{ws_id}/approve` (+ `/route/` twin) | **Resolve the pending approval.** Body is 1.8.3's `CoordinatorApproveRequest` / `ApproveRequest`: `approved` (required bool), `feedback`, `always`, `cycle_id`, `call_id`. Answers `ApproveResponse` — `{"status":"ok","cycle_id":<str|null>}` — plus `state`, `resolved`, `approved` and the post-decision pending list, so an assertion needs no second read. The named (or first) cycle leaves `pending_approval_details`; a session with nothing left pending goes `idle` (**including one seeded `thinking`**, which is how `scripts/dev-seed.py` seeds `ws-dev-3`), keeps its departure from `error`/`closed`, and has its activity strings cleared. Approve and deny do the same thing to the record — the verb is only what the agent is told, and there is no agent here. **409 "stale cycle_id"** for a cycle that is not pending (the wording `TurnstoneClient.approve` reads as `already_resolved`), **200 + `cycle_id: null`** when none was pending, 400 for a bad body, 409 on a closed session |
| POST | `/v1/api/workstreams/{ws_id}/cancel` (+ `/route/` twin) | **End the running turn.** Body is 1.8.3's `CancelRequest`, `{"force": <bool>}` — nothing required, and a wholly absent body is accepted. Answers 1.8.3's `CancelResponse` — `{"status":"ok","dropped":{...}}` — plus `ws_id`, `state`, `activity`, `activity_state`, `pending_approval_details`, `queued`, `changed`, `previous_state` and `force` so an assertion needs no second read. State goes `idle`, activity strings are cleared, **every** pending approval cycle is resolved, and a held queue is dropped (reported in `dropped.queued`). The transcript is untouched. A second click on an idle session is a 200 no-op that writes nothing; `error`/`closed` are left in their state. **400** for a non-boolean `force` or malformed JSON. See "Stopping the running turn" above |
| POST | `/v1/api/admin/mock/reset` | **mock only.** Back to the post-startup shape: no workstreams, ids restart at `ws-000001`, catalogue re-seeded, request log cleared |
| GET | `/v1/api/admin/mock/state` | **mock only.** Full state snapshot for assertions |
| POST | `/v1/api/admin/mock/seed` | **mock only.** Create a workstream directly, with any state, transcript, counters and a pinned `ws_id`. `append: true` instead plants `messages` onto an existing `ws_id` |
| POST | `/v1/api/admin/mock/expire/{ws_id}` | **mock only.** Forget one workstream **now**, whatever the policy says — so a test can kill a session mid-conversation. Deletes it, so every read surface answers `404 {"error": "workstream not found"}`. Body is optional: `{"reason": "..."}` for the tombstone. **404** for an id the store does not hold |
| GET | `/v1/api/admin/mock/retention` | **mock only.** `current` (the policy in force), `startup` (what the server was launched with, which `reset()` restores), and `expired` (the tombstone log) |
| POST | `/v1/api/admin/mock/retention` | **mock only.** Change the policy at runtime: `max_workstreams`, `age_seconds`, `sweep` (default true). A field left out keeps its value; `null`/`0` turns that limit off. `400` for a negative or unknown field |
| GET | `/v1/api/admin/mock/requests` | **mock only.** The request log: method, path, query, status, ms, truncated body |
| GET | `/v1/api/admin/mock/routes` | **mock only.** The route table above, live from the running process, with `implemented` and `owner` per entry |

### Declared, answering 501 until their ticket lands

Path shapes are fixed here now so a later ticket adds behaviour instead of
reshaping URLs. The `owner` in the 501 body is the ticket.

| Method | Path | Owner |
|---|---|---|
| GET | `/v1/api/admin/schedules` | unclaimed — Schedules screen, no ticket yet |
| GET | `/v1/api/admin/schedules/{task_id}/runs` | unclaimed |
| POST | `/v1/api/workstreams/{ws_id}/retry` (+ `/route/`) | unclaimed |
| POST | `/v1/api/workstreams/{ws_id}/close` (+ `/route/`) | unclaimed |
| GET | `/v1/api/workstreams/{ws_id}/children` | unclaimed — coordinator-only in Turnstone; `_children()` reads the cluster feed instead |
| GET/POST/DELETE | `/v1/api/workstreams/{ws_id}/attachments[...]` | unclaimed — coordinator-only, multipart upload |

"Unclaimed" means no ticket in story OTI-698 declares it yet. If a test needs
one, say so on the harness ticket rather than adding a silent path here.

## Transcripts (OTI-5736)

A session's conversation is `record["messages"]`, oldest first, and it comes
back from three places that all read the same list: `detail` under `messages`,
`history` on the session's own surface, and the seed/plant helpers. A session
with no turns holds `[]` — never `null`, never a missing key — because
`detail.get("messages") or []` cannot tell "absent" from "empty" and a missing
key is how a real sync wipes a good mirror.

### The message shape

Every row is normalised by `state.normalise_message()` on the way in — whatever
wrote it (a create's `initial_message`, a seed, a plant, a rewind survivor), so
there is exactly one spelling and a test cannot pass against a shape the addon
does not parse:

| Key | Always | Notes |
|---|---|---|
| `role` | yes | `user` / `assistant` / `tool` / `system`. Anything else is **refused**, not stored: `turnstone_message._render` silently *skips* an unknown role, so accepting one would make a seeded turn vanish from the mirror with no error anywhere |
| `content` | yes | A string, or a list of `{"type":"text","text":…}` parts. A bare string inside a part list is wrapped into a part, because the parser reads `part.get("text")` and would otherwise read the turn as `""` |
| `timestamp` | yes | Epoch seconds by default (stepping 1 ms per row so an untimed fixture still reads in order), or a value you supply. The addon ignores it; a chat UI shows one |
| `tool_calls` | when present | Canonical OpenAI: `[{"id","type":"function","function":{"name","arguments"}}]` with `arguments` a **JSON string**. A loose `{name, arguments}` is upgraded and a dict `arguments` is dumped, because `turnstone_session._sync_linked_records` json.loads the string to find the model name it links the call to |
| `tool_call_id` | on a `tool` result | `call_id` is accepted on input and normalised to `tool_call_id`, the spelling both parsers prefer |

The body key is `content`, not `text`: `turnstone_message._render` reads
`msg.get("content")`. `text` works as an input alias and is never written.

```sh
T='Authorization: Bearer mock-token'; B=http://localhost:8099

# A console create makes a COORDINATOR (see the split below), so plant and read
# it on the console path. For an interactive session use
# /v1/api/route/workstreams/new and the /route/ twins instead.
curl -X POST -H "$T" $B/v1/api/workstreams/new -d '{"name":"Planted"}'

# Plant a transcript on a session you already created
curl -X POST -H "$T" $B/v1/api/admin/mock/seed \
  -d '{"append":true,"ws_id":"ws-000001","messages":[
        {"role":"user","content":"hello"},
        {"role":"assistant","content":"canned",
         "tool_calls":[{"name":"odoo_create","arguments":{"model":"res.partner"}}]},
        {"role":"tool","content":"{\"id\": 7}","call_id":"call-1-0"}]}'

curl -H "$T" $B/v1/api/workstreams/ws-000001/history     # the same rows detail carries
curl -X POST -H "$T" $B/v1/api/workstreams/ws-000001/rewind -d '{"turns":1}'
# {"dropped":3,"remaining":0,"turns":1,"status":"ok","ws_id":"ws-000001"}
```

### Grounded in the real server, not guessed

The paths, the `limit`/`turns` parameters and the two response shapes were read
from the published `openapi.json` of a real Turnstone 1.8.3 (it is served
without auth), so the mock cannot quietly model an API that does not exist:
`WorkstreamHistoryResponse` = `{ws_id, messages, cursor, handoff_token}`,
`RewindRequest` = `{turns}` and `StatusResponse` = `{status}`.

Two deliberate divergences, both about the harness being *more* useful than the
real server, and both recorded where they live in the code:

* **The tail defaults to the whole transcript.** The real `detail` defaults to
  `message_limit=20` and `history` to `limit=100`. A silent 20-row default would
  truncate exactly the fixtures this mock exists to serve, so a tail is applied
  only when you ask for one. OTI-5740 owns reproducing the bounded tail as a
  *failure mode*, on purpose.
* **`history` answers on both surfaces.** 1.8.3's spec lists the console path
  only. The route twin exists so an interactive session's transcript is
  readable at all; the pairing is still decided in `resolve_session`, so the
  console path refuses an interactive session exactly as before. If OTI-5763
  confirms interactive history is only served through cluster detail, the twin
  should be withdrawn rather than kept for symmetry.

### Rewind is how a transcript gets shorter

`rewind` drops the last N **user turns** and everything answering them — it
finds the Nth `user` row from the end and truncates there, rather than deleting
the last N rows, which would leave half a turn behind. `turns` is clamped to
what the session has, exactly as the real endpoint documents. This exists
because a mirror that only ever grows cannot be shown to follow the server:
OTI-5744's guards are written against a shorter list that is not a prefix of
ours, and a test needs to cause one on demand.

The status body also carries `dropped` and `remaining`, which the real server
does not send — additive on a response nothing parses strictly, so an assertion
can say "three rows went, none left" without a second read.

## Creating workstreams, and the split at creation time

Two endpoints, two surfaces, two handlers — the same split as above, decided
once per surface rather than again per request:

| Endpoint | Makes | Takes |
|---|---|---|
| `POST /v1/api/workstreams/new` (console) | a **coordinator**, always | `name`, `skill`, `persona`, `initial_message` — no `kind`, no `model`, **no `resume_ws`** |
| `POST /v1/api/route/workstreams/new` (proxy) | an **interactive** session | `kind` (default `interactive`), `model`, `judge_model`, `client_type`, `auto_approve`, `auto_approve_tools`, `name`, `skill`, `persona`, `initial_message`, **`resume_ws`**, `resume_ws_exact` |

```sh
T='Authorization: Bearer mock-token'; B=http://localhost:8099

# A coordinator. Note there is no kind field to get wrong.
curl -X POST -H "$T" $B/v1/api/workstreams/new \
  -d '{"name":"Coord","skill":"mock-coordinator","initial_message":"plan the work"}'
# {"ws_id":"ws-000001","node_id":"node-mock-1","kind":"coordinator",...}

# An interactive session, which is the only kind the proxy can make.
curl -X POST -H "$T" $B/v1/api/route/workstreams/new \
  -d '{"kind":"interactive","name":"Session","model":"mock-model","client_type":"web"}'

# Asking the proxy for a coordinator is a 400 that names the right endpoint.
curl -X POST -H "$T" $B/v1/api/route/workstreams/new -d '{"kind":"coordinator"}'
# {"error":"kind 'coordinator' cannot be created through the routing proxy",
#  "detail":"coordinator workstreams must be created on the console via POST /v1/api/workstreams/new"}
```

Both answer **201** with `ws_id` and `node_id` at the top level, because that is
literally what `turnstone_session._ensure_started` writes onto the Odoo row — a
create response without `ws_id` is failure mode 1 in the persistence
investigation (the user's message silently goes nowhere), so the mock never
produces one. Everything the endpoint cannot act on (`client_type`,
`judge_model`, the auto-approve lists) is kept on the record under `meta`, so
"what did Odoo ask for" is answerable without pretending the mock honours it.

`initial_message` becomes the first **user** turn of the stored transcript, and
this server answers it with the same canned reply a `send` does — because the
addon's *first* message goes through this endpoint, not through `/send`
(`action_send` → `_ensure_started(first_message=…)`). A create with no reply
would leave every session's opening prompt unanswered while every later message
got one. The state stays `idle`: there is nothing to wait for, so it will not
claim to be `thinking` about a reply that already arrived.

### Resuming: `resume_ws` forks an existing workstream (OTI-5939)

```sh
T='Authorization: Bearer mock-token'; B=http://localhost:8099

# Arrange a closed conversation with a real transcript.
curl -X POST -H "$T" $B/v1/api/admin/mock/seed \
  -d '{"kind":"interactive","ws_id":"ws-source","state":"closed","persona":"researcher","skill":"ask-the-desk","messages":[{"role":"user","content":"what changed?"},{"role":"assistant","content":"two things"}]}'

# Fork it. A NEW workstream holds the transcript; the source is untouched.
curl -X POST -H "$T" $B/v1/api/route/workstreams/new \
  -d '{"resume_ws":"ws-source","resume_ws_exact":true,"ws_id":"ws-fork-1"}'
# {"ws_id":"ws-fork-1","resumed":true,"message_count":2,
#  "routing_strategy":"resume","resume_ws":"ws-source","state":"idle",...}

# An id the store does not hold is 404, which is what "Turnstone has forgotten it" answers.
curl -X POST -H "$T" $B/v1/api/route/workstreams/new -d '{"resume_ws":"ws-gone"}'
# {"error":"workstream not found","ws_id":"ws-gone"}
```

The fork copies the source's **transcript, persona, skill and model alias**, and
it starts `idle` — a fork of a closed source that started `closed` would be
unusable, which is the opposite of the point. What it deliberately does **not**
copy is `parent_ws_id` (the real server leaves it `null` on a fork, so a test
must not lean on a back-pointer that does not exist), `meta`, approvals, activity
or the source's live state; and it never writes to the source, which stays
`closed` exactly as OTI-5937 measured.

The three response fields `resumed`, `message_count` and `routing_strategy` are
there so a client can confirm a fork from the create response alone, without a
second read of the new workstream — they are what OTI-5937's probe recorded on
1.8.3.

A `ws_id` pinned on a fork make a repeat **409** instead of a second workstream,
which is how the addon's resume survives a transaction Odoo re-runs
(`TurnstoneSession._resume_ws_id`). `resume_ws_exact` is accepted and recorded
under `meta` but changes nothing here: this store resolves ids and nothing else,
so there is no alias or prefix resolution for it to disable.

## Prompts, replies, and the approval switch (OTI-5738)

```sh
T='Authorization: Bearer mock-token'; B=http://localhost:8099

# Create the session first (an interactive one, so it is read on the /route/ path)
curl -X POST -H "$T" $B/v1/api/route/workstreams/new -d '{"name":"Prompted"}'
# {"ws_id":"ws-000001",...}

# A prompt. The reply is the SAME every time: this server calls no model.
curl -X POST -H "$T" $B/v1/api/route/workstreams/ws-000001/send \
  -d '{"message":"what changed today?"}'
# {"status":"ok","deferred":false,"ws_id":"ws-000001",
#  "turns":[{"role":"user","content":"what changed today?",...},
#            {"role":"assistant","content":"<MOCK_TURNSTONE_REPLY>",...}],
#  "message_count":2,"tokens":24,"tool_calls":0,"state":"idle",
#  "pending_approval_details":[]}
```

A send appends **exactly two** rows — the user turn and one assistant turn read
from `MOCK_TURNSTONE_REPLY` — and moves `tokens` by a deterministic estimate of
both (four characters per token, never zero). It does **not** move `tool_calls`:
this server executes no tool, and a counter that went up would be the mock
claiming work it did not do. The session is back to `idle` in the same locked
write, so a chat that polls `detail` right after a send sees a finished exchange
rather than a spinner. `state.send_turn()` does both rows, the counters and the
state under one lock: a poll can never catch a user row whose reply and token
count have not arrived, which is a half-turn the real server does not expose.

`attachment_ids` is accepted and answered as **dropped**
(`dropped_attachment_ids`), because no upload path exists in this mock yet — no
id a caller can name is one this server holds, and pretending to attach it would
be the harness lying about a turn.

### Forcing an approval, for approval-path tests

An approval is something this server will never produce on its own (there is no
tool to gate), so it has to be arranged. Put a session into approval mode, then
send:

```sh
# Either at seed time...
curl -X POST -H "$T" $B/v1/api/admin/mock/seed \
  -d '{"kind":"interactive","ws_id":"ws-approval","force_approval":true}'

# ...or on a session that already exists
curl -X POST -H "$T" $B/v1/api/admin/mock/seed \
  -d '{"append":true,"ws_id":"ws-approval","force_approval":true}'

curl -X POST -H "$T" $B/v1/api/route/workstreams/ws-approval/send \
  -d '{"message":"delete that partner"}'
curl -H "$T" $B/v1/api/cluster/ws/ws-approval/detail
# live.state == "attention"
# live.pending_approval_details == [{"cycle_id":"cycle-mock-1",
#   "items":[{"func_name":"mock_write",...}]}]
```

The switch is on the **session** (recorded under `meta.force_approval`), not on
the send body, deliberately: adding a field to `POST .../send` would make a body
the real server rejects, so a test could pass against an API Turnstone does not
have. In-process, the same thing is `state.STORE.force_approval(ws_id)` and
`state.STORE.clear_approval(ws_id)`; `state.STORE.send_turn(ws_id, text,
force_approval=True)` gates a single turn without changing the session.

**Resolving one is `POST .../approve`** (OTI-5934), or `state.STORE.resolve_approval(ws_id,
approved, cycle_id=…)` in-process:

```sh
curl -X POST -H "$T" $B/v1/api/workstreams/ws-approval/approve \
  -d '{"approved":true,"cycle_id":"cycle-mock-1"}'
# {"status":"ok","cycle_id":"cycle-mock-1","state":"idle",...}
curl -H "$T" $B/v1/api/cluster/ws/ws-approval/detail
# live.state == "idle", live.pending_approval_details == []

# A second click on the same cycle is the real server's stale-cycle 409, which
# TurnstoneClient.approve reports as {"already_resolved": true}:
curl -X POST -H "$T" $B/v1/api/workstreams/ws-approval/approve \
  -d '{"approved":true,"cycle_id":"cycle-mock-1"}'
# HTTP 409 {"error":"stale cycle_id: cycle-mock-1 is not pending on ws-approval"}
```

`approved: false` (Deny) resolves the cycle the same way. That is not a
simplification: a real server records the decision either way and stops waiting,
and nothing in the session's *observable* state distinguishes approve from deny —
the difference is what the agent is told, and this server has no agent to tell.
A mock that left a denied session in `attention` would leave the prompt on
screen forever.

The forced payload is shaped like the real `PendingApprovalDetail` from 1.8.3's
spec — an envelope per cycle with the tool call nested under `items[]` — because
`turnstone_session._flatten_approvals` reads `cycle_id` from the envelope and
`func_name`/`preview` from the item. A flat list would open the approval panel
with no tool name in it.

## Queueing a send, for queue-path tests (OTI-5954)

A send while the agent is working is **queued**, not dispatched, and 1.8.3 gives
that five answers. This mock can produce every one of them on demand, and does
produce none of them unless asked: an unarmed session answers `ok` exactly as it
always has, so every suite written before this ticket is unaffected.

**Why this exists.** Until OTI-5954 the mock answered `status: "ok"`,
`deferred: false`, `msg_id: null` for every send and put the session straight
back to `idle`, and `DELETE .../send` was a 501 stub. A queue UI built against
that passes its tests while showing nothing — `discoveries/live-agent-state.md`
§2.5 recorded it as the blocker for every queue ticket.

```sh
T='Authorization: Bearer mock-token'; B=http://localhost:8099

# Arm a session: it is WORKING, and its sends will be queued.
curl -X POST -H "$T" $B/v1/api/admin/mock/seed \
  -d '{"kind":"interactive","ws_id":"ws-q","state":"thinking",
       "meta":{"force_queued":true}}'

curl -X POST -H "$T" $B/v1/api/route/workstreams/ws-q/send \
  -d '{"message":"and November too"}'
# {"status":"queued","deferred":false,"msg_id":"msg-000001","turns":[],
#  "state":"thinking","queued":[{...}]}
#   -- nothing in the transcript, the session is still working, msg_id is real

# Take it back (1.8.3's DequeueRequest: msg_id is REQUIRED)
curl -X DELETE -H "$T" $B/v1/api/route/workstreams/ws-q/send \
  -d '{"msg_id":"msg-000001"}'
# {"status":"removed",...}
curl -X DELETE -H "$T" $B/v1/api/route/workstreams/ws-q/send \
  -d '{"msg_id":"msg-000001"}'
# {"status":"not_found",...}   -- 200, not 404: the queue simply does not have it

# Or let the turn finish, and watch the queue dispatch.
curl -X POST -H "$T" $B/v1/api/admin/mock/queue/ws-q/release
# {"released":1,"state":"idle","turns":[{"role":"user",...},
#  {"role":"assistant",...}]}
```

### The arm: `meta.force_queued` or `meta.queue_status`

Both are recorded on the **session** by `POST /v1/api/admin/mock/seed` (or its
`append: true` form), never on the send body — the same rule as
`force_approval`, and for the same reason: a field in `POST .../send` would be a
body the real server rejects.

| `meta.queue_status` | `SendResponse` | Held? | What it means |
|---|---|---|---|
| *(unset)* | `ok`, `deferred: false`, `msg_id: null` | no | the default; identical to every earlier version of this mock |
| `"queued"` | `queued`, `deferred: false`, `msg_id` | yes | folded into the live turn's interjection queue |
| `"deferred"` | `queued`, **`deferred: true`**, `msg_id` | yes | the deferred-send list — a *different* promise, and the one a slash-command window produces |
| `"queue_full"` | `queue_full`, `msg_id` | yes | "back off and retry" — nothing was dispatched |
| `"attachments_busy"` | `attachments_busy`, `msg_id` | yes | files cannot ride a queued turn |
| `"auto"` | `queued`, `msg_id` | then released | the whole path in one request: enqueued, then dispatched |

`meta.force_queued: true` is the shorthand for `queue_status: "queued"`, and a
`queue_status` wins over it — so `force_queued: true, queue_status: "queue_full"`
is `queue_full`, and `queue_status: "ok"` clears the arm without a reseed. An
unrecognised value is a **400** naming the ones it accepts.

**A held message does not touch the transcript and does not move the session.**
That is the point: `state` stays whatever it was (`thinking`), `activity` stays,
and a poll of `/detail` shows the turn still running with the same turns it had.
A mock that appended the turn "helpfully" would let a client that ignores
`status` pass every test.

`queue_full` and `attachments_busy` still come back with a real `msg_id` and the
message really is on the mock's queue: 1.8.3 tells the client to retry, and a
test of that retry needs something to retract. A client that leaves the message
with its sender is equally well modelled — nothing in the *session* says it was
accepted.

### Taking one back: `DELETE .../send`

`DequeueRequest` is `{"msg_id": "..."}` and `msg_id` is **required**. Both
answers are 200: `{"status": "removed"}` when the queue had that id, and
`{"status": "not_found"}` when it did not — an id already dequeued, an id from
another workstream, an id that never existed. `not_found` is not an error; it is
"it is not going to be sent", which is what a second click on Remove means.
A missing, blank or non-string `msg_id` is **400**.

This matters beyond the fixture: `TurnstoneClient.cancel_queued` sends `{}`
today, which the real API refuses (OTI-5947 §2.4). The 501 stub hid that, because
a client bug against a stub looks exactly like a stub. Now it answers 400, which
is the truth.

### Releasing the queue

`POST /v1/api/admin/mock/queue/{ws_id}/release` is the end of the running turn,
on demand. It exists because "arrives when the current step finishes" is half
the promise and an untestable half without it.

* **Interjections coalesce.** Two messages queued with `queue_status: "queued"`
  land as **one** user row, joined by `"\n\n"` — exactly what OTI-5828 measured
  a real server doing with two follow-ups. A UI that promises "queued" has to
  be tested against that merge, because one-row-per-message is a transcript the
  real server cannot produce.
* **Deferred messages do not.** Each is dispatched as an ordinary send of its
  own, in queue order, after the interjections — 1.8.3 says a deferred send
  "dispatches as an ordinary full-fidelity send afterwards — it is NOT in a live
  turn's interjection queue".
* The session goes `idle` and its activity strings clear, in the same locked
  write as the transcript. Nothing held is `released: 0`, not an error.

In-process the same three operations are `state.STORE.enqueue(ws_id, text,
status=..., deferred=...)`, `state.STORE.dequeue(ws_id, msg_id)` and
`state.STORE.release_queue(ws_id, reply=...)`; `state.STORE.queue(ws_id)` reads
what is held. `tests/test_mock_queue.py` (repo root, no Docker) drives all three
and is the place to look when editing `state.py`.

### What the queue does not pretend to be

There is **no HTTP endpoint that lists a workstream's queue** — 1.8.3 publishes
none, so adding one would be a shape a suite could assert against that no real
server answers. The send and dequeue responses carry an additive `queued` array
for assertions; **`client_send_id` is echoed and held** with each entry, but
`priority` is `null` rather than invented, because nothing here has an opinion
about relative priority.

---

## Stopping the running turn: `POST .../cancel` (OTI-5961)

The last of the five turn-control paths. `cancel`, `retry` and `close` were all
501 stubs; `cancel` is the one whose absence had a **user-visible** cost rather
than a test-visible one. The chat's Stop button had never produced its success
branch ("Stopped. The agent is no longer working on that turn.") against any
server the project can reach, because every cancel answered 501 — so review
OTI-5952 could verify only the failure branch.

### What 1.8.3 actually says — quoted

Read from `https://turnstone.cloud.avware.io/openapi.json` on 2026-12-02, no auth.
**The spec is not silent on this path**, which is why the response envelope here
is copied rather than invented:

```
POST /v1/api/workstreams/{ws_id}/cancel          (tag: Coordinator)
  summary: "Cancel in-flight generation on the coordinator session"
  description: "Cooperatively stops the active generation and resolves every
    pending approval cycle. Set ``force=true`` to retire a stuck worker
    immediately. The response includes a redacted snapshot of work dropped by
    the cancellation."
  requestBody: required FALSE
  responses: 200, 403, 404, 503

POST /v1/api/route/workstreams/{ws_id}/cancel   (tag: Routing)
  summary: "Proxy cancel to routed node"          (no description)
  requestBody: required TRUE
  responses: 200, 400, 404, 502, 503

CancelRequest
  force   boolean, default false
          "Force cancel: abandon the stuck worker thread immediately. Use when
           cooperative cancel has not resolved within a few seconds."

CancelResponse
  status  string, default "ok"        "Request outcome"
  dropped object, open                "Best-effort, credential-redacted snapshot
          of pending work affected by cancellation; keys are omitted when not
          observable"
```

Note the schema is **`CancelResponse`**, not `StatusResponse`.

### What that settles, and what it does not

**From the spec (not assumed):**

* the response is `CancelResponse`: `{"status": "ok", "dropped": {...}}`;
* the status word is `ok` — the schema's own default, and the only value it names;
* a cancel **resolves every pending approval cycle** — stated outright in the
  coordinator description, so a session parked on an approval needs no guess;
* `force` exists, is a boolean, and defaults to false;
* nothing in `CancelRequest` is required, and the coordinator path's whole body
  is optional.

**This mock's assumptions (the spec says nothing about them):**

| Question | The mock's answer | Why |
|---|---|---|
| Which `state` after a cancel? | `idle` | The spec enumerates states only as the cluster feed's *filter* (`running`, `thinking`, `attention`, `idle`, `error`); there is no `stopped`/`cancelled` anywhere in the 450 KB document. `idle` is in that set, is what a session is in when a turn is over, and is a `SETTLED_STATE` in `turnstone_chat.js` — so `agentIsWorking()` is false and the client takes the **success** branch of `acknowledgeStop`, which is the whole point of the ticket |
| What happens to a held interjection queue? | **Dropped**, and reported in `dropped.queued` | The conservative reading: the queue dies with the turn it was queued behind, rather than surviving to be delivered by a turn that no longer exists. Also see the divergence table |
| A cancel on an already-`idle` session? | `200 {"status": "ok"}`, nothing written | `CancelResponse` has no `not_running` vocabulary (unlike `DequeueRequest`'s two documented 200s). The request's intent — "end the turn" — is satisfied: there is none. Nothing is written, not even `updated_at`, so a second click is observably a no-op |
| A cancel on `error` or `closed`? | `200`, state left as it was, activity cleared | Neither has a turn in flight. Flipping either to `idle` would be the mock claiming a recovery nobody asked for |
| The 403 the console path declares? | **Not produced** | It is an authorization refusal, and this mock has one bearer token and no per-workstream grants — the same gap as the existing "no auth beyond one bearer token" row |

### What moves, in one locked write

```sh
T='Authorization: Bearer mock-token'; B=http://localhost:8099

curl -H "$T" -X POST "$B/v1/api/admin/mock/seed" \
  -d '{"kind":"interactive","ws_id":"ws-stop","state":"thinking","activity":"Reading invoice lines"}'

curl -H "$T" -X POST "$B/v1/api/route/workstreams/ws-stop/cancel" -d '{}'
# 200 {"status":"ok","dropped":{},"ws_id":"ws-stop","state":"idle",
#      "activity":"","activity_state":"","pending_approval_details":[],
#      "queued":[],"changed":true,"previous_state":"thinking","force":false}
```

* `state` -> `idle` (any working state: `thinking`, `running`, `attention`, `busy`,
  or anything a future server invents);
* `activity` and `activity_state` -> `""`. Not cosmetic: `agentIsWorking` reads
  them as a tiebreaker, so a stale "Reading invoice lines" on an idle session
  would send the browser down the **failure** branch against a cancel that
  succeeded;
* `pending_approval_details` -> `[]` — every cycle, not the one `resolve_approval`
  would resolve. Nothing is resumed and no decision is recorded: they simply stop
  being pending, which is what the spec's sentence says happens;
* `queue` -> `[]`, the dropped entries listed in `dropped.queued`;
* the **transcript is untouched.** A cancel ends a turn; it does not un-say what
  was already said. No cancellation marker row is appended — 1.8.3's history
  mentions markers "when present", and this mock has no live generation that
  could leave one behind.

`force` is accepted and validated (`{"force": "true"}` is a 400) and changes
nothing: the spec uses it to abandon a stuck *worker thread*, and this server has
no worker and no cooperative phase, so both modes land on the same end state. It
is echoed on the response so a test can see which mode it asked for.

The additive extras on the body (`ws_id`, `state`, `activity`,
`activity_state`, `pending_approval_details`, `queued`, `changed`,
`previous_state`, `force`) exist for the same reason `send` returns its turns: an
assertion should not need a second request, and the client ignores this body
entirely (`TurnstoneClient.cancel` returns it; `action_cancel_generation`
re-reads detail).

**Off by default in the only sense that matters: cancel changes nothing unless a
test calls it.** Unlike the queue arm there is no switch to leave off — a handler
existing cannot alter a suite that never reaches the path.

In-process the same operation is `state.STORE.cancel(ws_id, force=False)`.
`tests/test_mock_cancel.py` (repo root, no Docker) drives every branch above and
is the place to look when editing `state.cancel`.

## Listing and detail

```sh
curl -H "$T" "$B/v1/api/cluster/workstreams?per_page=50&page=1"
curl -H "$T" "$B/v1/api/cluster/workstreams?state=attention"
curl -H "$T" "$B/v1/api/cluster/workstreams?search=coord"
curl -H "$T" $B/v1/api/cluster/ws/ws-000001/detail
```

`per_page` and `page` are applied **after** `state` and `search`, so `total` is
how many workstreams match rather than how many the page holds. Order is
creation order, oldest first, which is the order ids are handed out in — an
assertion can name a position instead of sorting. A page past the end is an
empty list with a correct `total`, not a 404.

Feed rows are summaries: `id` and `ws_id` both carry the id, `model_alias` and
`model` both carry the alias, `node` and `node_id` both carry the node, because
the addon reads one spelling in `turnstone_session._children` and the other in
`controllers/main.py`. `messages` is deliberately absent from a row — 200 rows
of transcript would be enormous, and detail is where the transcript lives.

Detail is the one endpoint that answers for **either** kind (it is how the addon
reads an interactive session, whose history lives on its node and not on the
console). `messages` is present and `[]` when there are no turns: a missing key
is what makes the Odoo client treat a healthy session as an empty conversation
and wipe its mirror, so the mock never omits it.

## Retention: making the mock forget (OTI-5908)

**Off by default, and it is the mock's own invention — read the caveat first.**

A mock that never forgets cannot test a client that has to survive the server
forgetting, so the mock can be told to forget. Two independent limits:

```sh
# keep only the 50 most recently written workstreams
MOCK_TURNSTONE_RETENTION_MAX=50 python docker/mock-turnstone/server.py

# forget anything nobody has written to for ten minutes
MOCK_TURNSTONE_RETENTION_AGE_SECONDS=600 python docker/mock-turnstone/server.py
```

With neither set (the default) `sweep()` returns on its first line and no
workstream is ever removed — criterion 4 of OTI-5908 is that existing suites
keep passing, so OFF has to be *exactly* the old behaviour and nothing else.

### What an expired workstream looks like

It is **deleted**, so every read surface answers it the way a real server answers
an id it does not hold:

```sh
curl -H "$T" $B/v1/api/cluster/ws/ws-000002/detail
# 404 {"error": "workstream not found", "ws_id": "ws-000002"}
curl -H "$T" $B/v1/api/route/workstreams/ws-000002/history
# 404 {"error": "workstream not found", "ws_id": "ws-000002"}
curl -X POST -H "$T" $B/v1/api/route/workstreams/ws-000002/send -d '{"message":"hi"}'
# 404 {"error": "workstream not found", "ws_id": "ws-000002"}
```

**The 404 is the whole point, and it is the opposite of an empty transcript.**
`turnstone_session.sync_from_server` clears the mirror and records
`remote_gone` only on a 404; on a 200 with `messages: []` it treats the
conversation as still intact and simply empty. A mock that expired a workstream
by emptying it would leave a mirror looking healthy over a conversation that no
longer exists — the exact class of bug this mock exists to be able to reproduce.
So expiry deletes.

### What is observed on a real server, and what is invented

Read this before writing a test on top of retention.

| Claim | Status |
|---|---|
| An id the server does not hold answers `404 {"error": "workstream not found"}` on detail, and `404 {"error": "coordinator not found"}` on a console history read for an interactive row | **Observed** on Turnstone 1.8.3 (OTI-5906, OTI-5912) |
| Turnstone expires a workstream after some TTL / count, and *then* answers 404 | **Not observed anywhere.** 1.8.3's published API has no workstream TTL, GC, prune or purge at all (OTI-5906 searched the whole spec), and the only removal-ish behaviour found was `POST .../close`, which is a **soft** close: the row goes `state=closed`, drops out of the live cluster list, and its transcript **stays readable** through `/detail` and `/saved` (OTI-5912 probed it live) |
| Least recently active is what falls off when a cap is exceeded | **Hypothesis.** `/v1/api/workstreams/saved` returned exactly 100 rows with the newest at the head (OTI-5911), consistent with the oldest falling off the tail — two observations, not a proven clamp |

So: **the mock reproduces the answer a real server gives for a workstream that
is not there; it invents the reason it is not there.** A durability test written
against this mock proves "the client survives a 404", which is real and is the
thing that matters. It does **not** prove the real server will ever produce that
404 on its own — nothing currently says it will. If Turnstone grows a documented
retention window, this section becomes a conformance statement instead of a
caveat, and the policy's shape should be re-derived from it rather than assumed.

Two smaller consequences worth knowing:

* **A read does not keep a workstream alive.** `updated_at` is a last-*write*
  stamp, so polling `/detail` will not save a session from the age limit. That is
deliberate — a client polling a forgotten session is exactly what must notice
  it is gone — but it means `age_seconds` is measured from the last send, not the
  last look.
* **A create is what enforces the cap**, in the same lock as the write, so a
  caller never sees one workstream more than the policy allows. Age expiry is
  swept at the start of every request, before the route is resolved, so an
  expired row cannot be served by the request that expires it.

### On-demand expiry, and the tombstone log

A policy cannot express "kill *this* one mid-conversation", which is what a
durability test actually wants, so there is a control endpoint for it. It works
with retention OFF:

```sh
# Kill ws-000001 now; every read surface 404s from the next request on.
curl -X POST -H "$T" $B/v1/api/admin/mock/expire/ws-000001 -d '{"reason":"durability test"}'
# {"ws_id":"ws-000001","expired":true,"status":"ok","reason":"durability test",
#  "kind":"interactive","message_count":4,...}

# The same thing at runtime, without restarting the server.
curl -X POST -H "$T" $B/v1/api/admin/mock/retention -d '{"max_workstreams":2}'
curl -H  "$T" $B/v1/api/admin/mock/retention
# {"current":{"enabled":true,"max_workstreams":2,"age_seconds":null},
#  "startup":{"enabled":false,...},"expired":[...]}
```

Why runtime control exists at all: `docker-compose.test.yml` starts **one** mock
for a whole run, so switching retention on through the environment would switch
it on for every other suite too. Turn it on in the test that needs it; `reset()`
restores the **startup** policy, so nothing leaks into the next test.

Expiry is recorded in a **tombstone log** (capped at 200 entries), readable at
`GET /v1/api/admin/mock/retention` and in the `/state` snapshot. A 404 cannot
tell "the mock expired it" from "it never existed", and after a failing
durability test that is the first question worth asking.

## The console/route split, and why it matters here

Turnstone runs two per-session surfaces and they are **not** interchangeable:

* a **coordinator** lives on the console: `/v1/api/workstreams/{id}/...`
* an **interactive session** lives on a node, reached through the routing proxy:
  `/v1/api/route/workstreams/{id}/...`

Using the wrong one does not degrade gracefully, and the shapes are different
enough that a mock returning a generic 404 would hide the bug:

| Situation | Status | Body |
|---|---|---|
| console path, interactive session | 404 | `{"error": "coordinator not found"}` — the exact body the real console returns |
| route path, coordinator | 404 | `{"error": "workstream not found", "detail": "the routing proxy hosts interactive sessions only"}` |
| unknown id, any surface | 404 | `{"error": "workstream not found"}` |

The split is enforced in one place (`Context.resolve_session`), not per handler,
so a later handler cannot accidentally opt out of it.

## Mock-only control plane

These are **not** Turnstone endpoints and no Odoo code calls them. They sit under
`/v1/api/admin/mock/` so they share the token check and the error envelope, and
so their names cannot collide with a real path. They exist because an Odoo
`TransactionCase` runs in another container and cannot import `state.py`: HTTP is
how a test resets and seeds.

```sh
T='Authorization: Bearer mock-token'
B=http://localhost:8099

# Start each test from a known shape.
curl -X POST -H "$T" $B/v1/api/admin/mock/reset

# Plant a session with a transcript before anyone opens chat, and pin its id.
curl -X POST -H "$T" $B/v1/api/admin/mock/seed \
  -d '{"kind":"interactive","name":"Seeded","ws_id":"ws-test-1",
       "messages":[{"role":"user","content":"hello"},
                   {"role":"assistant","content":"canned reply"}]}'

# A coordinator, for the split tests.
curl -X POST -H "$T" $B/v1/api/admin/mock/seed -d '{"kind":"coordinator","name":"Coord"}'

# An approval waiting on a human, which the module maps to "attention".
curl -X POST -H "$T" $B/v1/api/admin/mock/seed \
  -d '{"kind":"coordinator","pending_approval_details":[{"cycle_id":"c1"}]}'

# Dispatch whatever a send was told it had queued (see "Queueing a send")
curl -X POST -H "$T" $B/v1/api/admin/mock/queue/ws-test-1/release

# What did Odoo actually send, and in what order?
curl -H "$T" "$B/v1/api/admin/mock/requests?path_prefix=/v1/api/route&method=POST"
```

`seed` accepts, all optional except `kind`: `kind`, `name`, `title`, `state`,
`skill`, `persona`, `model_alias`, `parent_ws_id`, `ws_id`, `tokens`,
`tool_calls`, `context_ratio`, `activity`, `activity_state`, `messages`,
`pending_approval_details`, `meta`, `force_approval`, `force_queued`,
`queue_status`. A seeded
`pending_approval_details` defaults the state to `attention` unless you pass an
explicit `state`. `force_approval: true` makes every **later** send park the
session in `attention` with a pending approval cycle (see "Forcing an
approval"). A pinned `ws_id` that is already taken answers **409** rather than
replacing the existing workstream — and the sequential generator skips ids you
have pinned, so a later create cannot collide with one.

The request log is capped at 500 entries (the counter keeps counting past the
cap), because a chat polls every couple of seconds for as long as a test runs.
Bodies are truncated at 2000 characters. The bearer token is never recorded.

## What this server deliberately does not do

* **No agent behaviour.** No model call, no tool execution, no delegation, no
  timing. A reply is a fixed string (OTI-5738, from `MOCK_TURNSTONE_REPLY`),
  which is the point: a test asserting on a transcript needs a reply it can
  predict. A send therefore never moves `tool_calls`, and nothing here ever
  produces an approval unless `force_approval` asked for one.
* **No persistence.** State dies with the process, by design — a test that
  leaks state into the next one is a test that fails in a month for no reason.
  Nothing is written to disk anywhere.
* **No forgetting, unless you ask.** Retention is OFF by default and, when on,
  expires by deletion (see "Retention"). No TTL, cap or GC runs in a default
  run, so a workstream stays readable for the life of the process — which is
  exactly the divergence the retention section exists to make switchable.
* **No TLS, no multi-tenancy, no rate limiting.** It is a test double on a
  laptop or a compose network; treat every request as trusted apart from the
  token.

## Where this mock knowingly differs from a real Turnstone

One list, so nobody has to infer it from the code. Everything here is a
deliberate choice, and each row says which way it would bite if a test leaned on
it.

| Divergence | Why | What it would cost a test that leaned on it |
|---|---|---|
| **Retention exists at all.** The real server documents no workstream TTL / GC (OTI-5906), and `close` preserves the transcript (OTI-5912) | A mock that cannot forget cannot test durability | A test that proves "the client survives expiry" is proving it survives the *mock's* expiry. It says nothing about whether Turnstone will ever expire anything |
| **Expiry deletes the row.** `close` on the real server is soft: `state=closed`, transcript still readable via `/detail` and `/saved` | The 404 is the shape a client's guards key on, and an empty transcript is a different, worse outcome | A test cannot use this mock to check that a **closed** session is still readable. `POST .../close` is still a 501 stub here |
| **The saved list does not exist** (`GET /v1/api/workstreams/saved` is not declared) | No ticket has needed it yet | Anything proving "the transcript survives close in `/saved`" has no surface here |
| **`close` is a 501 stub, so "closed" is only reachable by seeding `state: closed`.** The addon's own `action_close` therefore cannot close a mock workstream, and a test that wants a closed remote seeds one | No ticket has needed a working close yet, and the addon's close path is already covered by its own unit assertions | A test cannot prove "Odoo closed it, Turnstone stayed readable" end to end against this mock — it proves the client's guards, not the server's close semantics |
| **A resume of an id the store does not hold is 404 from the mock's own lookups, not from a measured server response.** OTI-5937 measured a fork of a CLOSED source (200) and OTI-5828 a fork of a live one; neither probed a source that had been deleted | 404 is the answer every other read surface gives for an id the store does not hold, and it is what a caller must be able to key on | The exact status a real 1.8.3 answers for `resume_ws` of a purged workstream is **unverified**. The addon treats 404 and 400 differently, so if the real server said 400 the archive fall-through would not trigger |
| **No live/durable split.** `live` is always present and never `null`; there is no `persistence_state` pipeline (`healthy`/`pending`/`retrying`/`conflict`) | The mock has no durable store to be behind on | A client guard that keys on `persistence_state` or on `live: null` is untestable here |
| **Every read is a tail, never a page.** Real 1.8.3 has no cursor or offset on any message read, so rows past the clamp are unreachable — the mock carries this through rather than inventing paging | Matches reality, which is the point | Nothing; this one is faithful |
| **`message_limit` / `limit` default to the whole transcript**, where the real default is 20 / 100 | A 20-row default would silently truncate the fixtures this mock exists to serve | An assertion that relies on the server's default truncation will not see it. Reproducing it is OTI-5740's |
| **`history` is served on both surfaces.** The published 1.8.3 spec declares it console-only | An interactive session's transcript needs to be readable at all | Nothing a test should rely on; the real server 404s `coordinator not found` for an interactive row here |
| **One node, no cluster.** No routing proxy, no eviction under `coordinator.max_active`, no schedules | Out of scope for every ticket so far | Anything about multi-node behaviour or `/route` failover is untestable |
| **A created session's title is derived from its first turn**, `initial_message` included | The real server does the same (it retitles "Ack One" from the conversation, OTI-5911) | Close enough to be useful; the exact text is not the server's |
| **No agent behaviour, ever.** No model call, no tools, no approvals unless forced | A predictable reply is what makes a transcript assertion possible | Anything about tool calls or real approval flows needs `force_approval` or a seed |
| **A resolved approval goes `idle`, and nothing runs afterwards.** No turn is resumed, no `tool_calls` moves, no transcript row is appended | There is no agent to resume, so a mock that reported `thinking` would be claiming work it will never do | A test cannot use this mock to check what the agent does *after* a tool is approved — only that the decision was recorded and the prompt cleared (OTI-5934) |
| **What a cancelled turn leaves behind is a set of assumptions.** The envelope (`CancelResponse`), the status word `ok` and "resolves every pending approval cycle" are quoted from 1.8.3. What the spec does NOT say: the `state` a cancelled session reports (this mock picks `idle`), and whether a held interjection queue survives a cancel (**this mock drops it** — the queue dies with the turn it was queued behind). Also invented: `200` rather than a refusal for a cancel on an already-idle or closed session, and the keys inside `dropped`. All are listed in "Stopping the running turn" above | The real 1.8.3 semantics of a cancel **against a held queue and against an idle session are unverified** — nothing in the published spec addresses either, and the mock still has no real agent to be cancelled. `idle` was chosen because it is the only documented state that means "a turn is over", and because `agentIsWorking()` treats it as settled, which is what makes the client's success branch reachable at all | A test that proves "the queue is dropped on cancel" proves it against `mock-turnstone`, **not** against Turnstone. If the real server delivers the queue, a UI built on `dropped.queued` would tell the user their message was lost when it was not. The same applies to "cancelling an idle session is a no-op" — the real server may answer 409 or 503 there |
| **`POST .../cancel` never answers the 403 the console path declares** | 403 is an authorization refusal, and this mock has one bearer token and no per-workstream grants | A test cannot prove "this session is not yours to stop" against this mock — the same gap as the row below |
| **No auth beyond one bearer token.** No scopes per endpoint, no `admin.coordinator` gating | One token is enough to test the client | A test of "this endpoint needs a permission" cannot be written against this mock (except via `MOCK_TURNSTONE_PERMISSIONS`, which only changes `/whoami`) |

When a divergence closes, delete its row rather than leaving a stale apology in
the document.

## Files

* `server.py` — route table, dispatch, auth, the working handlers, `main()`.
* `state.py` — the in-memory store, documented record shapes, `reset()`, seed and
  request-log helpers, the send queue (`enqueue`/`dequeue`/`release_queue`), and
  `cancel()`, which ends the running turn.
  **This is the module later tickets extend**; the record and message shapes are
  written down at the top of it.
* `README.md` — this file.
* `tests/test_mock_queue.py` (repo root, one directory up) — the no-Docker unit
  test for the queue: `python3 -m unittest tests.test_mock_queue`. The
  acceptance suite is `addons/turnstone_integration/tests/test_mock_queue.py`,
  which drives the same behaviour over HTTP with the addon's own client.
* `tests/test_mock_cancel.py` (repo root, one directory up) — the no-Docker unit
  test for `POST .../cancel`: busy -> stopped, the queue dropped with the turn,
  every pending approval resolved, and the idle/error/closed/404 branches.
  `python3 -m unittest tests.test_mock_cancel`.

## Next in the story

This ticket (OTI-5733) is the core: bind/auth/404/route table. Then:

* **OTI-5734** — workstream creation on both surfaces, the cluster feed, and
  `cluster/ws/{id}/detail` with state/kind/model/counters. **Done**: see
  "Creating workstreams" and "Listing and detail" above. The detail endpoint
  returns `messages` from whatever a create's `initial_message` or a seed
  planted; the message *shapes* are OTI-5736's.
* **OTI-5736** — transcripts: `detail` carries `messages`, `history` mirrors it
  on both surfaces, and `state.py` normalises every row and can plant one.
  **Done**: see "Transcripts" above. `rewind` came with it, because it is the
  only way a transcript gets shorter.
* **OTI-5738** — prompt post appends the user turn plus one canned assistant
  turn and moves the token counters. **Done**: see "Prompts, replies, and the
  approval switch" above. It also had to answer a create's `initial_message`,
  because the addon's first message goes through create rather than send.
* **OTI-5740** — switchable failure modes (500, slow, malformed JSON, empty
  history, `{"error": "coordinator not found"}`) so error handling can be tested
  on purpose.
* **OTI-5908** — **Done**: retention, so the mock can forget. See "Retention"
  above for the policy, the on-demand "forget this one" endpoint, and the
  caveat that the real server documents no workstream TTL at all.
* **OTI-5934** — **Done**: approval resolution. `POST .../approve` (both
  surfaces) resolves the pending cycle instead of answering 501, so an approval
  click can be followed all the way through. See "Prompts, replies, and the
  approval switch" above. `retry` and `close` are still stubs.
* **OTI-5954** — **Done**: the send queue. `meta.force_queued` /
  `meta.queue_status` arm a session to answer `queued`, `queued`+`deferred`,
  `queue_full` or `attachments_busy` with a real `msg_id` and hold the message;
  `DELETE .../send` retracts one (`removed` / `not_found`); and
  `POST /v1/api/admin/mock/queue/{ws_id}/release` dispatches what is held so the
  coalescing is observable. Off by default. See "Queueing a send" above — it is
  what unblocks the queue UI, which until now would have passed its tests
  against a server that never queued.
* **OTI-5961** — **Done**: `POST .../cancel` on both surfaces, so a successful
  Stop is finally reachable. The session goes `idle`, its activity strings are
  cleared, every pending approval cycle is resolved and a held queue is dropped
  and reported. See "Stopping the running turn" above — including which parts
  are quoted from 1.8.3 and which are this mock's assumptions.
