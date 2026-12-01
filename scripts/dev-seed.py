"""Seed the persistent local dev stack. Run inside the Odoo container by dev-up.sh.

    docker compose -p oti_dev -f docker-compose.dev.yml \
        exec -T odoo odoo shell --config=/etc/odoo/odoo.conf -d turnstone_dev \
        < scripts/dev-seed.py

Not a script you run by hand (though you can — that is exactly the command
above, and `dev-up.sh` runs it for you). It is fed to `odoo shell` on stdin,
which for a non-tty executes the whole file as one program with `env` already
bound to a superuser environment. Settings come from the environment, because
that is what a compose `exec` can carry.

TWO MODES
---------
`OTI_DEV_SEED_MODE=ensure` (the default, what `dev-up.sh` uses on every run)
never destroys anything it did not make. It creates what is missing and leaves
what is there, so `dev-up.sh` can be run daily, or after a crash, without
undoing a rename or a favourite the owner set by hand.

`OTI_DEV_SEED_MODE=reset` (`dev-up.sh --reseed`) deletes the six seeded sessions
and empties the mock, then rebuilds them. Only rows carrying one of the seeded
`ws_id`s are touched; sessions the owner started from the UI are left alone.

WHY THE MOCK IS RE-SEEDED ON EVERY `up`, NOT JUST THE FIRST
-----------------------------------------------------------
`docker/mock-turnstone` keeps everything in memory and dies with the process, by
design (see its README: "No persistence. State dies with the process"). So after
`dev-down.sh` + `dev-up.sh` the mock comes back EMPTY while the Odoo mirror
still holds six sessions whose workstreams no longer exist — and the first sync
would then answer 404 and clear every transcript (`remote_gone`). Re-seeding the
mock is therefore part of bringing the stack up, not part of first-run setup.
It is cheap: six in-memory records over HTTP.

HOW THE SESSIONS ARE SEEDED, AND WHY THIS WAY
---------------------------------------------
Every session is built in two halves, both through the addon's own surface:

1. the **mock** gets a workstream with a pinned `ws_id` and a transcript, via
   the mock's control plane (`POST /v1/api/admin/mock/seed`) — this is the only
   way an Odoo record can have a conversation behind it without a real model
   running, and it is the same helper the test suite uses;
2. **Odoo** gets its mirror by calling `turnstone.session.adopt()`, which is the
   addon's own "attach to a workstream that already exists" path — it reads the
   detail, runs the real `sync_from_server()` inside the real transaction, and
   builds the transcript, the preview, the linked records and the subagent rows
   from the real parsers.

So nothing writes `turnstone.message` rows directly and nothing writes raw SQL.
What lands in the database is what the addon would have written had a person
attached to those sessions in the UI.

`adopt()` is run as the seeded administrator, because adopting a workstream that
is not a descendant of your own session is a manager-only act
(`_check_may_adopt`) — deliberately, since a transcript carries whatever the
agent read. The ordinary user's sessions are therefore adopted by the admin and
then **reassigned** to the ordinary user, exactly as a scheduled run started
outside Odoo would be, and each is re-synced as its new owner so the seed proves
the owner can read what it is given.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import timedelta

from odoo import api, fields

MOCK_URL = os.environ.get("OTI_DEV_MOCK_URL", "http://mock-turnstone:8099").rstrip("/")
MOCK_TOKEN = os.environ.get("OTI_DEV_MOCK_TOKEN", "dev-local-mock-token")
MODE = os.environ.get("OTI_DEV_SEED_MODE", "ensure")
ADMIN_LOGIN = os.environ.get("OTI_DEV_ADMIN_LOGIN", "oti-admin")
ADMIN_PASSWORD = os.environ.get("OTI_DEV_ADMIN_PASSWORD", "admin")
USER_LOGIN = os.environ.get("OTI_DEV_USER_LOGIN", "oti-user")
USER_PASSWORD = os.environ.get("OTI_DEV_USER_PASSWORD", "user")

# The tag every seeded workstream carries. `ws-dev-*` is also what `reset` uses
# to find the Odoo rows to delete, so a session the owner started from the UI
# (whose id the mock hands out as `ws-00000N`) can never match it.
SEED_PREFIX = "ws-dev-"

# The partner the multi-tool session "creates", so the linked-record chip in the
# chat opens a record that really exists instead of a bare id.
VENDOR_NAME = "Northwind On-Call Services"


def fail(message):
    """Stop loudly. A half-seeded dev stack is worse than a refused one."""
    print("SEED-ERROR: %s" % message)
    sys.exit(1)


def as_user(user):
    """An environment for `user` WITHOUT superuser rights.

    `record.with_user(user)` is not this: it keeps `env.su`, and a superuser
    environment both bypasses every record rule and reports every group as
    held. So the seed's owner-scoped and rule-checking work runs in a real
    environment for that user, and the "the ordinary user cannot see the admin's
    sessions" line at the end is an assertion rather than a hope.
    """
    return api.Environment(env.cr, user.id, dict(env.context))


def mock(method, path, body=None):
    """One call to the mock's control plane. Returns the parsed JSON body."""
    url = "%s/v1/api/admin/mock%s" % (MOCK_URL, path)
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", "Bearer %s" % MOCK_TOKEN)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode()[:500]
        fail("%s %s answered HTTP %s: %s" % (method, path, exc.code, detail))
    except urllib.error.URLError as exc:
        fail(
            "cannot reach the mock at %s (%s). Is the mock-turnstone service up?"
            % (MOCK_URL, exc.reason)
        )


# ---------------------------------------------------------------------------
# The six sessions
#
# Between them they cover what the chat UI has to survive, and each one is
# something a person would plausibly have asked an agent to do:
#
#   dev-1  a plain exchange                  — the baseline transcript
#   dev-2  a multi-tool run + a linked record — tool calls, a tool result, and
#                                               an Odoo record the agent created
#   dev-3  a PENDING APPROVAL (+ a subagent)  — the approval prompt, waiting on a
#                                               human, and a child in the rail
#   dev-4  a long tool output                 — a 20 KB log the mirror truncates,
#                                               which is the collapse/readability case
#   dev-5  an empty session                   — a session with no transcript at all
#   dev-6  the untitled placeholder           — a real conversation still called
#                                               "New session", which is the case
#                                               the title work exists for
#
# Titles are what Turnstone would title the session from its first turn. `title`
# is the field `_detail_vals()` adopts into `name` while the Odoo row is still
# called "New session"; dev-6 deliberately has none.
# ---------------------------------------------------------------------------

# A tool result big enough that `turnstone_message._render` truncates it (it cuts
# tool rows at 280 chars + "…"), and big enough that a real detail read has
# something worth truncating.
LONG_LOG = "\n".join(
    [
        "2026-11-30T23:58:%02dZ  reconciler  level=info  msg=\"tick\"  queue=42  inflight=3  lag_ms=%d"
        % (i % 60, 120 + i * 7)
        for i in range(240)
    ]
    + [
        "2026-11-30T23:59:41Z  reconciler  level=warn  msg=\"retrying\"  attempt=5  "
        "backoff_ms=3200  err=\"rpc error: code = Unavailable desc = connection closed before header\"",
        "2026-11-30T23:59:52Z  reconciler  level=error  msg=\"drain failed\"  "
        "object=\"Deployment/staging-api\"  reason=\"deadline exceeded after 30s\"",
        "--- 240 reconciler ticks, 5 retries, 1 drain failure ---",
    ]
)


def tool_call(call_id, name, arguments):
    """One canonical OpenAI tool call — the shape the mock normalises to anyway."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def build_specs(partner_id):
    """The six workstreams, built once per run so ids and text stay in step."""
    long_log_chars = len(LONG_LOG)
    return [
        {
            "ws_id": "ws-dev-1",
            "owner": "admin",
            "payload": {
                "kind": "interactive",
                "name": "Amsterdam patch window",
                "title": "Amsterdam patch window",
                "state": "idle",
                "model_alias": "mock-model",
                "tokens": 1840,
                "tool_calls": 0,
                "context_ratio": 0.06,
                "messages": [
                    {"role": "user", "content":
                        "Are we clear to patch the Amsterdam cluster on Thursday night? "
                        "I want to know whether anything is already booked in that window."},
                    {"role": "assistant", "content":
                        "Nothing else is booked in the window. Two scheduled jobs overlap "
                        "it, but both are retryable:\n\n"
                        "| Job | Runs at | Retryable |\n"
                        "| --- | --- | --- |\n"
                        "| nightly-inventory | 01:30 UTC | yes |\n"
                        "| invoice-reconcile | 02:00 UTC | yes |\n\n"
                        "Thursday 22:00–02:00 UTC is clear. I would still gate the patch on "
                        "`invoice-reconcile` finishing first — it holds the only write lock "
                        "on the accounts table."},
                ],
            },
        },
        {
            "ws_id": "ws-dev-2",
            "owner": "user",
            "payload": {
                "kind": "interactive",
                "name": "Crash-looping pods and a new vendor",
                "title": "Crash-looping pods and a new vendor",
                "state": "idle",
                "model_alias": "mock-model",
                "tokens": 6420,
                "tool_calls": 3,
                "context_ratio": 0.21,
                "messages": [
                    {"role": "user", "content":
                        "Two things: which pods in prod are crash-looping right now, and "
                        "then make me a contact record for Northwind On-Call Services — their "
                        "billing entity changed and I need somewhere to hang the invoices."},
                    {"role": "assistant", "content": "Checking the cluster first.",
                     "tool_calls": [
                         tool_call("call-dev2-1", "mcp__kube__pods_list",
                                   {"namespace": "prod", "label_selector": "tier=api"}),
                     ]},
                    {"role": "tool", "tool_call_id": "call-dev2-1", "content":
                        '{"items": [{"name": "api-7d9c-2f4xk", "namespace": "prod", "phase": "Running", '
                        '"restarts": 0}, {"name": "api-7d9c-9m1qv", "namespace": "prod", "phase": '
                        '"CrashLoopBackOff", "restarts": 14, "reason": "OOMKilled"}, '
                        '{"name": "api-7d9c-4p8zn", "namespace": "prod", "phase": '
                        '"CrashLoopBackOff", "restarts": 11, "reason": "OOMKilled"}]}'},
                    {"role": "assistant", "content":
                        "Two pods, both `api-7d9c-*`, both OOMKilled at a 512Mi limit — the same "
                        "signature as the September incident. Restart counts 14 and 11.\n\n"
                        "Northwind is created:",
                     "tool_calls": [
                         tool_call("call-dev2-2", "mcp__odoo__odoo_create",
                                   {"model": "res.partner",
                                    "values": {"name": VENDOR_NAME, "is_company": True,
                                               "supplier_rank": 1}}),
                     ]},
                    {"role": "tool", "tool_call_id": "call-dev2-2",
                     "content": json.dumps({"id": partner_id})},
                    {"role": "assistant", "content":
                        "Done. The contact is linked above; the two pods want a memory-limit "
                        "bump to 768Mi and a rolling restart, not a redeploy."},
                ],
            },
        },
        {
            "ws_id": "ws-dev-3",
            "owner": "admin",
            "payload": {
                "kind": "coordinator",
                "name": "Q4 invoice reconciliation",
                "title": "Q4 invoice reconciliation",
                "state": "thinking",
                # `pending_approval_details` is what makes this a session that is
                # WAITING FOR A PERSON: the addon maps a non-empty list to
                # `state=attention` whatever the raw state says, and the chat
                # renders cycle → items[] as one prompt.
                "pending_approval_details": [
                    {
                        "cycle_id": "cycle-dev3-1",
                        "call_id": "call-dev3-9",
                        "judge_pending": False,
                        "items": [
                            {
                                "call_id": "call-dev3-9",
                                "header": "Approval required",
                                "preview": "odoo_write(model='account.move', ids=[42, 43], "
                                           "values={'invoice_date': '2026-11-30'})",
                                "func_name": "mcp__odoo__odoo_write",
                                "approval_label": "Re-date two draft invoices",
                                "needs_approval": True,
                                "heuristic_verdict": "ask",
                            }
                        ],
                    },
                ],
                "tokens": 11250,
                "tool_calls": 6,
                "context_ratio": 0.42,
                "activity": "Waiting for approval to re-date 2 invoices",
                "activity_state": "attention",
                "messages": [
                    {"role": "user", "content":
                        "Reconcile the Q4 invoices before the board pack. If the November "
                        "drafts are dated wrong, fix them."},
                    {"role": "assistant", "content":
                        "I split this across two children: one reads the invoice lines, one "
                        "matches them against the purchase orders. Both are done.\n\n"
                        "Three of the eleven November drafts carry an October date. I can "
                        "re-date all three, but writing to `account.move` needs your approval "
                        "first — the prompt is above."},
                ],
            },
        },
        {
            # Turnstone spawns children as their own workstreams; the rail and the
            # chat's subagent panel read them off the cluster feed by
            # `parent_ws_id`. Seeded so the tree has something in it — the panel
            # then offers "attach" for the child, which is the real flow.
            "ws_id": "ws-dev-3-child",
            "owner": "admin",
            "child": True,
            "payload": {
                "kind": "interactive",
                "parent_ws_id": "ws-dev-3",
                "name": "November invoice lines",
                "title": "November invoice lines",
                "state": "thinking",
                "tokens": 4880,
                "tool_calls": 4,
                "context_ratio": 0.18,
                "activity": "Reading invoice lines",
                "activity_state": "thinking",
                "messages": [
                    {"role": "user", "content":
                        "Read every draft invoice dated in November and report the ones whose "
                        "invoice_date disagrees with their lines."},
                    {"role": "assistant", "content":
                        "Eleven drafts. Three disagree: INV/2026/0412, INV/2026/0417 and "
                        "INV/2026/0423 all carry an October `invoice_date` with November lines."},
                ],
            },
        },
        {
            "ws_id": "ws-dev-4",
            "owner": "user",
            "payload": {
                "kind": "interactive",
                "name": "Overnight deploy triage",
                "title": "Overnight deploy triage",
                "state": "idle",
                "model_alias": "mock-model",
                "tokens": 41260,
                "tool_calls": 9,
                "context_ratio": 0.64,
                "messages": [
                    {"role": "user", "content":
                        "The 02:00 deploy to staging failed and nobody was awake. Pull the "
                        "reconciler log and tell me what actually broke."},
                    {"role": "assistant", "content": "Pulling the last hour of the reconciler.",
                     "tool_calls": [
                         tool_call("call-dev4-1", "mcp__kube__logs",
                                   {"deployment": "reconciler", "namespace": "staging",
                                    "since": "1h", "tail": 500}),
                     ]},
                    {"role": "tool", "tool_call_id": "call-dev4-1", "content": LONG_LOG},
                    {"role": "assistant", "content":
                        "It is not the deploy. The reconciler was already unhealthy before "
                        "the rollout: five retries against the API server, then a drain that "
                        "hit a 30s deadline on `Deployment/staging-api`. The rollout is the "
                        "first thing that *needed* a drain, which is why it is where the "
                        "failure surfaced.\n\n"
                        "The underlying error is a connection closed before headers — that is "
                        "the API server's keepalive expiring under a 30s client deadline. "
                        "Raise `KUBE_CLIENT_TIMEOUT` above the keepalive, or the retry storm "
                        "will keep masking real drain failures.\n\nThe full log is above — "
                        "%d bytes, truncated in this transcript on purpose."
                        % long_log_chars},
                ],
            },
        },
        {
            "ws_id": "ws-dev-5",
            "owner": "admin",
            "payload": {
                "kind": "interactive",
                "name": "What changed in staging overnight?",
                "title": "What changed in staging overnight?",
                "state": "idle",
                "messages": [],
                "tokens": 0,
                "tool_calls": 0,
                "context_ratio": 0.0,
            },
        },
        {
            # THE UNTITLED CASE. No `title`, and the mock's own `name` is the
            # placeholder Odoo uses too, so `_detail_vals()` has nothing to adopt
            # and the rail row stays "New session" over a real conversation —
            # which is the defect the title work has to make visible and fix.
            "ws_id": "ws-dev-6",
            "owner": "user",
            "payload": {
                "kind": "interactive",
                "name": "New session",
                "title": None,
                "state": "idle",
                "model_alias": "mock-model",
                "tokens": 2260,
                "tool_calls": 0,
                "context_ratio": 0.08,
                "messages": [
                    {"role": "user", "content":
                        "Remind me what we decided about the retry policy — I have lost the "
                        "thread and I do not want to re-litigate it in the standup."},
                    {"role": "assistant", "content":
                        "Three decisions, all from the 12 November review:\n\n"
                        "1. Retries are capped at five, with exponential backoff from 200ms.\n"
                        "2. A retry never re-sends a write that already committed — the "
                        "checksum goes in the idempotency key.\n"
                        "3. Anything still failing after the fifth retry goes to the dead "
                        "letter queue rather than retrying forever.\n\n"
                        "The open item was the dead-letter drain owner, which is still "
                        "unassigned."},
                ],
            },
        },
    ]


# ---------------------------------------------------------------------------
# Odoo-side setup
# ---------------------------------------------------------------------------


def ensure_user(login, name, password, group_xmlids):
    """Create or update one seeded login, and make sure the password is the printed one.

    The password is reset on every run on purpose: these two accounts are
    fixtures, and "the login on screen does not work" is the one failure a dev
    stack must not have. If you want different credentials, change the
    constants at the top of this file (they are read from the environment, so
    `dev-up.sh` prints whatever it used).
    """
    Users = env["res.users"].with_context(active_test=False)
    groups = [env.ref(xmlid) for xmlid in group_xmlids]
    vals = {"name": name, "login": login, "password": password, "group_ids": [(6, 0, [g.id for g in groups])]}
    user = Users.search([("login", "=", login)], limit=1)
    if user:
        user.write(vals)
        if not user.active:
            user.action_unarchive()
    else:
        user = Users.create(vals)
    return user


def ensure_connection():
    """The connection every seeded session points at. Re-asserted each run.

    `base_url` + `company_id` is the model's own uniqueness constraint, so this
    search is the upsert. The token is rewritten every run because the seeded
    stack's token is a constant (`OTI_DEV_MOCK_TOKEN`) that has to match
    whatever the mock container was started with — a stale token in a persisted
    database is a 401 on every session, and re-running `dev-up.sh` is the
    obvious thing to try, so it has to be the fix.
    """
    Connection = env["turnstone.connection"].sudo()
    conn = Connection.search(
        [("base_url", "=", MOCK_URL), ("company_id", "=", env.company.id)], limit=1
    )
    vals = {
        "name": "Mock Turnstone (local dev)",
        "base_url": MOCK_URL,
        "api_token": MOCK_TOKEN,
        "is_default": True,
        "default_model": "mock-model",
    }
    if conn:
        conn.write(vals)
    else:
        conn = Connection.create(vals)
    # The connection's own test pulls the catalogue (skills and personas) as
    # part of a successful test, so one call both proves the mock is reachable
    # and makes the new-session form usable. It raises on failure, which is the
    # right outcome for a seed: a stack whose one server does not answer is not
    # a usable dev environment.
    conn.action_test_connection()
    return conn


def ensure_vendor():
    """The contact the multi-tool session says it created."""
    Partner = env["res.partner"].sudo()
    partner = Partner.search([("name", "=", VENDOR_NAME)], limit=1)
    if not partner:
        partner = Partner.create({
            "name": VENDOR_NAME,
            "is_company": True,
            "comment": "Seeded by scripts/dev-seed.py so the chat's linked-record chip "
                       "opens a record that exists.",
        })
    return partner


def existing_seeded_sessions():
    """The Odoo mirrors of the seeded workstreams, archived rows included."""
    return env["turnstone.session"].with_context(active_test=False).sudo().search(
        [("ws_id", "like", SEED_PREFIX + "%")]
    )


def now_minus(**kwargs):
    return fields.Datetime.now() - timedelta(**kwargs)


def main():
    if MODE not in ("ensure", "reset"):
        fail("OTI_DEV_SEED_MODE must be 'ensure' or 'reset', not %r" % (MODE,))

    # -- the mock ----------------------------------------------------------
    mock("GET", "/state")  # fail early and clearly if the mock is not there

    if MODE == "reset":
        doomed = existing_seeded_sessions()
        print("seed: reset — removing %d seeded session(s) and emptying the mock"
              % len(doomed))
        doomed.unlink()
        env.cr.commit()
        mock("POST", "/reset")
    else:
        print("seed: ensure — leaving existing rows alone")

    # -- users, connection, and the record the transcript links to ---------
    admin_group = "turnstone_integration.group_turnstone_manager"
    user_group = "turnstone_integration.group_turnstone_user"
    admin = ensure_user(
        ADMIN_LOGIN, "Turnstone Admin (dev)", ADMIN_PASSWORD,
        [admin_group, "base.group_system"],
    )
    # `base.group_user` is not decoration: without it Odoo treats the account as
    # non-internal, `/web/session/authenticate` reports `is_internal_user: false`
    # and `/odoo` redirects straight back to `/web/login_successful`. The JSON-RPC
    # routes the seed verifies (`/turnstone/bootstrap`) still answer — which is how
    # OTI-5897 passed while the chat UI was unreachable in a browser for this user.
    # This login exists to click the chat, so it gets the web client. It grants
    # nothing Turnstone-side: visibility is still the record rules', and this user
    # still sees only the three sessions it owns.
    ordinary = ensure_user(
        USER_LOGIN, "Turnstone User (dev)", USER_PASSWORD,
        [user_group, "base.group_user"],
    )
    conn = ensure_connection()
    partner = ensure_vendor()
    print("seed: connection %r answers; catalogue %d skill(s), %d persona(s)"
          % (conn.name, conn.skill_count, conn.persona_count))

    # -- the workstreams ---------------------------------------------------
    specs = build_specs(partner.id)
    state = mock("GET", "/state") or {}
    live = {row.get("id") for row in (state.get("workstreams") or [])}
    seeded_now, kept = 0, 0
    for spec in specs:
        if spec["ws_id"] in live:
            # The mock still holds it (no restart since the last `up`), so
            # re-seeding would either 409 or, with a pinned id, replace a
            # transcript that is already correct.
            kept += 1
            continue
        mock("POST", "/seed", dict(spec["payload"], ws_id=spec["ws_id"]))
        seeded_now += 1
    print("seed: mock holds %d workstream(s) — %d seeded now, %d already there"
          % (len(specs), seeded_now, kept))

    # -- the Odoo mirrors --------------------------------------------------
    #
    # Two environments: the seed's own admin work (adoption, ownership
    # handover, presentational timestamps) and a REAL non-superuser environment
    # per owner, which is what proves the record rules rather than bypassing
    # them (`with_user` keeps `env.su`).
    Session = env["turnstone.session"].sudo()
    owners = {"admin": admin, "user": ordinary}
    owner_envs = {key: as_user(user) for key, user in owners.items()}
    # Staggered so the rail reads like a working day rather than like a script
    # that ran in one second — and so the order is the same on every run.
    activity = {
        "ws-dev-4": now_minus(minutes=12),
        "ws-dev-3": now_minus(minutes=47),
        "ws-dev-1": now_minus(hours=2),
        "ws-dev-2": now_minus(days=1, hours=-1),
        "ws-dev-6": now_minus(days=1, hours=-5),
        "ws-dev-5": now_minus(days=3),
    }

    for spec in specs:
        owner = owners[spec["owner"]]
        session = Session.with_context(active_test=False).search(
            [("ws_id", "=", spec["ws_id"]), ("connection_id", "=", conn.id)], limit=1
        )
        if session:
            # Already mirrored: re-read it so the transcript follows the mock as
            # it is now, rather than whatever it held before a mock restart.
            session.user_id = owner
            session = owner_envs[spec["owner"]]["turnstone.session"].browse(
                session.id
            )
            session.sync_from_server()
            action = "synced"
        else:
            # adopt() is a manager-only act for a workstream that is not a
            # descendant of your own session, so it runs as the admin and the
            # row is handed to its owner afterwards — which is what a scheduled
            # run started outside Odoo looks like. The row is adopted once, by
            # whichever owner's environment syncs it next.
            session = owner_envs["admin"]["turnstone.session"].adopt(
                conn.id, spec["ws_id"], name=None
            )
            action = "adopted"
        if session.user_id != owner:
            Session.browse(session.id).write({"user_id": owner.id})
            session.user_id = owner
        # Re-sync as the owner, in the owner's own (non-superuser) environment:
        # this is the line that proves an ordinary user can read back the mirror
        # its own session was given.
        owner_envs[spec["owner"]]["turnstone.session"].browse(session.id).sync_from_server()
        Session.browse(session.id).write(
            {"last_activity": activity.get(spec["ws_id"]) or fields.Datetime.now()}
        )
        session.invalidate_recordset()
        if spec.get("child"):
            continue
        print("seed: %-12s %-8s %-3s %-34r %d turn(s) state=%s"
              % (spec["ws_id"], action, spec["owner"], session.name,
                 len(session.message_ids), session.state))

    # -- a preference or two, so the rail is not empty of opinion ----------
    # A starred admin session, a pinned one in a folder, and a starred session
    # for the ordinary user: enough that the star, the pin and the folder are all
    # visible in the rail without anyone having to click first.
    def session_of(ws_id):
        return Session.search([("ws_id", "=", ws_id)], limit=1)

    admin_env = owner_envs["admin"]
    user_env = owner_envs["user"]
    Group = admin_env["turnstone.session.group"]
    ops = Group.search([("name", "=", "Ops")], limit=1) or Group.create(
        {"name": "Ops", "sequence": 10}
    )
    admin_env["turnstone.session.preference"].upsert_for(
        admin_env["turnstone.session"].browse(session_of("ws-dev-1").id),
        opened=False, favourite=True,
    )
    admin_env["turnstone.session.preference"].upsert_for(
        admin_env["turnstone.session"].browse(session_of("ws-dev-3").id),
        opened=False, pinned=True, group_id=ops.id,
    )
    user_env["turnstone.session.preference"].upsert_for(
        user_env["turnstone.session"].browse(session_of("ws-dev-2").id),
        opened=False, favourite=True,
    )

    env.cr.commit()

    # -- prove it, in the same terms the acceptance criteria use -----------
    admin_sessions = owner_envs["admin"]["turnstone.session"].search(
        [("ws_id", "like", SEED_PREFIX + "%")]
    )
    user_sessions = owner_envs["user"]["turnstone.session"].search(
        [("ws_id", "like", SEED_PREFIX + "%")]
    )
    approval = Session.search([("ws_id", "=", "ws-dev-3")])
    long_session = Session.search([("ws_id", "=", "ws-dev-4")])
    empty = Session.search([("ws_id", "=", "ws-dev-5")])
    untitled = Session.search([("ws_id", "=", "ws-dev-6")])
    tool_stub = long_session.message_ids.filtered(lambda m: m.role == "tool")[:1]
    print(
        "seed: OK — %r sees %d of %d seeded sessions; %r sees %d (record rules working)"
        % (admin.name, len(admin_sessions), len(specs), ordinary.name, len(user_sessions))
    )
    print("seed: approval  ws-dev-3 state=%s pending=%s"
          % (approval.state, bool(approval.has_pending_approval)))
    print("seed: long      ws-dev-4 %d turn(s), tool stub %d chars (from %d)"
          % (len(long_session.message_ids), len(tool_stub.body or ""), len(LONG_LOG)))
    print("seed: empty     ws-dev-5 %d turn(s)" % len(empty.message_ids))
    print("seed: untitled  ws-dev-6 name=%r (still the placeholder: %s)"
          % (untitled.name, untitled.name == "New session"))
    print("seed: linked    ws-dev-2 %d linked record(s) -> %s"
          % (len(Session.search([("ws_id", "=", "ws-dev-2")]).linked_record_ids),
             ", ".join(l.display_name_cache or "?" for l in
                       Session.search([("ws_id", "=", "ws-dev-2")]).linked_record_ids)))
    print("seed: subagent  ws-dev-3 %d child(ren)" % len(approval.subagent_ids))

    # Not decoration: each of these is one of the cases the stack exists for,
    # and a seed that silently stopped producing them would leave the owner
    # clicking a chat that proves nothing.
    if not approval.has_pending_approval:
        fail("ws-dev-3 did not come back with a pending approval")
    if len(empty.message_ids) != 0:
        fail("ws-dev-5 was expected to be empty and is not")
    if untitled.name != "New session":
        fail("ws-dev-6 was expected to stay untitled, but is named %r" % untitled.name)
    if not tool_stub or len(tool_stub.body or "") >= len(LONG_LOG):
        fail("ws-dev-4's long tool output was not stored as a truncated stub")
    if len(user_sessions) != sum(1 for s in specs if s["owner"] == "user" and not s.get("child")):
        fail("the ordinary user does not see exactly their own seeded sessions")


main()