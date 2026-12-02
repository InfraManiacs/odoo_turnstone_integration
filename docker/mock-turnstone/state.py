"""In-memory state for the mock Turnstone server.

Everything the mock knows lives here and nowhere else: no database, no files,
no cache directory. The point of the mock is that a test can put it back to a
known shape in one call, so `reset()` is a first-class operation rather than a
testing afterthought. It is reachable three ways:

  * in-process (`state.reset()`, or the module-level `reset()`) when something
    imports this module directly,
  * over HTTP as `POST /v1/api/admin/mock/reset` (see server.py) for a test
    running in another container — an Odoo `TransactionCase` cannot import this
    file,
  * implicitly at import time, so a bare `python server.py` starts empty.

`STORE` is process-wide, not per server: two in-process servers share one
store on purpose, because the store is the thing a test resets.

State is plain JSON-able dictionaries, never classes. The HTTP layer returns
these dicts almost verbatim, later tickets add fields without touching the
container, and `snapshot()` can serialise anything here without a custom
encoder.

## The workstream record

One dict per workstream, keyed by id in `MockState.workstreams`. The fields
below are the contract later tickets build on (OTI-5734 creates them over HTTP,
OTI-5736 adds the transcript, OTI-5738 appends turns and moves the counters):

    id                   "ws-000001" — stable, unique, sequential per reset
    kind                 "coordinator" | "interactive"
    state                Turnstone state string: idle/thinking/attention/error/closed
    name                 the name the caller asked for
    title                the title Turnstone would generate from the first turn
    skill, persona       catalogue names or None
    model_alias          the alias it runs on, defaulting to DEFAULT_MODEL_ALIAS. The
                         routing proxy's `model` sets it explicitly; a coordinator
                         gets the node default because the console create endpoint
                         has no `model` field at all. Never None: reporting None would
                         say "this session has no model", which a real cluster does
                         not, and `controllers/main.py` harvests aliases from this feed.
    parent_ws_id         the coordinator that spawned this child, or None
    node_id              which node "hosts" it (always NODE_ID here)
    created_at, updated_at  epoch seconds (float). `updated_at` is the last
                         **write** stamp, which is what the retention age limit
                         measures and what the cap orders by — a poll does not
                         move it, so reading a session cannot keep it alive
                         (OTI-5908).
    messages             list of message dicts — transcript, oldest first. Every
                         row is normalised by `normalise_message()`, so role,
                         content, timestamp (and tool_calls/tool_call_id when
                         present) always have one spelling. A session with no
                         turns holds `[]`, never None.
    tokens, tool_calls   counters mirrored into the session header
    context_ratio        float 0..1
    activity, activity_state  short human strings for Live Activity
    pending_approval_details  list of approval payloads (empty unless forced, or
                         unless a test seeded one). `resolve_approval` removes
                         the cycle a decision named; nothing else writes it
                         except a seed/`force_approval`
    queue                messages a send ANSWERED `queued` and has not released
                         yet, oldest first — each `{msg_id, message, deferred,
                         priority, client_send_id, attachment_ids, status,
                         queued_at}`. Empty unless a test armed the session with
                         `meta.force_queued`/`meta.queue_status` (OTI-5954);
                         `release_queue` turns them into real turns, `dequeue`
                         drops one by `msg_id`. Deliberately NOT on any response
                         the addon parses — the real server has no
                         "list my queued messages" endpoint, so inventing one
                         would be a shape a test could pass against and Odoo
                         could never receive
    attachments          list of attachment dicts
    closed               bool, mirrors state == "closed"
    meta                 free-form dict; later tickets stash test-only knobs

A workstream can also be **absent**, and that is a first-class state rather
than an edge case (OTI-5908). `RetentionPolicy` can expire rows by age or by a
count cap, and `MockState.expire()` does it on demand; both DELETE the row rather
than emptying it, because every read surface must then answer exactly what a real
server answers for an id it does not hold — `404 {"error": "workstream not
found"}` — and that 404 is what tells a client its mirror is stale rather than
empty. What was removed, and why, is kept in `MockState.expired_log` (a
"tombstone"), since a 404 cannot distinguish "expired" from "never existed".
See `RetentionPolicy` for what is observed on a real server and what this mock
invents.

A message dict, as `turnstone_client.py::_sync_messages` parses it:

    role        "user" | "assistant" | "tool" | "system"
    content     string, or a list of {"type": "text", "text": ...} parts
    tool_calls  optional list of {"id", "type", "function": {"name", "arguments"}}
    tool_call_id  optional, links a "tool" result to its call

OTI-5736 fixed the exact shapes below (see "The transcript contract" above);
the point of writing them down here is that nothing in the transcript is a UI
concern — the mock stores what the real API returns and the Odoo client does the
interpreting.

## The transcript contract (OTI-5736)

Every message the mock stores — however it arrived (a create's
`initial_message`, a seed, a planted transcript, a rewind's survivor) — is
normalised by `normalise_message()` on the way in, so there is exactly one
spelling of a turn and a test can never pass against a shape the addon does not
parse. The normaliser is the contract; the store never holds a half-shaped row.

    role         one of MESSAGE_ROLES. Refused if not: `turnstone_message._render`
                 silently SKIPS an unknown role, so accepting one would make a
                 seeded turn vanish from the mirror with no error anywhere.
    content      always present. A string, or a list of {"type": "text", "text"}
                 parts (a bare string in a part list is wrapped, because the
                 parser does `str(part.get("text") or "")` and would read "").
    timestamp    always present. Epoch seconds by default, or whatever the caller
                 passed (an int/float epoch or an ISO-8601 string). The real
                 transcript rows carry a time and a chat UI shows one; the addon's
                 parser ignores unknown keys, so this cannot disturb the mirror.
    tool_calls   optional, only when non-empty. Canonical OpenAI shape:
                 [{"id", "type": "function", "function": {"name", "arguments"}}]
                 with `arguments` a JSON STRING. A loose {name, arguments} entry is
                 upgraded, and a dict `arguments` is dumped, because
                 `_sync_linked_records` json.loads a string and would otherwise
                 lose the call's model name and ids.
    tool_call_id optional, only on a "tool" result that answers a call. `call_id`
                 is accepted as an input alias and normalised to `tool_call_id`.

`content` is the wire key even though the ticket that specified this calls it
"text": `turnstone_message._render` reads `msg.get("content")`, and inventing a
second spelling for the same value is how two halves of a transcript drift.

Nothing in this module implements agent behaviour, and nothing in it should:
no model call, no tool execution, no timing simulation. A canned reply is a
string read from the environment (OTI-5738, `DEFAULT_REPLY` with
`MOCK_TURNSTONE_REPLY` overriding it); that is the whole of it.
"""

import copy
import itertools
import json
import threading
import time

# The single node this mock pretends to be. Real Turnstone is a cluster and
# every workstream carries the node that hosts it; the Odoo client stores the
# value (turnstone_session.py:sync_from_server) and Live Activity shows it, so
# the field has to exist even though there is only ever one node here.
NODE_ID = "node-mock-1"

# Seeded catalogue. Small on purpose: enough for the new-session form and the
# agent picker to render, and named so nobody mistakes a mock entry for a real
# skill. Kinds matter — the module refuses to run a coordinator skill as an
# interactive session, so both kinds are present.
DEFAULT_SKILLS = (
    {
        "name": "mock-interactive",
        "description": "Mock skill for interactive sessions. Does nothing.",
        "kind": "interactive",
        "activation": "auto",
        "template_id": "mock",
        "enabled": True,
    },
    {
        "name": "mock-coordinator",
        "description": "Mock skill for coordinator sessions. Does nothing.",
        "kind": "coordinator",
        "activation": "auto",
        "template_id": "mock",
        "enabled": True,
    },
)

DEFAULT_PERSONAS = (
    {
        "name": "mock-default",
        "display_name": "Mock Default",
        "description": "The only persona the mock knows about.",
        "applies_to_kinds": ["interactive", "coordinator"],
        "is_default": True,
        "enabled": True,
    },
)

DEFAULT_MODELS = (
    {
        "alias": "mock-model",
        "provider": "mock",
        "context_window": 32000,
        "input_cost": 0.0,
        "output_cost": 0.0,
    },
)

# The alias a session runs on when the caller could not choose one.
#
# A coordinator is exactly that case: the console create endpoint has no `model`
# field, so a coordinator runs on the node's default. Reporting None instead
# would say "this session has no model", which is not what a real cluster says —
# and `controllers/main.py` harvests model aliases from the cluster feed, so a
# cluster of coordinators would suggest nothing in the new-session form.
DEFAULT_MODEL_ALIAS = DEFAULT_MODELS[0]["alias"]

# How many requests the log keeps. Bounded because a chat polls every couple of
# seconds for as long as a test runs; the counter keeps counting past the cap so
# "how many sends arrived" stays correct even when the log has rolled over.
REQUEST_LOG_LIMIT = 500

# How many expired workstreams the tombstone log keeps (OTI-5908). Same reason as
# the request log: a suite that runs for an hour must not grow this without
# limit, and the newest entries are the ones a failing test asks about.
EXPIRED_LOG_LIMIT = 200


class StaleApproval(Exception):
    """An approval was sent for a cycle that is no longer pending.

    The real server answers this with HTTP 409 and a message naming a *stale
    cycle_id* — `turnstone_client.approve` looks for exactly that wording and
    reports the click as an ``already_resolved`` no-op instead of an error, so
    the mock raises this and the handler maps it to the same 409. Returning a
    200-with-nothing-done instead would leave the client's no-op path untested
    and make a double click look like a decision that counted.
    """


class _Unset:
    """The "argument not supplied" marker, for arguments where None is a value.

    `create_workstream(title=None)` has to keep meaning "this row deliberately
    has no title" — that is the untitled case a UI test arranges on purpose
    (`scripts/dev-seed.py` seeds exactly one such session). Deriving a title when
    the caller said None would silently delete that case. So the *default* is
    this sentinel, which means "derive one the way the real server does", and an
    explicit None still means no title.
    """

    def __repr__(self):
        return "UNSET"


#: Pass as `title` to have the store derive one from the first turn.
UNSET = _Unset()


class RetentionPolicy:
    """How long the mock keeps a workstream. **OFF unless asked for.**

    A mock that never forgets cannot test a design that has to survive the
    server forgetting, so this is the knob that makes expiry reproducible. Two
    independent limits, and either may be the only one set:

      max_workstreams   keep at most N rows. When a write takes the count over,
                        the least recently active rows are dropped.
      age_seconds       a row whose last activity is older than this is dropped.

    OFF is the default and is *exactly* the old behaviour: `sweep()` returns
    immediately and nothing is ever removed. Every suite written before this
    existed assumes that, and criterion 4 of OTI-5908 is that they keep passing.

    ## What "expired" looks like to a client — and what is verified

    The row is **removed from the store**, so every read surface answers it the
    way a real server answers an id it does not have:

        GET /v1/api/cluster/ws/{id}/detail   -> 404 {"error": "workstream not found"}
        GET .../workstreams/{id}/history     -> 404 {"error": "workstream not found"}
        POST .../workstreams/{id}/send       -> 404 {"error": "workstream not found"}

    **That 404 shape is observed on the real server; the retention trigger is
    not.** As of OTI-5906 (`discoveries/turnstone-docs-retention.md`) Turnstone
    1.8.3's published API has no documented TTL, GC or prune for workstreams at
    all, and the live probe (OTI-5912) found `POST .../close` is a *soft* close
    that keeps the transcript readable. So there is no observed "the server
    forgot it" behaviour to copy — only the observed "this id is not there"
    answer, which is what a gone row must produce. The *trigger* (this policy) is
    the mock's own invention and is flagged as such in README.md.

    That distinction is the one that matters downstream: 404 and 200-with-an-
    empty-transcript drive completely different client guards. The addon clears
    its mirror and records `remote_gone` only on a 404, and leaves the mirror
    alone on anything else, so an expired row MUST be a 404 rather than an empty
    conversation. This class therefore deletes rather than empties.

    Which rows eviction takes when the cap is exceeded is also a judgement: the
    only nearby evidence is `/v1/api/workstreams/saved` returning exactly 100
    rows with the newest at the head (OTI-5911, a hypothesis from two
    observations), which is consistent with the oldest falling off the tail. So
    "least recently active first" is the reading of that, applied to
    `updated_at`; a busy session outlives an idle one, which is what retention
    normally means.
    """

    #: Env names, in one place so the README, the docstring and the parser agree.
    ENV_MAX = "MOCK_TURNSTONE_RETENTION_MAX"
    ENV_AGE = "MOCK_TURNSTONE_RETENTION_AGE_SECONDS"

    def __init__(self, max_workstreams=None, age_seconds=None):
        self.max_workstreams = self._limit(
            max_workstreams, self.ENV_MAX, integer=True
        )
        self.age_seconds = self._limit(age_seconds, self.ENV_AGE, integer=False)

    @staticmethod
    def _limit(value, name, integer):
        """One limit, normalised: None or 0 means "no limit", negatives refused.

        `0` reads as "off" rather than "keep nothing" on purpose: an operator
        who writes `MOCK_TURNSTONE_RETENTION_MAX=0` means "no cap", and a mock
        that answered by expiring every row on first request would be a very
        confusing way to find that out.
        """
        if value is None or value == "" or value is False:
            return None
        try:
            number = int(value) if integer else float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "%s must be a number (%r given)" % (name, value)
            ) from exc
        if number < 0:
            raise ValueError("%s must not be negative (%r given)" % (name, value))
        return number or None

    @classmethod
    def from_env(cls, environ):
        """The policy named by the environment. Absent variables mean OFF."""
        return cls(
            max_workstreams=environ.get(cls.ENV_MAX),
            age_seconds=environ.get(cls.ENV_AGE),
        )

    @property
    def enabled(self):
        return self.max_workstreams is not None or self.age_seconds is not None

    def as_dict(self):
        """JSON-safe, for `GET /v1/api/admin/mock/retention` and the snapshot."""
        return {
            "enabled": self.enabled,
            "max_workstreams": self.max_workstreams,
            "age_seconds": self.age_seconds,
        }

    def describe(self):
        """One phrase for the startup line, so an operator sees the policy."""
        if not self.enabled:
            return "off (workstreams are never forgotten)"
        parts = []
        if self.max_workstreams is not None:
            parts.append("keep newest %d" % self.max_workstreams)
        if self.age_seconds is not None:
            parts.append("expire after %gs idle" % self.age_seconds)
        return ", ".join(parts)

    def __repr__(self):
        return "RetentionPolicy(%s)" % self.describe()

# The assistant reply this server gives every prompt (OTI-5738).
#
# A constant, not a completion: the mock runs no model, so the only honest reply
# is one a test can predict character for character. It names the variable that
# changes it, because the first question asked of any transcript is "where did
# that text come from". `server.Config` reads MOCK_TURNSTONE_REPLY and falls back
# here, so the default lives in one place.
DEFAULT_REPLY = (
    "Mock reply: no model was called. This text comes from MOCK_TURNSTONE_REPLY."
)


# `tokens` in the detail payload is a number the addon displays
# (`turnstone_session.token_count`), so a send has to move it: a reply that cost
# nothing makes the mirror show a conversation of zero size. There is no
# tokenizer here and there should not be (stdlib only, and a tokenizer would be a
# dependency pretending to be accuracy); this is the usual
# four-characters-per-token estimate, applied to both sides of a turn.
# Deterministic is the requirement — a test asserts this arithmetic, not the
# number a real model would burn.
def estimate_tokens(text):
    """A deterministic token estimate for one side of a turn. Never 0."""
    return max(1, (len(text) + 3) // 4)


# ---------------------------------------------------------------------------
# the send queue (OTI-5954)
#
# `SendResponse.status` has two more meanings than "the prompt was dispatched",
# and the difference is the whole user-facing question a chat composer has to
# answer ("did my follow-up get through?"). Turnstone 1.8.3's own words:
#
#   ok                "fresh turn dispatched" — the prompt is being answered now
#   queued            "folded into the live turn's interjection queue"; `msg_id`
#                     is set on these, and that id is what `DELETE .../send`
#                     (`DequeueRequest {msg_id}`) takes back
#   queued+deferred   "parked on the workstream's deferred-send list ... it is NOT
#                     in a live turn's interjection queue" — a DIFFERENT promise,
#                     still announced as `queued`, still retractable by `msg_id`
#   queue_full        "caller should back off" — nothing was accepted
#   attachments_busy  "attachments can't ride a queued turn; retry when idle"
#
# (plus `cross_user_interjection`, which rides a 409 rather than a 200.)
#
# The mock answers `ok` for everything unless a test arms it, because before this
# there was no queue at all and every suite written against the mock assumes a
# send that lands immediately. `MockState.enqueue` puts a message on the hold
# list, `MockState.dequeue` takes one back, and `MockState.release_queue` turns
# every held message into the turn it promised. The statuses themselves are
# answered by `server._QUEUE_STATUS_FOR`, which owns the arm.
# See README.md "Queueing a send, for queue-path tests".

#: The `status` values a queued send can answer, in the order 1.8.3 lists them.
#: `ok` is in the tuple because it is a documented value of the same field, but
#: it is the one a queue never answers — `enqueue` refuses it.
SEND_STATUSES = ("ok", "queued", "queue_full", "attachments_busy")


def _find_cycle(pending, cycle_id=None, call_id=None):
    """Index of the pending envelope a caller named, or None.

    `cycle_id` is the envelope's own id; `call_id` may appear on the envelope or
    on one of its `items[]` (a call is inside a cycle, so naming it identifies
    the cycle — that is what `ApproveRequest.call_id` is for). Both are matched
    as strings, because the ids are opaque and a caller that sends a number for
    an id the server spelled as text should get "stale", not "int has no
    attribute get".
    """
    for position, envelope in enumerate(pending):
        if not isinstance(envelope, dict):
            continue
        if cycle_id and str(envelope.get("cycle_id")) == str(cycle_id):
            return position
        if call_id:
            wanted = str(call_id)
            if str(envelope.get("call_id")) == wanted:
                return position
            for item in envelope.get("items") or []:
                if isinstance(item, dict) and str(item.get("call_id")) == wanted:
                    return position
    return None


# One forced approval cycle, shaped like the real `PendingApprovalDetail` from
# Turnstone 1.8.3's /openapi.json: an envelope per live cycle, with the tool call
# nested one level down under `items[]`.
#
# The nesting is load-bearing. `turnstone_session._flatten_approvals` reads
# `cycle_id` from the envelope and `func_name`/`preview` from the item, so a flat
# list of tool calls would render in the chat as an approval with no tool name —
# the panel would open and show nothing to decide about.
DEFAULT_APPROVAL_DETAILS = (
    {
        "cycle_id": "cycle-mock-1",
        "call_id": "call-mock-1",
        "judge_pending": False,
        "items": [
            {
                "call_id": "call-mock-1",
                "header": "Approval required",
                "preview": "mock_write(res_model='res.partner', res_id=1)",
                "func_name": "mock_write",
                "approval_label": "Write a partner",
                "needs_approval": True,
            }
        ],
    },
)

# The roles the addon mirrors (`turnstone_message._render`). Anything else is
# dropped there without a word, which is why the normaliser refuses it here
# instead: a seeded turn that vanishes in the mirror is a test debugging session
# nobody can win.
MESSAGE_ROLES = ("user", "assistant", "tool", "system")


# ---------------------------------------------------------------------------
# transcript rows
# ---------------------------------------------------------------------------
#
# Free functions rather than methods because they are pure: a caller can build a
# row without a store, and `MockState` uses the same code for every write path
# (create, seed, plant, append, rewind). One normaliser, one shape.


def _normalise_tool_call(call, message_index, call_index):
    """One tool call in the shape `turnstone_session._sync_linked_records` reads.

    That code looks for the name at `function.name` OR `name`, the arguments at
    `function.arguments` OR `arguments`, and the id at `id` OR `function.id`, and
    it json.loads the arguments when they arrive as a string — so all of those
    are accepted on the way in and one canonical form is stored. Getting this
    wrong is not cosmetic: the model name in the arguments is what a tool call is
    linked to in Odoo, and a call the parser could not read is a link that
    silently never appears.
    """
    if not isinstance(call, dict):
        raise ValueError(
            "tool call %d of message %d must be a JSON object" % (call_index, message_index)
        )
    function = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = function.get("name") or call.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(
            "tool call %d of message %d must carry a function name"
            % (call_index, message_index)
        )
    arguments = function.get("arguments", call.get("arguments"))
    if arguments is None:
        arguments = "{}"
    elif isinstance(arguments, (dict, list)):
        # Canonical OpenAI/Turnstone carry the arguments as a JSON string; the
        # parser accepts a dict too, but storing a dict means the same turn has
        # two possible spellings and an assertion has to guess which one.
        arguments = json.dumps(arguments, sort_keys=True)
    elif not isinstance(arguments, str):
        raise ValueError(
            "tool call %d of message %d: arguments must be a JSON string or an object"
            % (call_index, message_index)
        )
    call_id = call.get("id") or function.get("id") or "call-%d-%d" % (message_index, call_index)
    return {
        "id": str(call_id),
        "type": call.get("type") or "function",
        "function": {"name": name, "arguments": arguments},
    }


def _normalise_content(body, message_index):
    """`content` as a string or a list of text parts.

    A list element that is a bare string is wrapped into a part: the parser does
    `str(part.get("text") or "")`, which would read a raw string as nothing at
    all and make the turn disappear. Absent content becomes "" rather than a
    missing key, so `content` is always safe to read.
    """
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    if not isinstance(body, list):
        raise ValueError(
            "message %d: content must be a string or a list of text parts" % message_index
        )
    parts = []
    for part in body:
        if isinstance(part, str):
            parts.append({"type": "text", "text": part})
        elif isinstance(part, dict):
            parts.append(copy.deepcopy(part))
        else:
            raise ValueError(
                "message %d: each content part must be a string or an object" % message_index
            )
    return parts


def normalise_message(raw, index=0, default_timestamp=None):
    """One transcript row, canonical. Raises ValueError naming the mistake.

    `index` is only used to make the error message name the offending row and to
    name an unlabelled tool call; it is not stored. `text` is accepted as an
    input alias for `content` because the ticket that specified the transcript
    calls the body "text", but only `content` is ever written: the addon reads
    `msg.get("content")` and a second spelling would be a second source of truth.
    """
    if not isinstance(raw, dict):
        raise ValueError("message %d must be a JSON object" % index)
    role = raw.get("role")
    if not isinstance(role, str) or not role.strip():
        raise ValueError("message %d must carry a role" % index)
    role = role.strip().lower()
    if role not in MESSAGE_ROLES:
        raise ValueError(
            "message %d: role must be one of %s, not %r"
            % (index, "/".join(MESSAGE_ROLES), raw.get("role"))
        )

    body = raw.get("content")
    if body is None and "text" in raw:
        body = raw.get("text")

    stamp = raw.get("timestamp", default_timestamp)
    if stamp is None:
        stamp = time.time()
    elif isinstance(stamp, bool) or not isinstance(stamp, (int, float, str)):
        raise ValueError(
            "message %d: timestamp must be epoch seconds or an ISO-8601 string" % index
        )

    tool_calls = raw.get("tool_calls") or []
    if not isinstance(tool_calls, list):
        raise ValueError("message %d: tool_calls must be a list" % index)

    row = {
        "role": role,
        "content": _normalise_content(body, index),
        "timestamp": stamp,
    }
    if tool_calls:
        row["tool_calls"] = [
            _normalise_tool_call(call, index, i) for i, call in enumerate(tool_calls)
        ]
    # `call_id` is the spelling some real payloads use; `tool_call_id` is the one
    # `turnstone_message`/`turnstone_session` prefer, so that is what is stored.
    call_id = raw.get("tool_call_id") or raw.get("call_id")
    if call_id:
        row["tool_call_id"] = str(call_id)
    return row


def normalise_messages(messages, default_start=None):
    """A whole transcript, canonical and in order.

    Defaulted timestamps step forward by a millisecond per row from
    `default_start` (or now), so a transcript a test did not time still reads as
    a conversation in order. A row that carries its own timestamp keeps it
    exactly; the mock is not in the business of correcting a fixture.
    """
    if messages is None:
        return []
    if not isinstance(messages, list):
        raise ValueError("messages must be a list")
    start = time.time() if default_start is None else float(default_start)
    rows = []
    for index, raw in enumerate(messages):
        rows.append(normalise_message(raw, index=index,
                                      default_timestamp=start + index * 0.001))
    return rows


def _message_text(row):
    """The plain text of a normalised row, for a title or a length check."""
    body = row.get("content")
    if isinstance(body, list):
        return " ".join(str(part.get("text") or "") for part in body).strip()
    return str(body or "").strip()


def _derived_title(row, limit=60):
    """A session title taken from its first turn, the way Turnstone makes one.

    Only used when a transcript arrived on a session that had no title, so a
    planted conversation shows a heading instead of an empty one. Truncated at a
    word boundary where possible; nothing depends on the exact text.
    """
    text = _message_text(row)
    if not text:
        return None
    if len(text) <= limit:
        return text
    clipped = text[:limit].rsplit(" ", 1)[0] or text[:limit]
    return clipped + "…"


class MockState:
    """Thread-safe container for everything the mock server knows.

    The server is threaded (a poll and a send can overlap, exactly as they do
    against a real Turnstone), so every mutation takes `lock`. Reads return
    copies: a handler that mutates a record it read must put it back with
    `save()`. Without that rule, two request threads edit the same dict and a
    test failure shows up as an impossible state rather than a race.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.workstreams = {}
        self.requests = []
        self.request_seq = 0
        # OFF until a server is built from an environment that says otherwise
        # (`MockServer.__init__` -> `configure_retention`). The store is
        # process-wide, so the policy is too: two in-process servers share one
        # retention setting, exactly as they share one set of workstreams.
        self.retention = RetentionPolicy()
        self.startup_retention = RetentionPolicy()
        self.reset()

    # -- lifecycle ---------------------------------------------------------

    def reset(self):
        """Return to the post-startup shape and report what was cleared.

        Deliberately total: the counter goes back to zero so ids are
        deterministic, and the catalogue is re-seeded so a test that edited it
        cannot leak into the next one.
        """
        with self.lock:
            self.workstreams = {}
            self.requests = []
            self.request_seq = 0
            # Retention goes back to what the server was STARTED with, not to
            # off: a suite that launches the mock with a policy expects every
            # test in it to run under that policy. A policy a *test* set at
            # runtime is deliberately undone here, so one test turning retention
            # on cannot leak into the next one.
            self.retention = copy.copy(self.startup_retention)
            self.expired_log = []
            # Message ids are handed out per reset, so the FIRST queued send in a
            # test is "msg-000001" and an assertion can name it instead of
            # threading a value around — the same reason workstream ids restart.
            self._msg_ids = itertools.count(1)
            self._ids = itertools.count(1)
            self.skills = copy.deepcopy(list(DEFAULT_SKILLS))
            self.personas = copy.deepcopy(list(DEFAULT_PERSONAS))
            self.models = copy.deepcopy(list(DEFAULT_MODELS))
            self.attachments = {}
            self.started_at = time.time()
            return {
                "reset": True,
                "workstreams": 0,
                "skills": len(self.skills),
                "personas": len(self.personas),
                "models": len(self.models),
            }

    def next_workstream_id(self):
        """A stable, unique id. Sequential per reset, so assertions can name it.

        Skips ids a test pinned through `create_workstream(..., ws_id=...)`: the
        counter knows nothing about those, and handing out one that is already
        taken would silently overwrite a seeded workstream.
        """
        with self.lock:
            while True:
                candidate = "ws-%06d" % next(self._ids)
                if candidate not in self.workstreams:
                    return candidate

    # -- workstreams -------------------------------------------------------

    def create_workstream(self, kind, name=None, title=UNSET, state=None,
                          skill=None, persona=None, model_alias=None,
                          parent_ws_id=None, messages=None, meta=None,
                          tokens=0, tool_calls=0, context_ratio=0.0,
                          activity="", activity_state="", ws_id=None):
        """Create and store one workstream record, returning a copy.

        `kind` is the only required argument and the only one validated here:
        whether a *request* was allowed to ask for that kind is the HTTP
        layer's job (the console creates coordinators, the route proxy creates
        interactive sessions), not the container's.

        `ws_id` pins the id, for a test that wants to name the workstream in an
        assertion instead of reading the id back. A pinned id that is already
        taken raises KeyError rather than replacing the existing record.

        `title` defaults to UNSET, meaning "derive one from the first turn the
        way the real server does". This is OTI-5908's fix for a real asymmetry:
        `plant_transcript`/`append_message`/`send_turn` all derived a title and
        this, the *main* creation path, did not — so a session created with an
        `initial_message` (which is every session the addon starts, because
        `action_send` goes through create, not send) came back with no title at
        all while a seeded one had one. Passing `title=None` explicitly still
        means "no title", which is the untitled case `scripts/dev-seed.py`
        arranges on purpose.
        """
        if kind not in ("coordinator", "interactive"):
            raise ValueError("kind must be 'coordinator' or 'interactive', not %r" % (kind,))
        # Normalised here rather than in each handler: every write path into a
        # transcript goes through this method (create, seed), and a row that
        # skipped the normaliser would be a second shape to reason about.
        rows = normalise_messages(messages)
        if title is UNSET:
            title = _derived_title(rows[0]) if rows else None
        now = time.time()
        with self.lock:
            if ws_id is not None:
                if ws_id in self.workstreams:
                    raise KeyError("workstream already exists: %s" % ws_id)
                ws_id = str(ws_id)
            else:
                ws_id = self.next_workstream_id()
            record = {
                "id": ws_id,
                "kind": kind,
                "state": state or "idle",
                "name": name or ("Mock coordinator" if kind == "coordinator" else "Mock session"),
                "title": title,
                "skill": skill,
                "persona": persona,
                "model_alias": model_alias or DEFAULT_MODEL_ALIAS,
                "parent_ws_id": parent_ws_id,
                "node_id": NODE_ID,
                "created_at": now,
                "updated_at": now,
                "messages": copy.deepcopy(rows),
                "tokens": int(tokens or 0),
                "tool_calls": int(tool_calls or 0),
                "context_ratio": float(context_ratio or 0.0),
                "activity": activity or "",
                "activity_state": activity_state or "",
                "pending_approval_details": [],
                "queue": [],
                "attachments": [],
                "closed": False,
                "meta": copy.deepcopy(dict(meta or {})),
            }
            self.workstreams[ws_id] = record
            # A create can push the count over the cap, so the eviction runs in
            # the same lock rather than waiting for the next request: a caller
            # that creates and then reads the state must not see one workstream
            # more than its own policy allows.
            self._enforce_max_locked(now)
            return copy.deepcopy(self.workstreams.get(ws_id) or record)

    # -- retention (OTI-5908) ----------------------------------------------
    #
    # Expiry is DELETION, not emptying: a row that is gone must answer 404 on
    # every read surface, because that is the only shape that tells the addon's
    # mirror "the server no longer has this" (it clears the transcript and sets
    # `remote_gone` on a 404, and leaves the mirror alone on anything else). See
    # `RetentionPolicy` for what is observed on a real server and what is this
    # mock's assumption.

    def configure_retention(self, policy):
        """Adopt `policy` as this process's policy, now and after every reset.

        Called once by `MockServer` from the environment. `reset()` restores
        *this* policy, so a suite started with retention on stays on for every
        test in it.
        """
        with self.lock:
            self.startup_retention = copy.copy(policy or RetentionPolicy())
            self.retention = copy.copy(self.startup_retention)
            return self.retention.as_dict()

    def set_retention(self, max_workstreams=UNSET, age_seconds=UNSET):
        """Change the live policy without restarting the server.

        Exists because `docker-compose.test.yml` starts ONE mock for every suite:
        turning retention on through the environment would switch it on for
        tests that assume the old behaviour. A suite that wants to exercise
        expiry turns it on here, and `reset()` puts it back to the startup
        policy so the next test inherits nothing.

        An argument left as UNSET keeps its current value; pass None to switch
        that limit off.
        """
        with self.lock:
            self.retention = RetentionPolicy(
                max_workstreams=(
                    self.retention.max_workstreams
                    if max_workstreams is UNSET else max_workstreams
                ),
                age_seconds=(
                    self.retention.age_seconds
                    if age_seconds is UNSET else age_seconds
                ),
            )
            return self.retention.as_dict()

    def sweep(self, now=None):
        """Apply the retention policy and return the ids it removed.

        Called at the start of every request (so every surface tells the same
        story) and after every create (so a cap takes effect immediately). The
        fast path returns without touching the store when retention is off,
        which is what makes "OFF by default" actually free.
        """
        with self.lock:
            if not self.retention.enabled:
                return []
            dropped = self._expire_by_age_locked(now)
            dropped.extend(self._enforce_max_locked(now))
            return dropped

    def expire(self, ws_id, reason="on-demand"):
        """Forget one workstream NOW, whatever the policy says.

        The control-plane hook: a test can kill a session mid-conversation and
        watch the client notice, which is the whole point of OTI-5908. Works with
        retention OFF — this is a fixture, not the policy.

        Raises KeyError for an id the store does not hold, so the endpoint can
        answer 404 rather than pretending it expired something.
        """
        with self.lock:
            if ws_id not in self.workstreams:
                raise KeyError("no such workstream: %s" % ws_id)
            return self._remove_locked(ws_id, reason)

    def expired(self, limit=100, ws_id=None):
        """The tombstone log: what this store forgot, newest last.

        Separate from the workstreams themselves because the interesting question
        after a failed durability test is "did the mock expire it or did it never
        exist", and a 404 cannot tell the two apart.
        """
        with self.lock:
            rows = self.expired_log
            if ws_id:
                rows = [r for r in rows if r.get("ws_id") == ws_id]
            return copy.deepcopy(rows[-limit:] if limit else rows)

    def _expire_by_age_locked(self, now=None):
        """Drop rows idle for longer than `age_seconds`. Returns the ids.

        `age_seconds` is never 0 here — `RetentionPolicy._limit` reads 0 as
        "off" — so this is a real threshold and not an "expire everything"
        switch. A test that wants one specific workstream gone immediately uses
        `expire(ws_id)`. One consequence worth stating: the comparison is `>`,
        so with a small `age_seconds` a row created in an earlier request is
        already old enough by the next one, which is what makes a short age
        usable from a test without a sleep long enough to be flaky.
        """
        age = self.retention.age_seconds
        if age is None:
            return []
        now = time.time() if now is None else float(now)
        dropped = []
        for ws_id, record in list(self.workstreams.items()):
            last = record.get("updated_at") or record.get("created_at") or 0
            try:
                idle = now - float(last)
            except (TypeError, ValueError):
                continue
            if idle > age:
                dropped.append(self._remove_locked(ws_id, "age"))
        return dropped

    def _enforce_max_locked(self, now=None):
        """Drop the least recently active rows over `max_workstreams`.

        Least-recently-active first, so a session somebody is talking to outlives
        one nobody has touched — the reading of the only adjacent evidence there
        is (`/workstreams/saved` returning 100 rows with the newest at the head).
        """
        cap = self.retention.max_workstreams
        if cap is None:
            return []
        overflow = len(self.workstreams) - cap
        if overflow <= 0:
            return []
        ordered = sorted(
            self.workstreams.items(),
            key=lambda kv: (kv[1].get("updated_at") or 0, kv[1].get("created_at") or 0),
        )
        return [self._remove_locked(ws_id, "max_workstreams")
                for ws_id, _record in ordered[:overflow]]

    def _remove_locked(self, ws_id, reason):
        """Delete one row and record the tombstone. Caller holds the lock."""
        record = self.workstreams.pop(ws_id, None)
        if record is None:
            return ws_id
        self.expired_log.append({
            "ws_id": ws_id,
            "kind": record.get("kind"),
            "state": record.get("state"),
            "name": record.get("name"),
            "title": record.get("title"),
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
            "message_count": len(record.get("messages") or []),
            "reason": reason,
            "at": time.time(),
        })
        del self.expired_log[:-EXPIRED_LOG_LIMIT]
        return ws_id

    def get(self, ws_id):
        """One workstream, or None. A copy: mutate and `save()` it."""
        with self.lock:
            record = self.workstreams.get(ws_id)
            return copy.deepcopy(record) if record is not None else None

    def save(self, record):
        """Write a record back, bumping `updated_at`. Returns the stored copy."""
        with self.lock:
            current = self.workstreams.get(record["id"])
            if current is None:
                raise KeyError("no such workstream: %s" % record["id"])
            record = dict(record)
            record["updated_at"] = time.time()
            self.workstreams[record["id"]] = copy.deepcopy(record)
            return copy.deepcopy(record)

    def delete(self, ws_id):
        with self.lock:
            return self.workstreams.pop(ws_id, None) is not None

    def all(self):
        """Every workstream as a copy, oldest first."""
        with self.lock:
            return [copy.deepcopy(self.workstreams[k]) for k in self.workstreams]

    def list_workstreams(self, state=None, search=None, page=1, per_page=100):
        """One page of workstreams, oldest first, plus the unpaged total.

        Filtering and paging live here rather than in the handler because a
        listing endpoint means one thing by "page 2" and the record contract is
        defined in this module, so the query over it is too.

        `state` is an exact match on the Turnstone state string. `search`
        matches the id, name or title, case-insensitively — the three things a
        person types into a cluster search box. Both filters are applied
        **before** paging, so `total` is how many workstreams match, not how
        many the page holds.

        Order is creation order (oldest first), the same order `all()` gives and
        the same order ids are handed out in, so an assertion can name positions
        instead of sorting. A caller that wants newest-first sorts the page.
        """
        with self.lock:
            rows = [copy.deepcopy(self.workstreams[k]) for k in self.workstreams]
        if state:
            rows = [r for r in rows if r.get("state") == state]
        if search:
            needle = search.lower()
            rows = [
                r for r in rows
                if needle in str(r.get("id") or "").lower()
                or needle in str(r.get("name") or "").lower()
                or needle in str(r.get("title") or "").lower()
            ]
        total = len(rows)
        page = max(1, int(page or 1))
        per_page = max(1, int(per_page or 100))
        start = (page - 1) * per_page
        return {
            "rows": rows[start:start + per_page],
            "total": total,
            "page": page,
            "per_page": per_page,
        }

    def exists(self, ws_id):
        with self.lock:
            return ws_id in self.workstreams

    # -- transcript --------------------------------------------------------
    #
    # One set of operations over `record["messages"]`, used by the seed/plant
    # helpers, the history endpoint and rewind. They live here rather than in
    # server.py for the same reason `list_workstreams` does: the transcript is
    # part of the record contract this module defines, so the operations that
    # keep it honest are here and the HTTP layer only shapes the answer.
    #
    # Every one of them returns a copy, and every one refuses an unknown
    # workstream with KeyError rather than creating a half-record — a transcript
    # for a session nobody can reach is never what a test meant.

    def transcript(self, ws_id):
        """One session's messages, oldest first. `[]` for a session with none.

        Never None: `detail.get("messages") or []` is what the addon does, and an
        empty list is the answer that does not wipe a mirror. A session with no
        messages and a session that does not exist are different answers (empty
        list vs KeyError) so a test cannot mistake one for the other.
        """
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            return copy.deepcopy(record.get("messages") or [])

    def plant_transcript(self, ws_id, messages, replace=True):
        """Put a whole transcript on an existing session, as OTI-5736's seed helper.

        `replace=True` overwrites (a test arranging a known conversation before
        opening chat); `replace=False` appends to whatever is there (a test
        extending a transcript a create already started). Returns the stored
        transcript so a caller can assert on what was normalised.

        Seeding through `create_workstream(messages=...)` is the other way to get
        a transcript; this one is for a session that already exists, which is
        what "seed a transcript before opening chat" means when the session row
        comes from `POST /workstreams/new`.
        """
        rows = normalise_messages(messages)
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            if not replace:
                rows = list(record.get("messages") or []) + rows
            record["messages"] = rows
            # The title is derived from the first turn on a real server, so a
            # planted transcript gives a session one — otherwise a session seeded
            # this way would show an empty heading next to a full conversation.
            if rows and not record.get("title"):
                record["title"] = _derived_title(rows[0])
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return copy.deepcopy(rows)

    def append_message(self, ws_id, message):
        """Add one turn to a session's transcript and return the stored row.

        A single row. `send_turn()` is what a prompt goes through (two rows and
        the counters, in one lock); this is here for a fixture that wants to plant
        one row at a time, and it is what `plant_transcript` grows from.
        """
        row = normalise_message(message, index=0)
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            rows = list(record.get("messages") or [])
            rows.append(row)
            record["messages"] = rows
            if not record.get("title"):
                record["title"] = _derived_title(rows[0])
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return copy.deepcopy(row)

    def fork_workstream(self, source_ws_id, **overrides):
        """Fork an existing workstream: a NEW record carrying the source's history.

        OTI-5939. `POST /route/workstreams/new` with `resume_ws` is the one
        lossless replay Turnstone offers, and on a real 1.8.3 it works on a
        `state=closed` source as well as a live one (OTI-5937's probe:
        `resumed: true`, `message_count` equal to the source's whole transcript,
        persona and skill carried).

        What is copied is what the probe observed arriving in the fork: the
        transcript, the persona, the skill and the model alias. What is NOT:

        * `state` — a fork starts `idle` whatever the source was; a fork of a
          closed workstream that started `closed` would be unusable, which is
          the opposite of the point;
        * `tokens` — copied from the source rather than estimated, because the
          fork really does carry that context (the transcript arrived as real
          history, not as a seed message);
        * `parent_ws_id` — **null on the real server even when the source was
          never closed**, so reproducing a back-pointer here would be inventing
          a link no client can rely on;
        * `closed` / `meta` / approvals / activity — the source's live state is
          not the fork's, and a fork that inherited `force_approval` would gate
          a turn the test never arranged.

        The SOURCE is not touched at all: a real fork is a new workstream and
        the closed source stays closed (OTI-5937). `ws_id` may be pinned by the
        caller, which is what makes a repeat 409 instead of a second workstream
        — the idempotency the routing proxy offers (`create_session(ws_id=…)`).

        Raises KeyError for a source the store does not hold, which the HTTP layer
        turns into the 404 a gone workstream answers.
        """
        with self.lock:
            source = self.workstreams.get(source_ws_id)
            if source is None:
                raise KeyError("no such workstream: %s" % source_ws_id)
            source = copy.deepcopy(source)
        overrides.setdefault("kind", source["kind"])
        overrides.setdefault("persona", source.get("persona"))
        overrides.setdefault("skill", source.get("skill"))
        overrides.setdefault("model_alias", source.get("model_alias"))
        overrides.setdefault("messages", source.get("messages") or [])
        overrides.setdefault("tokens", source.get("tokens") or 0)
        # Title is derived from the carried transcript exactly as a create's
        # `initial_message` derives one, unless the caller named the fork.
        return self.create_workstream(**overrides)

    def rewind(self, ws_id, turns=1):
        """Drop the last `turns` user turns and everything after them.

        A "turn" is a user message plus the assistant/tool rows answering it, so
        dropping one means finding the `turns`-th user row from the end and
        truncating there — not deleting the last N rows, which would leave half a
        turn and make the next reply read as a continuation of a prompt that no
        longer exists. The real endpoint clamps to the available count
        (RewindRequest: "Clamped to the available turn count"), so asking to drop
        five turns from a two-turn conversation empties it rather than failing.

        Returns `{dropped, remaining, turns}` where `dropped` counts the ROWS
        removed, because that is what an assertion about a transcript wants.
        """
        if isinstance(turns, bool) or not isinstance(turns, int) or turns < 1:
            raise ValueError("turns must be an integer of 1 or greater")
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            rows = list(record.get("messages") or [])
            cut = len(rows)
            seen = 0
            for position in range(len(rows) - 1, -1, -1):
                if rows[position].get("role") == "user":
                    seen += 1
                    cut = position
                    if seen >= turns:
                        break
            else:
                # Fewer user turns than asked for: everything goes. Reached only
                # when the loop ran out without hitting `turns`, including a
                # transcript with no user turn at all.
                cut = 0
            dropped = len(rows) - cut
            record["messages"] = rows[:cut]
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return {"dropped": dropped, "remaining": len(record["messages"]),
                    "turns": turns}

    # -- prompt submission (OTI-5738) --------------------------------------

    def send_turn(self, ws_id, message, reply=DEFAULT_REPLY, force_approval=False):
        """Append a user turn and its canned assistant reply, as one operation.

        The whole point of this method, rather than two calls to
        `append_message()`, is the lock: transcript, counters, `updated_at` and
        the optional approval all move together. A chat polling detail while a
        send is in flight either sees the session before the send or both turns
        after it — never a user message with no reply and a token count that has
        not caught up. That half-state is exactly what a flaky test would be
        written against, and it would be the mock's fault rather than the
        client's.

        This is where the mock's "no agent behaviour" line is drawn and made
        explicit: the reply is `reply`, a string handed in by the caller (from
        the environment, via `server.Config`), not anything derived from the
        message. No model is called, no tool runs, nothing is timed. Two sends
        of the same text produce two identical turns, which is what makes a
        transcript assertion possible at all.

        `force_approval` is the approval-path hook: it parks the session in
        `attention` with a `pending_approval_details` cycle, so a test does not
        need a real gate thread (which this server will never have) to exercise
        the approve/deny UI. The flag is per send, so a test can drive the same
        session from a normal reply to a gated one.

        Returns the two stored rows plus the counters after the write, so a
        handler can answer without re-reading the record.
        """
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message must be a non-empty string")
        body = message.strip()
        if not isinstance(reply, str):
            raise ValueError("reply must be a string")

        user_row = normalise_message({"role": "user", "content": body}, index=0)
        assistant_row = normalise_message(
            {"role": "assistant", "content": reply}, index=1,
            # A hair after the user turn, so a transcript read back sorts the way
            # a conversation reads even though the two rows were built together.
            default_timestamp=float(user_row["timestamp"]) + 0.001,
        )

        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            rows = list(record.get("messages") or [])
            rows.append(user_row)
            rows.append(assistant_row)
            record["messages"] = rows
            if not record.get("title"):
                record["title"] = _derived_title(user_row)

            # Counters: both sides of the turn, so a session that has had one
            # exchange reports a size that grows with the conversation rather
            # than staying at the create's zero.
            record["tokens"] = int(record.get("tokens") or 0) + (
                estimate_tokens(body) + estimate_tokens(reply)
            )
            # `tool_calls` is deliberately untouched: no tool is executed by this
            # server, and a send that incremented it would be the mock claiming
            # agent work it did not do.

            if force_approval:
                # attention, not idle: `sync_from_server` maps a pending approval
                # to attention regardless of the raw state, so answering idle
                # with a pending cycle would hand the addon a contradiction it
                # silently corrects instead of a state a test can assert on.
                record["state"] = "attention"
                record["pending_approval_details"] = copy.deepcopy(
                    list(DEFAULT_APPROVAL_DETAILS)
                )
                record["activity"] = "Waiting for approval"
                record["activity_state"] = "attention"
            else:
                # The turn is complete the moment it is written (there is
                # nothing to wait for), so the session is idle again rather than
                # stuck in `thinking`, which would make every chat poll show a
                # spinner for work that already finished.
                record["state"] = "idle"

            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return {
                "user": copy.deepcopy(user_row),
                "assistant": copy.deepcopy(assistant_row),
                "message_count": len(rows),
                "tokens": record["tokens"],
                "tool_calls": record["tool_calls"],
                "state": record["state"],
                "pending_approval_details": copy.deepcopy(
                    record["pending_approval_details"]
                ),
            }

    def force_approval(self, ws_id, details=None):
        """Park a session in `attention` with a pending approval cycle.

        The in-process twin of `POST /v1/api/admin/mock/seed`'s
        `pending_approval_details`: a test that can import this module should not
        have to drive an HTTP request to arrange an approval. Also the way to
        put an approval on a session *after* it exists, which seeding cannot do.

        `details=None` uses `DEFAULT_APPROVAL_DETAILS` (one cycle, one tool
        call). Returns the stored record.
        """
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            record["pending_approval_details"] = copy.deepcopy(
                list(DEFAULT_APPROVAL_DETAILS if details is None else details)
            )
            record["state"] = "attention"
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return copy.deepcopy(record)

    def clear_approval(self, ws_id):
        """Drop any pending approval and return the session to `idle`.

        The unconditional half of `resolve_approval`: no decision is recorded and
        nothing is validated, which is what a fixture wants ("put this session
        back to idle") and what `POST .../approve` must NOT do, since it has a
        body saying which way a person decided. Kept separate so a test can reset
        a session without pretending somebody approved something.
        """
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            record["pending_approval_details"] = []
            if record["state"] == "attention":
                record["state"] = "idle"
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return copy.deepcopy(record)

    def resolve_approval(self, ws_id, approved, feedback=None, cycle_id=None,
                         call_id=None):
        """Resolve one pending approval cycle, as `POST .../approve` does.

        Approve and deny are the same operation here, because they are the same
        operation on a real server: a decision is recorded and the cycle stops
        being pending. What differs is only which way the agent was told to go,
        and the mock has no agent to tell — so the decision is echoed back and
        the *state* change is identical. Reproducing a difference in state
        between approve and deny would be inventing behaviour.

        The write is one locked operation (transcript untouched, counters
        untouched, `tool_calls` deliberately not moved — no tool ran) for the
        same reason `send_turn` is: a chat polling detail mid-resolution must
        see the session either waiting for a person or finished with that
        question, never a cleared approval list reported alongside `attention`.

        Which cycle:

        * `cycle_id` or `call_id` given -> that exact cycle, or `StaleApproval`
          when it is not pending (the 409 "stale cycle_id" a second click on
          an old prompt gets);
        * neither given -> the first pending cycle, which is what
          `turnstone_session.action_approve` relies on (it always sends the
          cycle id it recorded, but a hand-rolled curl may not);
        * nothing pending -> `resolved: False` and no change, which the handler
          answers as 200 `{"status": "ok", "cycle_id": null}` exactly as
          `ApproveResponse` documents ("or null when none was pending").

        Returns a dict rather than a record: a handler needs the cycle that was
        resolved and whether there was one, and the record only to answer the
        post-resolution state.
        """
        if not isinstance(approved, bool):
            raise ValueError("approved must be true or false")
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            pending = list(record.get("pending_approval_details") or [])

            if cycle_id or call_id:
                match = _find_cycle(pending, cycle_id=cycle_id, call_id=call_id)
                if match is None:
                    raise StaleApproval(
                        "stale cycle_id: %s is not pending on %s"
                        % (cycle_id or call_id, ws_id)
                    )
            elif pending:
                # The first live cycle: the addon resolves one prompt per click
                # (`action_approve` sends pending[0]'s cycle_id), so a caller
                # that names nothing means that one.
                match = 0
            else:
                # Nothing to resolve. Not an error: the caller's decision may
                # simply have landed a moment before this request (two chats on
                # one session), and the honest answer is "no cycle was pending
                # when you clicked", which is `ApproveResponse`'s null.
                return {
                    "resolved": False,
                    "cycle_id": None,
                    "ws_id": ws_id,
                    "record": copy.deepcopy(record),
                }

            envelope = pending[match]
            resolved_cycle = envelope.get("cycle_id")
            record["pending_approval_details"] = pending[:match] + pending[match + 1:]
            if not record["pending_approval_details"]:
                # attention -> idle is the whole visible effect of a decision: the
                # prompt is gone and nothing is running. `thinking` would be the
                # mock claiming a resumed turn it will never run, and it is not
                # hypothetical — `scripts/dev-seed.py` seeds ws-dev-3 as
                # `thinking` with a pending cycle (a coordinator whose children
                # are still out), so a rule that only moved `attention` left the
                # dev fixture reading "Waiting for approval" on a session with
                # nothing left to approve.
                #
                # Gated on nothing being LEFT: a session with two cycles that
                # resolved one is still waiting for a person, and reporting it
                # idle would take the second prompt off a screen that should
                # still be showing it. The addon maps a non-empty pending list
                # to attention anyway, so an idle state there would be the same
                # contradiction `send_turn` avoids.
                #
                # `error` and `closed` are left alone: neither becomes idle just
                # because a question about a tool call was answered.
                if record["state"] not in ("error", "closed"):
                    record["state"] = "idle"
                # The activity strings are what the rail renders under the name.
                # Leaving "Waiting for approval" on an idle session is the exact
                # contradiction `send_turn` avoids by clearing them on a reply.
                record["activity"] = ""
                record["activity_state"] = ""
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return {
                "resolved": True,
                "cycle_id": resolved_cycle,
                "ws_id": ws_id,
                # Echoed so a handler can answer what was decided without
                # re-reading the request body it already validated.
                "approved": approved,
                "feedback": feedback,
                "record": copy.deepcopy(record),
            }

    # -- the send queue (OTI-5954) -----------------------------------------
    #
    # A message that answered `queued` is HELD: it is not a transcript row yet,
    # because on a real server it is not one either — it dispatches when the live
    # turn finishes, and then as a coalesced user row (OTI-5828 measured two
    # follow-ups arriving as ONE row joined by "\n\n"). Holding the request is
    # what makes "was it queued or dispatched" observable at all: a client that
    # throws the `status` away cannot be told apart from one that kept it while
    # the transcript row is there either way.
    #
    # The queue lives on the workstream record under `queue`, so `reset()`,
    # `delete()` and retention's tombstones all handle it for free. Every method
    # here takes the lock and writes the record back, for the same reason the
    # transcript writers do: a poll and a send overlap on a threaded server.

    def next_msg_id(self):
        """The id a queued send is given. Sequential per reset, so it is nameable.

        A real server's `msg_id` is opaque. This one is `msg-000001`, `msg-000002`
        …, because a test that has to discover the id by parsing something must
        first have parsed exactly the thing under test.
        """
        with self.lock:
            while True:
                candidate = "msg-%06d" % next(self._msg_ids)
                if not any(
                    candidate == entry.get("msg_id")
                    for record in self.workstreams.values()
                    for entry in (record.get("queue") or [])
                ):
                    return candidate

    def queue(self, ws_id):
        """Everything held for this session, oldest first. `[]` when nothing is.

        A read surface for THIS module and for a test that imported it — not an
        HTTP endpoint. Turnstone 1.8.3 publishes no "list my queued messages",
        and adding one would be a shape a suite could assert against that no real
        server answers.
        """
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            return copy.deepcopy(list(record.get("queue") or []))

    def enqueue(self, ws_id, message, status="queued", deferred=False,
                priority=None, client_send_id=None, attachment_ids=None):
        """Hold one message on the session's queue and answer its `msg_id`.

        `status` is `queued` (the interjection queue), `queued` with
        `deferred=True` (the deferred-send list — a different promise), or
        `forbidden` for a client whose send came back `queue_full` /
        `attachments_busy`. A progress-mode client enqueues on all three so the
        message really is there for `DELETE .../send` to remove — Turnstone's own
        words are *"retry when idle"*, and the client is the one retrying — while
        a production-mode client leaves a refused message with its sender.

        Nothing in the transcript moves and `state` is untouched: a queued send
        lands behind a turn that is still running, so the session is still
        working afterwards. That is the fact the whole queue UI exists to show,
        and it is why a queue test seeds the session `thinking` in the first
        place.

        Returns the stored entry (a copy).
        """
        if status not in SEND_STATUSES or status == "ok":
            raise ValueError(
                "an enqueued message answers %s, not %r"
                % ("/".join(s for s in SEND_STATUSES if s != "ok"), status)
            )
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message must be a non-empty string")
        if not isinstance(deferred, bool):
            raise ValueError("deferred must be true or false")
        if attachment_ids is None:
            # A direct caller (a test importing this module) has no request body
            # to default it from, and "no attachments" is the ordinary case.
            attachment_ids = []
        if not isinstance(attachment_ids, list) or not all(
            isinstance(a, str) for a in attachment_ids
        ):
            raise ValueError("attachment_ids must be a list of strings")
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            msg_id = self.next_msg_id()
            entry = {
                "msg_id": msg_id,
                "message": message,
                "status": status,
                "deferred": deferred,
                "priority": priority,
                "client_send_id": client_send_id,
                "attachment_ids": list(attachment_ids),
                "queued_at": time.time(),
            }
            record["queue"] = list(record.get("queue") or []) + [entry]
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return copy.deepcopy(entry)

    def dequeue(self, ws_id, msg_id):
        """Retract one held message, as `DELETE .../send` does.

        `removed` when the queue had that id, `not_found` when it did not — the
        two 200s 1.8.3 documents. An id that was already dequeued and one that
        was never issued answer the same thing, on purpose: the real endpoint
        cannot tell them apart either, and a client that double-clicks Remove must
        not get an error for a message that is, once more, not going to be sent.

        Dequeueing an id that belongs to ANOTHER session is `not_found` too: the
        id is scoped to the workstream in the path, so a bug that names the wrong
        session must not silently cancel something else's message.

        Returns `{status, ws_id, msg_id, entry}` — `entry` is `None` for
        `not_found`, and the removed entry otherwise so an assertion can check
        WHICH message went.
        """
        if not isinstance(msg_id, str) or not msg_id.strip():
            raise ValueError("msg_id must be a non-empty string")
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)
            queue = list(record.get("queue") or [])
            for position, entry in enumerate(queue):
                if entry.get("msg_id") != msg_id:
                    continue
                del queue[position]
                record["queue"] = queue
                # The session's state is deliberately NOT touched. Dequeueing a
                # message does not stop the turn it was queued behind, so a
                # session armed `thinking` stays working with one message fewer
                # to deliver — the strip empties, the spinner does not.
                record["updated_at"] = time.time()
                self.workstreams[ws_id] = record
                return {
                    "status": "removed",
                    "ws_id": ws_id,
                    "msg_id": msg_id,
                    "entry": copy.deepcopy(entry),
                    "remaining": len(queue),
                    "state": record["state"],
                }
            return {
                "status": "not_found",
                "ws_id": ws_id,
                "msg_id": msg_id,
                "entry": None,
                "remaining": len(queue),
                "state": record["state"],
            }

    def release_queue(self, ws_id, reply=DEFAULT_REPLY):
        """Dispatch every held message, as the end of the running turn does.

        The other half of `enqueue`: a test that has watched a message be queued
        and knows the client showed it has to be able to let it land, or the
        "arrives when the current step finishes" half of the promise is untestable
        — the exact gap this ticket exists to close, one level down.

        Interjected messages (`status: "queued"`, not deferred) are released as
        ONE turn: that is what the real server does (OTI-5828: two follow-ups
        arriving as a single user row, joined by "\n\n"). Deferred messages go as
        ordinary full-fidelity sends, one each, in queue order, because 1.8.3 says
        a deferred send "dispatches as an ordinary full-fidelity send
        afterwards — it is NOT in a live turn's interjection queue". A message a
        client was told `queue_full`/`attachments_busy` about and enqueued anyway
        is released with the rest, because "retry when idle" ends here.

        The session goes `idle` (the work it was waiting on finished) and the
        held list is emptied, all in the same locked write as the transcript.

        Returns `{released, turns, state}`: how many held messages were
        dispatched, the rows appended, and the session state afterwards.
        """
        if not isinstance(reply, str):
            raise ValueError("reply must be a string")
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            held = list(record.get("queue") or [])
            if not held:
                return {"released": 0, "turns": [], "state": record["state"]}

            rows = list(record.get("messages") or [])
            appended = []
            now = time.time()
            interjections = [e for e in held if not e.get("deferred")]
            deferred = [e for e in held if e.get("deferred")]

            def _append(prompt):
                user_row = normalise_message(
                    {"role": "user", "content": prompt}, index=0,
                    default_timestamp=now + len(appended) * 0.001,
                )
                assistant_row = normalise_message(
                    {"role": "assistant", "content": reply}, index=1,
                    default_timestamp=float(user_row["timestamp"]) + 0.0005,
                )
                rows.append(user_row)
                rows.append(assistant_row)
                appended.extend([user_row, assistant_row])
                record["tokens"] = int(record.get("tokens") or 0) + (
                    estimate_tokens(prompt) + estimate_tokens(reply)
                )

            if interjections:
                # Coalesced exactly as the real queue does it: one user row, the
                # prompts joined by a blank line. Two separate rows would be a
                # transcript the real server cannot produce, and a UI test could
                # then pass against a merge that does not happen.
                _append("\n\n".join(entry["message"] for entry in interjections))
            for entry in deferred:
                _append(entry["message"])

            record["messages"] = rows
            if not record.get("title") and rows:
                record["title"] = _derived_title(rows[0])
            record["queue"] = []
            if record["state"] not in ("error", "closed"):
                record["state"] = "idle"
            record["activity"] = ""
            record["activity_state"] = ""
            record["updated_at"] = time.time()
            self.workstreams[ws_id] = record
            return {
                "released": len(held),
                "turns": copy.deepcopy(appended),
                "state": record["state"],
                "message_count": len(rows),
                "tokens": record["tokens"],
            }

    # -- cancelling the running turn (OTI-5961) ----------------------------
    #
    # `POST .../cancel` is the last of the five turn-control paths to get
    # behaviour. Until this ticket it was a 501 stub, so the SUCCESS branch of
    # Stop (`acknowledgeStop`'s "Stopped. The agent is no longer working on that
    # turn.") had never been produced against any server the project can reach.
    #
    # What 1.8.3 documents, quoted from `openapi.json` (read 2026-12-02):
    #
    #   POST /v1/api/workstreams/{ws_id}/cancel
    #     summary: "Cancel in-flight generation on the coordinator session"
    #     description: "Cooperatively stops the active generation and resolves
    #       every pending approval cycle. Set ``force=true`` to retire a stuck
    #       worker immediately. The response includes a redacted snapshot of
    #       work dropped by the cancellation."
    #     requestBody required: false
    #     responses: 200, 403, 404, 503
    #
    #   POST /v1/api/route/workstreams/{ws_id}/cancel
    #     summary: "Proxy cancel to routed node"   (no description)
    #     requestBody required: true
    #     responses: 200, 400, 404, 502, 503
    #
    #   CancelRequest:  {"force": boolean, default false}
    #   CancelResponse: {"status": string, default "ok"},
    #                   {"dropped": object, open, "keys are omitted when not
    #                    observable"}
    #
    # So the ENVELOPE and the status word are the spec's, not a guess. What the
    # spec does NOT say is what `state` the session reports afterwards, whether a
    # held queue survives, and what a cancel on an idle session answers. Those
    # three are this mock's assumptions, each labelled in README.md.

    def cancel(self, ws_id, force=False):
        """End the running turn — the state half of `POST .../cancel`.

        One locked write that moves everything a cancel changes, for the same
        reason `send_turn` is one write: a chat polling detail must never see the
        session already `idle` with its approval list still full, or the queue
        still listed as deliverable when the turn that would deliver it is gone.

        What moves, and why each one:

        * `state` -> `idle`. **Assumption.** The spec declares no state for this
          path (the only enumerated states are the cluster feed's `running`,
          `thinking`, `attention`, `idle`, `error` filter values), and there is no
          `stopped`/`cancelled` anywhere in the 450 KB document. `idle` is the
          choice because it is the one value that is simultaneously (a) in the
          documented set, (b) the state a session is in when a turn is over, and
          (c) the state the addon's `_map_state` already reads as "Ready", which
          is what makes the client's success branch reachable: `acknowledgeStop`
          branches on `agentIsWorking()`, and `idle` is a `SETTLED_STATE`, so it
          reports "Stopped. The agent is no longer working on that turn."

        * `activity` / `activity_state` -> `""`. Clearing them is not a guess: a
          non-empty `activity` is the mock's own "working now" line, and leaving
          "Reading invoice lines" on an idle session is the contradiction
          `send_turn` and `resolve_approval` already avoid. `agentIsWorking`
          reads the activity as a tiebreaker, so an uncleared string would send
          the browser down the *failure* branch against a cancel that succeeded.

        * `pending_approval_details` -> `[]`. This is **spec'd, not assumed**: the
          coordinator description says a cancel *"resolves every pending approval
          cycle"*. Resolving here is not the same as approving — nothing is
          resumed and no decision is recorded; the cycles simply stop being
          pending, which is what the sentence says happens.

        * `queue` -> `[]`. **Assumption, and the one to revisit.** The spec says
          nothing about a held interjection queue on this path. The conservative
          reading is taken — the queue dies with the turn it was queued behind —
          and the dropped entries are reported in `CancelResponse.dropped` so the
          caller is told what it lost rather than discovering it. README.md's
          divergence table says in as many words that this is unverified against a
          real server.

        * the transcript is NOT touched. A cancel ends a turn; it does not un-say
          what was already said, and 1.8.3's history description mentions
          cancellation *markers* appearing "when present" — which this mock does
          not produce, because it has no live generation to leave one behind.

        `force` is accepted and changes nothing here: the spec uses it to
        "abandon the stuck worker thread immediately", and this server has no
        worker thread and no cooperative phase, so both modes land on the same
        one-write end state. It is validated as a boolean by the handler so a
        caller that sends nonsense is told, and echoed on the RESPONSE body (not
        in `dropped`, which is pending work) so a test can see which mode it
        asked for rather than inferring it from an identical answer.

        Idempotent, and a no-op writes nothing. A session that is already idle has
        no turn to end, so the answer is `status: "ok"` with the record untouched
        — not even `updated_at` moves. That is the same `ok` the spec documents as
        the default, and the honest one: the request's intent ("end the turn") is
        satisfied. `error` and `closed` are left in their state for the same
        reason (neither has a turn in flight) but their activity strings are
        cleared, since a stale "Working…" on a settled session is exactly what
        the client's Stop button misreads. The 403 the spec declares is an
        authorization refusal, and this mock has exactly one bearer token and no
        per-workstream grants, so it has no honest way to produce one (README
        divergence, alongside the existing no-auth row).

        Returns a dict for the handler: `record` (post-cancel, for the state),
        `dropped` (what the cancellation took), plus `changed` and
        `previous_state` so a test can tell a real cancel from a second click.
        """
        if not isinstance(force, bool):
            raise ValueError("force must be true or false")
        with self.lock:
            record = self.workstreams.get(ws_id)
            if record is None:
                raise KeyError("no such workstream: %s" % ws_id)
            record = copy.deepcopy(record)

            dropped = {}
            held = list(record.get("queue") or [])
            if held:
                # Reported so a caller learns what it lost. The shape is this
                # mock's: `CancelResponse.dropped` is an open object and the spec
                # only says keys are omitted when they are not observable. Both
                # keys below are genuinely "pending work affected by the
                # cancellation" — the spec's own definition of this object — which
                # is why the state the session left and the `force` flag are NOT
                # here: neither is pending work.
                dropped["queued"] = copy.deepcopy(held)
                record["queue"] = []

            pending = list(record.get("pending_approval_details") or [])
            if pending:
                dropped["approvals"] = copy.deepcopy(pending)
                # Spec: "resolves every pending approval cycle". All of them —
                # this is the one place a cancel differs from `resolve_approval`,
                # which deliberately resolves exactly one.
                record["pending_approval_details"] = []

            # Which states a cancel may move.
            #
            # `closed` is terminal and `error` means the last turn already
            # ended: neither has a turn in flight to stop, and flipping either
            # to `idle` would be the mock claiming a recovery nobody asked for.
            # `idle` is already what a cancel produces — a second click is a
            # no-op, which is what makes the handler idempotent. Everything else
            # is a working state (`thinking`, `running`, `attention`, `busy`, or
            # anything a future server invents) and becomes `idle`.
            previous = record["state"]
            if previous not in ("idle", "error", "closed"):
                record["state"] = "idle"

            # The activity strings are the client's "still working" tiebreaker
            # (`agentIsWorking` reads them when the state is not a working one),
            # and an idle session can hold a stale one left by the turn before —
            # the shape `SETTLED_STATES` was written for. A cancel is exactly when
            # they must go, so they are cleared even when the state does not move.
            changed = bool(
                dropped
                or record["state"] != previous
                or record["activity"]
                or record["activity_state"]
            )
            record["activity"] = ""
            record["activity_state"] = ""

            if changed:
                record["updated_at"] = time.time()
                self.workstreams[ws_id] = record
            # A cancel with nothing to do writes nothing at all: not the record,
            # not `updated_at`. That is what makes "the second click did nothing"
            # observable, and it keeps a polling client's freshness arithmetic
            # honest — a cancel that bumped a timestamp without changing anything
            # would read as activity that never happened.
            return {
                "record": copy.deepcopy(record),
                "dropped": dropped,
                "changed": changed,
                "previous_state": previous,
            }

    # -- catalogue ---------------------------------------------------------

    def catalogue(self, name):
        """`skills`, `personas` or `models` — the list, as a copy."""
        with self.lock:
            return copy.deepcopy(getattr(self, name))

    def replace_catalogue(self, name, rows):
        """Swap a catalogue list (used by the admin path in tests)."""
        if name not in ("skills", "personas", "models"):
            raise ValueError("unknown catalogue: %r" % (name,))
        if not isinstance(rows, list):
            raise ValueError("%s must be a list" % name)
        with self.lock:
            setattr(self, name, copy.deepcopy(rows))
            return len(rows)

    # -- request log -------------------------------------------------------

    def log_request(self, entry):
        """Record one request. The log is the harness's evidence trail, so it
        is capped rather than unbounded: a polling chat would otherwise grow it
        without limit during a long test run.
        """
        with self.lock:
            self.request_seq += 1
            row = dict(entry, seq=self.request_seq, at=time.time())
            self.requests.append(row)
            if len(self.requests) > REQUEST_LOG_LIMIT:
                del self.requests[: len(self.requests) - REQUEST_LOG_LIMIT]
            return row

    def request_count(self):
        """Every request since reset, including ones dropped from the log."""
        with self.lock:
            return self.request_seq

    def request_log(self, limit=100, path_prefix=None, method=None):
        """The most recent requests, newest last (chronological reading order).

        Filters are for the common debugging questions: "what sends arrived"
        (`path_prefix=/v1/api/route`, `method=POST`) and "did anything call
        detail at all".
        """
        with self.lock:
            rows = self.requests
            if path_prefix:
                rows = [r for r in rows if r.get("path", "").startswith(path_prefix)]
            if method:
                rows = [r for r in rows if r.get("method") == method.upper()]
            return copy.deepcopy(rows[-limit:] if limit else rows)

    # -- introspection -----------------------------------------------------

    def snapshot(self):
        """Everything, JSON-safe. Served by `GET /admin/state`."""
        with self.lock:
            return {
                "node_id": NODE_ID,
                "started_at": self.started_at,
                "uptime_s": round(time.time() - self.started_at, 3),
                "workstreams": self.all(),
                "skills": copy.deepcopy(self.skills),
                "personas": copy.deepcopy(self.personas),
                "models": copy.deepcopy(self.models),
                "attachments": copy.deepcopy(self.attachments),
                "request_count": self.request_seq,
                "retention": self.retention.as_dict(),
                "expired": copy.deepcopy(self.expired_log[-EXPIRED_LOG_LIMIT:]),
            }


# The one instance the server uses. A module-level singleton rather than an
# object passed around because the admin path, the handlers and any in-process
# test helper all have to mean the same state.
STORE = MockState()


def reset():
    """Convenience wrapper so `state.reset()` reads well from a test."""
    return STORE.reset()
