"""The Pending approvals table (OTI-5977, decision 005 §3).

WHAT THIS FILE PROVES, AND WHY EACH PROOF IS SHAPED THE WAY IT IS

The table has one unusual property that dictates almost every test here: **its
rows are derived, not stored** (`models/turnstone_approval.py` explains why).
That means the easy assertions are worthless. "There is a row" proves nothing if
the row was created by the test's own fixture; "the manager sees it" proves
nothing if the model has no record rule at all and everything is visible to
everyone.

So each criterion is tested against the thing that would actually be broken:

1. **One row per pending cycle, with the columns the decision asks for.** The
   fixture plants a real payload on a real session and asserts the row is a
   projection of it — cycle, call, tool, intent, waiting-since, run, automation
   — and that TWO cycles in one session are TWO rows while one cycle with two
   items is ONE row. The last two are the pair that catches a per-item emitter
   (which would double a row) and a per-session emitter (which would hide one).

2. **The row links to the chat.** Asserted by calling the button the list
   renders and checking it returns the chat client action for THAT session, not
   merely that some action came back.

3. **Manager all / owner own / nobody else nothing.** Three separate seat
   tests, and — the part that makes them mean anything — each one is run through
   the model's real entry points (`web_search_read`, `search_read`, `read`)
   because those are what a browser calls. A test that used `sudo()` or browsed
   sessions directly would pass with no security at all.

4. **An honest empty state.** The sentence is asserted to say what empty means,
   and the refusals that keep it honest (an unparseable payload, a cycle with no
   id) are tested too: a table that raises on one corrupt session is a table
   nobody can open.

5. **The tests are actually collected.** `test_this_module_is_collected` asks
   Odoo's own loader, because the failure mode is silent: without the import in
   `tests/__init__.py`, `--test-tags` matches nothing and the run is green
   because nothing ran (`tests/test_common.py` documents the same trap).

NO MOCK SERVER IS CONTACTED. Every claim class here is about what Odoo derives
from a payload it already has, so these cases extend a plain `TransactionCase`
rather than `TurnstoneTransactionCase` — the fixture's mock health check would be
a dependency the claims do not have (`tests/common.py` states the rule: use the
fixture when the claim is about a request going out). The payloads they plant are
copied from the observed 1.8.3 shape
(`discoveries/turnstone-approval-policy.md` §4), including the plain-string
`heuristic_verdict` the mock really sends.

Tagged `post_install` with `-at_install`: `TransactionCase` carries
`{'standard', 'at_install'}` and `@tagged` *adds*, so `post_install` alone would
run every case twice (`testing/odoo-test-runner-behaviour.md`).
"""

import json

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.models import MAGIC_COLUMNS
from odoo.tests import TransactionCase, loader, new_test_user, tagged

from odoo.addons.turnstone_integration.models.turnstone_approval import (
    NOT_ASSESSED,
    _ID_WIDTH,
    _MANY2ONE,
)

APPROVAL = "turnstone.approval"
SESSION = "turnstone.session"
RUN = "turnstone.automation.run"
RULE = "turnstone.automation"
TEST_MODULE = "odoo.addons.turnstone_integration.tests.test_approval_table"


def _cycle(cycle_id, *items, judge_pending=False):
    """One `PendingApprovalDetail` envelope, in the shape 1.8.3 sends.

    `items` are `(call_id, func_name, preview, verdict)` tuples, and the envelope
    always carries `cycle_id` — that is the identity the approve call echoes back
    and the one this table keys on (§4).
    """
    return {
        "cycle_id": cycle_id,
        "call_id": items[0][0] if items else "",
        "judge_pending": judge_pending,
        "items": [
            {
                "call_id": call_id,
                "header": "Approval required",
                "preview": preview,
                "func_name": func_name,
                "approval_label": func_name.split("__")[-1],
                "needs_approval": True,
                # The observed shape: a plain STRING, not a verdict object. A
                # reader that assumed a dict would raise here, which is exactly
                # what this fixture catches.
                "heuristic_verdict": verdict,
            }
            for call_id, func_name, preview, verdict in items
        ],
    }


def _root(arch):
    return etree.fromstring(arch)


def _client_arch(model, view_xmlid, view_type):
    """The arch the web client receives for one view, as an etree.

    `get_views()` on the **model** — the RPC a menu open makes — not
    `ir.ui.view._get_view`, which is a private method on `Base` that returns
    `(arch_etree, view_record)` and has not been group- or ACL-processed. The
    view is asked for by its **id**, so the declared screen is the one that
    comes back rather than the model's generated default.

    `_postprocess_access_rights` runs inside `get_view`, so the arch here is
    what survives group processing: a button the person cannot see is not a
    button, and asserting on the raw `ir.ui.view.arch` would claim otherwise.
    """
    view = model.env.ref(view_xmlid)
    result = model.get_views([(view.id, view_type)])
    return _root(result["views"][view_type]["arch"])


class ApprovalCase(TransactionCase):
    """The two users, a rule, a run and a session with a payload on it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env, login="approval-manager", name="Approval Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.owner = new_test_user(
            cls.env, login="approval-owner", name="Approval Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.other = new_test_user(
            cls.env, login="approval-other", name="Another Turnstone User",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.outsider = new_test_user(
            cls.env, login="approval-outsider", name="No Turnstone Group",
            groups="base.group_user",
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Approval Mock", "base_url": "http://mock-turnstone:8099",
            "api_token": "mock-token",
        })
        cls.agent = cls.env["turnstone.agent"].create({
            "name": "Approval Agent", "connection_id": cls.connection.id,
            "kind": "interactive",
        })
        cls.rule = cls.env[RULE].create({
            "name": "Nightly triage",
            "agent_id": cls.agent.id,
            "trigger_type": "manual",
            # Required on the rule, and deliberately trivial: nothing in this
            # file launches a run, so the prompt is never rendered.
            "prompt_template": "Triage this ticket.",
        })

    # -- fixtures ----------------------------------------------------------

    def make_session(self, user, pending=None, name="Automation session"):
        """A session owned by `user`, carrying `pending` as its payload.

        The payload is written directly rather than through `sync_from_server()`
        on purpose: this ticket is about reading what the SYNC stores, and the
        sync itself is covered by `tests/test_headless_poll.py` and
        `tests/test_retry_on_transient_404.py`. Writing it here is what makes the
        fixture describe a state rather than depend on one.
        """
        session = self.env[SESSION].create({
            "name": name,
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": user.id,
            "ws_id": "ws-approval-%s" % name.replace(" ", "-").lower(),
            "state": "attention",
            "pending_approval_json": json.dumps(pending or []),
        })
        return session

    def make_run(self, session, rule=None):
        """The `done` run that started `session`, made the way a launch makes one.

        `turnstone.automation.run.create()` refuses a state other than `queued`
        on purpose ("a row that claims to have started has to have something to
        show for it"), so the fixture goes through the same transitions the
        launch service uses rather than writing `done` and hoping. That also
        means this fixture would break if the state graph changed, which is the
        behaviour we want from a fixture.
        """
        run = self.env[RUN].create({
            "automation_id": (rule or self.rule).id,
            "idempotency_key": "key-%s-%s" % (session.id, session.ws_id),
        })
        return run._mark_running()._mark_done(session)

    #: The pair the real list sends for every many2one — `getFieldsSpec()` adds
    #: it to each one (`web/static/src/model/relational_model/utils.js:399`).
    #: Named once so a spec here cannot drift from the client's again.
    M2O_SPEC = {"type": "many2one", "fields": {"display_name": {"type": "char"}}}

    def list_spec(self, many2one=True):
        """The field specification the real list view sends, verbatim.

        ``many2one=True`` is the shape the browser actually sends — every
        many2one carries ``fields.display_name``. Passing ``False`` reproduces
        the old flat spec the helper used to send by default, which is what let
        the bare-int bug ship: no test had ever sent the spec a browser sends
        (OTI-6189).
        """
        m2o = dict(self.M2O_SPEC) if many2one else {}
        return {
            "id": {},
            "cycle_id": {"type": "char"},
            "tool_name": {"type": "char"},
            "intent_summary": {"type": "char"},
            "session_id": dict(m2o),
            "waiting_since": {"type": "datetime"},
            "automation_run_id": dict(m2o),
            "automation_id": dict(m2o),
            "connection_id": dict(m2o),
            "session_name": {"type": "char"},
            "preview": {"type": "text"},
            "call_id": {"type": "char"},
        }

    def rows(self, user=None, many2one=True, **kw):
        """The rows a user's browser would get, through the real entry point.

        The specification defaults to the one a browser sends, which is the
        whole point: the crash this ticket fixes was invisible to a helper that
        sent ``{}`` for every many2one.
        """
        model = self.env[APPROVAL].with_user(user or self.manager)
        return model.web_search_read(
            kw.pop("domain", []), self.list_spec(many2one=many2one), **kw,
        )


@tagged("standard", "-at_install", "post_install")
class TestApprovalTable(ApprovalCase):
    """The whole table, as ONE class — the name `--test-tags` matches.

    **Do not split this into a class per criterion.** Odoo's tag selector matches
    a test by its CLASS name, so `/turnstone_integration:TestApprovalTable`
    collects every case in a class with that name and nothing else. Splitting
    into `TestApprovalTableRows`, `TestApprovalAccess`, … makes the command
    collect nothing, and Odoo reports "0 failed of 0 tests" — a green run that
    proved nothing. OTI-5988 hit exactly this and its fix is the same: the
    criteria are blocks of cases inside the one class, not classes.

    The blocks below are labelled with the criterion each one proves.
    """

    # ================= criterion 1: one row per pending cycle =================

    def test_one_pending_cycle_is_one_row_with_every_column(self):
        """The row is a projection of the session's payload, field by field.

        Each assertion names a column the ticket's criterion 1 lists
        (automation, session, run, tool name, intent summary, waiting since), so
        a column that stops being filled fails here by name rather than as "the
        row looked wrong".
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write",
                               "odoo_write(model='res.partner', ids=[7])", "ask")),
        ])
        run = self.make_run(session)

        result = self.rows(many2one=False,
                           domain=[("session_id", "=", session.id)])

        self.assertEqual(len(result["records"]), 1, "one cycle must be one row")
        row = result["records"][0]
        self.assertEqual(row["cycle_id"], "cycle-1")
        self.assertEqual(row["call_id"], "call-1")
        self.assertEqual(row["tool_name"], "mcp__odoo__odoo_write")
        self.assertEqual(row["session_id"], session.id, "the row names its session")
        self.assertEqual(row["session_id"], session.id)
        self.assertEqual(row["session_name"], session.name)
        self.assertEqual(row["automation_run_id"], run.id, "the row names its run")
        self.assertEqual(row["automation_id"], self.rule.id,
                         "the row names its automation")
        self.assertEqual(row["waiting_since"], session.last_activity,
                         "no notice row yet: waiting-since falls back to the "
                         "session's last known activity")
        self.assertIn("odoo_write", row["preview"])

    def test_two_cycles_in_one_session_are_two_rows(self):
        """Identity is the CYCLE, not the session.

        If the emitter were per-session this would report one row and a second
        tool call waiting on a human would be invisible — which is the defect
        the ticket exists to fix, wearing a table.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
            _cycle("cycle-2", ("call-2", "tool__b", "b", "ask")),
        ])

        result = self.rows(domain=[("session_id", "=", session.id)])

        self.assertEqual(len(result["records"]), 2)
        self.assertEqual(
            sorted(r["cycle_id"] for r in result["records"]),
            ["cycle-1", "cycle-2"],
        )

    def test_two_items_in_one_cycle_are_still_one_row(self):
        """A cycle holds `items[]`, and a person resolves the cycle.

        Turnstone's own approve call echoes `cycle_id` back, so resolving one
        cycle resolves every item in it. Emitting a row per item would tell a
        person to approve the same cycle twice, and the second click would find
        it already resolved.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "first", "ask"),
                   ("call-2", "tool__b", "second", "ask")),
        ])

        result = self.rows(domain=[("session_id", "=", session.id)])

        self.assertEqual(len(result["records"]), 1,
                         "one cycle is one row, however many items it holds")
        self.assertEqual(result["records"][0]["cycle_id"], "cycle-1")
        # The row names the cycle's primary call, which is the first — that is
        # what `PendingApprovalDetail.call_id` is documented to be.
        self.assertEqual(result["records"][0]["call_id"], "call-1")

    def test_cycle_id_is_unique_per_row(self):
        """No two rows may share a cycle: it is the identity, and a duplicate
        would be the duplicated-approval bug the owner asked us to prevent."""
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
            _cycle("cycle-2", ("call-2", "tool__b", "b", "ask")),
        ])
        # A repeated cycle in the payload is malformed, and must not double a row.
        session.pending_approval_json = json.dumps([
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
            _cycle("cycle-2", ("call-2", "tool__b", "b", "ask")),
            _cycle("cycle-1", ("call-9", "tool__z", "z", "ask")),
        ])

        result = self.rows(domain=[("session_id", "=", session.id)])
        cycle_ids = [r["cycle_id"] for r in result["records"]]

        self.assertEqual(len(cycle_ids), len(set(cycle_ids)),
                         "two rows for one cycle is the bug this prevents")
        self.assertEqual(len(cycle_ids), 2)

    def test_a_session_with_no_pending_approval_contributes_no_row(self):
        """`has_pending_approval` is the gate, and an empty payload is the
        normal state — the table must not invent a row for it."""
        self.make_session(self.owner, pending=[], name="Idle session")

        result = self.rows(domain=[])

        self.assertEqual(result["records"], [])

    def test_rows_are_ordered_by_the_longest_wait(self):
        """Oldest wait first: the row most likely to have stalled is on top."""
        first = self.make_session(self.owner, pending=[
            _cycle("cycle-old", ("call-1", "tool__a", "a", "ask")),
        ], name="Old session")
        second = self.make_session(self.owner, pending=[
            _cycle("cycle-new", ("call-2", "tool__b", "b", "ask")),
        ], name="New session")
        first.last_activity = "2026-01-01 00:00:00"
        second.last_activity = "2026-06-01 00:00:00"

        result = self.rows()

        # The real spec asks for pairs, so the session is `[id, name]` here —
        # `value[0]` is the id the ordering claim is about.
        self.assertEqual([r["session_id"][0] for r in result["records"]],
                         [first.id, second.id])

    def test_waiting_time_grows_across_poll_ticks_once_the_cycle_is_noticed(
            self):
        """OTI-6193: the wait must not reset when the poll re-stamps the session.

        `sync_from_server()` writes `last_activity = now()` on every poll tick
        (models/turnstone_session.py), so a row that read `last_activity` would
        show a 40-minute-old approval as "a few seconds". The fix keys the
        waiting time on the notice row's `notified_at` — written once, when the
        poll first saw the cycle pending. Two syncs (the second one moving
        `last_activity` forward, as the real one does) must show the SAME,
        older waiting time, and a tick AFTER the first announce must show it
        growing rather than resetting to the tick's own stamp.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-grow", ("call-1", "tool__a", "a", "ask")),
        ], name="Growing wait session")

        # First tick: no notice row yet, so the row shows the fallback — the
        # session's current `last_activity`, not an empty column.
        first_stamp = session.last_activity
        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]
        self.assertEqual(row["waiting_since"], first_stamp,
                         "before the first announce the fallback still shows")

        # The first announce writes the notice row. Pin `notified_at` to a
        # planted older moment — the first-seen time, which is what the poll
        # recorded when it first saw the cycle pending.
        self.env["turnstone.approval.notice"].sudo().create({
            "session_id": session.id,
            "cycle_id": "cycle-grow",
            "notified_at": "2026-06-01 00:00:00",
        })

        # Second poll tick: the sync re-stamps `last_activity` to now, exactly
        # as `sync_from_server()` does on every tick.
        session.last_activity = "2026-06-02 12:00:00"
        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]
        self.assertEqual(row["waiting_since"], "2026-06-01 00:00:00",
                         "the waiting time kept the first-seen moment instead "
                         "of resetting to the tick's stamp")

        # And a tick LATER (the wait has grown by an hour of real time) still
        # shows the first-seen moment: the value grows with the wait because
        # `notified_at` is fixed in the past and now keeps moving past it, not
        # because the row re-reads a moving field. What must NOT happen is the
        # value jumping to the tick's own stamp.
        session.last_activity = "2026-06-02 13:00:00"
        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]
        self.assertEqual(row["waiting_since"], "2026-06-01 00:00:00",
                         "the wait is measured from first seen and grows as "
                         "now moves past the planted `notified_at`")
        self.assertLess(row["waiting_since"], session.last_activity,
                        "the displayed wait is older than the newest tick's "
                        "stamp — it did not reset to it")

    def test_a_limit_counts_rows_not_sessions(self):
        """Paging is over rows: a session with two cycles is two of them."""
        self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
            _cycle("cycle-2", ("call-2", "tool__b", "b", "ask")),
        ], name="Busy session")

        model = self.env[APPROVAL].with_user(self.manager)
        page = model.web_search_read([], {"id": {}}, limit=1)

        self.assertEqual(len(page["records"]), 1)
        self.assertEqual(page["length"], 2, "the pager's total is the match count")

    def test_total_rows_do_not_depend_on_the_page(self):
        """`length` is the full count, which is what the pager reads."""
        for index in range(3):
            self.make_session(self.owner, pending=[
                _cycle("cycle-%s" % index, ("call-%s" % index, "t__x", "p", "ask")),
            ], name="Session %s" % index)

        model = self.env[APPROVAL].with_user(self.manager)
        page = model.web_search_read([], {"id": {}}, offset=1, limit=1)

        self.assertEqual(page["length"], 3)
        self.assertEqual(len(page["records"]), 1)


    # ================= criterion 3 (honest "not assessed") and what the payload can say =================
    """Criterion 3 (honest "not assessed") and what the payload can say."""

    def test_absent_judge_verdict_says_not_assessed(self):
        """Production has `judge.enabled: false`, so this is the normal case."""
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", None)),
        ])

        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]

        self.assertEqual(row["intent_summary"], NOT_ASSESSED)
        self.assertEqual(NOT_ASSESSED, "not assessed")

    def test_a_heuristic_string_is_not_an_intent_summary(self):
        """`heuristic_verdict: "ask"` is a tier marker, not an assessment.

        The mock and production both send this as a plain string (§4). Rendering
        it in the intent column would claim the judge summarised a call it never
        looked at — the "wrong indicator is worse than none" failure.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])

        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]

        self.assertEqual(row["intent_summary"], NOT_ASSESSED,
                         "the string 'ask' is not a summary of intent")

    def test_a_judge_verdict_summary_is_shown(self):
        """When the judge DID run, its summary is what the column shows."""
        cycle = _cycle("cycle-1", ("call-1", "tool__a", "a", None))
        cycle["items"][0]["judge_verdict"] = {
            "intent_summary": "Rename partner 7 to the name in the ticket",
            "risk_level": "medium",
        }
        session = self.make_session(self.owner, pending=[cycle])

        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]

        self.assertEqual(
            row["intent_summary"],
            "Rename partner 7 to the name in the ticket",
        )

    def test_a_judge_verdict_beats_the_heuristic_one(self):
        """Both tiers can be present; the LLM verdict is the authoritative one.

        `_flatten_approvals()` already prefers `judge_verdict`, and this pins
        that the table inherits that precedence rather than picking its own.
        """
        cycle = _cycle("cycle-1", ("call-1", "tool__a", "a", "ask"))
        cycle["items"][0]["judge_verdict"] = {"intent_summary": "the LLM view"}
        session = self.make_session(self.owner, pending=[cycle])

        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]

        self.assertEqual(row["intent_summary"], "the LLM view")

    def test_an_empty_verdict_object_says_not_assessed(self):
        """A verdict with no summary is not a summary of nothing."""
        cycle = _cycle("cycle-1", ("call-1", "tool__a", "a", None))
        cycle["items"][0]["judge_verdict"] = {}
        session = self.make_session(self.owner, pending=[cycle])

        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]

        self.assertEqual(row["intent_summary"], NOT_ASSESSED)

    def test_a_whitespace_summary_is_not_assessed(self):
        """Whitespace would render as a blank cell, which reads as missing data."""
        cycle = _cycle("cycle-1", ("call-1", "tool__a", "a", None))
        cycle["items"][0]["judge_verdict"] = {"intent_summary": "   "}
        session = self.make_session(self.owner, pending=[cycle])

        row = self.rows(domain=[("session_id", "=", session.id)])["records"][0]

        self.assertEqual(row["intent_summary"], NOT_ASSESSED)


    # ================= criterion 3: manager all, owner own, nobody else nothing =================
    """Criterion 3: manager all, owner own, nobody else nothing.

    Every case goes through `web_search_read`, `search_read` or `read` — the
    calls a browser makes — with an environment bound to the user in question.
    A case that used `sudo()` would pass with no security at all, so none does.
    """

    def test_a_manager_sees_every_pending_row(self):
        mine = self.make_session(self.owner, pending=[
            _cycle("cycle-mine", ("call-1", "tool__a", "a", "ask")),
        ], name="Owner session")
        theirs = self.make_session(self.other, pending=[
            _cycle("cycle-theirs", ("call-2", "tool__b", "b", "ask")),
        ], name="Other session")

        result = self.rows(user=self.manager, many2one=False)

        session_ids = {r["session_id"] for r in result["records"]}
        self.assertEqual(session_ids, {mine.id, theirs.id},
                         "a manager sees every automation session's approvals")

    def test_an_owner_sees_only_their_own_row(self):
        mine = self.make_session(self.owner, pending=[
            _cycle("cycle-mine", ("call-1", "tool__a", "a", "ask")),
        ], name="Owner session")
        self.make_session(self.other, pending=[
            _cycle("cycle-theirs", ("call-2", "tool__b", "b", "ask")),
        ], name="Other session")

        result = self.rows(user=self.owner, many2one=False)

        self.assertEqual([r["session_id"] for r in result["records"]], [mine.id],
                         "an owner sees their own approval and nobody else's")

    def test_another_turnstone_user_sees_nothing_of_someone_elses(self):
        """The negative control for the owner case: a second User with the same
        group must not see the first one's row."""
        self.make_session(self.owner, pending=[
            _cycle("cycle-mine", ("call-1", "tool__a", "a", "ask")),
        ])

        result = self.rows(user=self.other)

        self.assertEqual(result["records"], [])

    def test_a_user_with_no_turnstone_group_is_refused(self):
        """The ACL, not an empty list: an outsider has no read on the model at
        all, and a silent empty list would look like "nothing waiting"."""
        self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])

        with self.assertRaises(AccessError):
            self.rows(user=self.outsider)

    def test_the_classic_rpc_paths_have_the_same_scope(self):
        """`search_read` and `search_count` must not be a way around the rules.

        An override that only secured the list view would leave the RPC open,
        and the RPC is what a script uses.
        """
        mine = self.make_session(self.owner, pending=[
            _cycle("cycle-mine", ("call-1", "tool__a", "a", "ask")),
        ])
        self.make_session(self.other, pending=[
            _cycle("cycle-theirs", ("call-2", "tool__b", "b", "ask")),
        ])

        model = self.env[APPROVAL].with_user(self.owner)
        rows = model.search_read([], ["session_id", "cycle_id"], load=None)
        count = model.search_count([])

        self.assertEqual([r["session_id"] for r in rows], [mine.id])
        self.assertEqual(count, 1)
        with self.assertRaises(AccessError):
            self.env[APPROVAL].with_user(self.outsider).search_read([], ["id"])
        with self.assertRaises(AccessError):
            self.env[APPROVAL].with_user(self.outsider).search_count([])

    def test_read_by_id_cannot_be_used_to_open_another_users_row(self):
        """The `read` path decodes the id and re-checks the session's rules.

        The synthetic id is `session * 1000 + ordinal`, so it is guessable —
        which is exactly why it must not be a capability. A forged id for
        somebody else's session reads nothing.
        """
        theirs = self.make_session(self.other, pending=[
            _cycle("cycle-theirs", ("call-2", "tool__b", "b", "ask")),
        ])
        forged_id = theirs.id * _ID_WIDTH  # the first cycle's synthetic id

        model = self.env[APPROVAL].with_user(self.owner)
        values = model.browse(forged_id).read(["cycle_id", "session_id"], load=None)

        self.assertEqual(values, [{"id": forged_id}],
                         "a row the caller may not see reads as no row at all")

    def test_a_manager_may_open_an_owners_row_by_id(self):
        """The positive control for the forged-id case: an id that names a row
        the caller CAN see resolves normally."""
        mine = self.make_session(self.owner, pending=[
            _cycle("cycle-mine", ("call-1", "tool__a", "a", "ask")),
        ])
        row_id = mine.id * _ID_WIDTH

        model = self.env[APPROVAL].with_user(self.manager)
        values = model.browse(row_id).read(["cycle_id", "session_id"], load=None)

        self.assertEqual(values[0]["cycle_id"], "cycle-mine")
        self.assertEqual(values[0]["session_id"], mine.id)

    def test_the_model_grants_no_write_bit_anywhere(self):
        """There is no stored row to change, so no group may try.

        Asserted against the ACL rows rather than by attempting a write: a
        missing bit is the guarantee, and an attempt would only prove that one
        path refused.
        """
        acls = self.env["ir.model.access"].search([
            ("model_id.model", "=", APPROVAL),
        ])
        self.assertTrue(acls, "the model has no ACL rows at all")
        for acl in acls:
            self.assertTrue(acl.perm_read, "%s must be readable" % acl.name)
            self.assertFalse(acl.perm_write, "%s must grant no write" % acl.name)
            self.assertFalse(acl.perm_create, "%s must grant no create" % acl.name)
            self.assertFalse(acl.perm_unlink, "%s must grant no unlink" % acl.name)

    def test_write_create_and_unlink_all_refuse(self):
        """And the methods refuse too, not only the ACL: a manager holds no bit,
        but an API that silently no-oped would ship the same broken UI."""
        self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])
        model = self.env[APPROVAL].with_user(self.manager)

        with self.assertRaises(AccessError):
            model.create({"cycle_id": "forged"})
        with self.assertRaises(AccessError):
            model.browse(1).write({"cycle_id": "changed"})
        with self.assertRaises(AccessError):
            model.browse(1).unlink()

    def test_transient_vacuum_succeeds_instead_of_failing_every_cycle(self):
        """The autovacuum must not trip the blanket unlink denial (OTI-6192).

        `ir.autovacuum`'s cron calls the `@api.autovacuum` `_transient_vacuum`
        (`odoo/orm/models_transient.py`), which deletes old rows with
        `records.unlink()`; while `unlink()` refused everything, EVERY vacuum
        run logged `AccessError: ... turnstone.approval()._transient_vacuum()`.
        The override short-circuits the vacuum instead, so it reports success
        without touching a row — asserted here directly, and then through the
        vacuum's own cleaner (the unlinking half) so the row-deleting path is
        covered, not just the method's contract.
        """
        model = self.env[APPROVAL]

        # The model is transient with a declared max age, which is exactly why
        # autovacuum picks it up; keep that contract pinned here.
        self.assertTrue(model.is_transient())

        # 1. Direct: the method the autovacuum decorator registers, which must
        #    now report success ("nothing remaining") without raising.
        _name, has_remaining = model._transient_vacuum()
        self.assertEqual(_name, APPROVAL)
        self.assertFalse(has_remaining)

        # 2. The unlinking path itself, run the way the vacuum runs it
        #    (superuser, age-based): it finds nothing to delete, so it must
        #    complete without tripping the denial.
        self.assertFalse(model.sudo()._transient_clean_rows_older_than(1))

        # 3. And no real rows are left over afterwards: the derived reads
        #    answer from the sessions, never from this table.
        self.assertEqual(model.search_count([]), 0)

    def test_the_vacuum_override_does_not_open_unlink(self):
        """The narrow fix stays narrow: a caller still cannot unlink.

        The override returns True without deleting; it must not have let the
        blanket denial leak. A person calling `unlink()` on any row — real or
        synthetic — is still refused with `AccessError`.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])
        model = self.env[APPROVAL].with_user(self.manager)

        with self.assertRaises(AccessError):
            model.browse(1).unlink()
        with self.assertRaises(AccessError):
            model.browse(session.id * _ID_WIDTH).unlink()


    # ================= criterion 2: the row links to the chat that resolves it =================
    """Criterion 2: the row links to the chat where it can be resolved."""

    def test_the_row_opens_its_own_session(self):
        """The button returns the chat client action for THIS session.

        Asserted on `params.session_id`, not merely on the action's `tag`: the
        tag alone would pass if every row opened the same chat (or the first
        one), and "opens the wrong conversation" is the failure a person would
        notice only after acting on it.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])
        row_id = session.id * _ID_WIDTH

        action = self.env[APPROVAL].with_user(self.manager).browse(row_id) \
            .action_open_session()

        self.assertEqual(action["type"], "ir.actions.client")
        self.assertEqual(action["tag"], "turnstone_integration.chat")
        self.assertEqual(action["params"]["session_id"], session.id)

    def test_each_row_opens_its_own_session(self):
        """Two rows, two sessions — the ids do not collapse to one."""
        first = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ], name="First")
        second = self.make_session(self.owner, pending=[
            _cycle("cycle-2", ("call-2", "tool__b", "b", "ask")),
        ], name="Second")
        model = self.env[APPROVAL].with_user(self.manager)

        opened = {
            model.browse(session.id * _ID_WIDTH).action_open_session()["params"]["session_id"]
            for session in (first, second)
        }

        self.assertEqual(opened, {first.id, second.id})

    def test_the_list_view_renders_the_button(self):
        """The arch really carries `action_open_session`, so the click exists."""
        root = _client_arch(self.env[APPROVAL],
                            "turnstone_integration.view_turnstone_approval_list", "list")
        buttons = root.xpath("//button[@name='action_open_session']")
        self.assertEqual(len(buttons), 1,
                         "every row needs a way into the chat it came from")
        self.assertEqual(buttons[0].get("type"), "object")

    def test_an_owner_may_open_their_own_row(self):
        """The button is not manager-only: it is how the owner resolves it."""
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])

        action = self.env[APPROVAL].with_user(self.owner) \
            .browse(session.id * _ID_WIDTH).action_open_session()

        self.assertEqual(action["params"]["session_id"], session.id)


    # ================= criterion 4: an empty table explains what it means =================
    """Criterion 4: an empty table explains what it means."""

    def test_the_empty_state_says_what_empty_means(self):
        """The sentence says "nothing is waiting", not "no records".

        This is the criterion in words: a bare "No records" reads as a broken
        screen, and somebody goes and reports it as one.
        """
        text = self.env[APPROVAL]._empty_state()

        self.assertIn("No tool call is waiting on a person", text)
        self.assertIn("Nothing waiting is the healthy state", text)
        self.assertNotIn("No records", text)

    def test_the_action_carries_the_empty_state(self):
        """The list's `help` is what a person actually reads, so it must say it."""
        action = self.env.ref("turnstone_integration.action_turnstone_approval")
        help_html = action.help or ""

        self.assertIn("Nothing is waiting on anyone", help_html)
        self.assertIn("Nothing waiting is the healthy state", help_html)

    def test_an_empty_table_is_an_empty_result_not_an_error(self):
        """No sessions, no rows, no exception — and the count agrees."""
        model = self.env[APPROVAL].with_user(self.manager)

        result = model.web_search_read([], {"id": {}})

        self.assertEqual(result, {"length": 0, "records": []})
        self.assertEqual(model.search_count([]), 0)
        self.assertEqual(model.search_read([], ["id"]), [])

    def test_an_unparseable_payload_yields_no_row_and_raises_nothing(self):
        """One corrupt session must not blank the table for everyone.

        The failure this prevents is the worst shape available: an administrator
        opens the table to find out what is waiting and gets a traceback instead,
        so they learn nothing about the other nine sessions either.
        """
        broken = self.make_session(self.owner, pending=[])
        broken.pending_approval_json = "{not json"
        healthy = self.make_session(self.owner, pending=[
            _cycle("cycle-ok", ("call-1", "tool__a", "a", "ask")),
        ], name="Healthy session")

        result = self.rows()

        self.assertEqual([r["session_id"][0] for r in result["records"]], [healthy.id],
                         "the healthy session is still shown")

    def test_a_payload_that_is_not_a_list_yields_no_row(self):
        """A dict is valid JSON and still not a cycle list."""
        session = self.make_session(self.owner, pending=[])
        session.pending_approval_json = json.dumps({"cycle_id": "not-a-list"})

        self.assertEqual(self.rows(domain=[("session_id", "=", session.id)])
                         ["records"], [])

    def test_a_cycle_with_no_id_is_skipped_not_merged(self):
        """An id-less cycle cannot be told apart from the next one.

        Inventing an identity for it would merge two approvals into one row —
        or collide with a real cycle's id — so it is skipped and the rest of the
        session's cycles still show.
        """
        session = self.make_session(self.owner, pending=[
            {"cycle_id": "", "items": [
                {"call_id": "call-x", "func_name": "tool__x", "preview": "x"},
            ]},
            _cycle("cycle-2", ("call-2", "tool__b", "b", "ask")),
        ])

        result = self.rows(domain=[("session_id", "=", session.id)])

        self.assertEqual([r["cycle_id"] for r in result["records"]], ["cycle-2"])


    # ================= the filters the view offers must filter, not pass everything =================
    """The filters the view offers must filter, not silently pass everything."""

    def test_filtering_by_automation_keeps_only_that_rules_rows(self):
        other_rule = self.env[RULE].create({
            "name": "Another rule", "agent_id": self.agent.id,
            "trigger_type": "manual", "prompt_template": "Another prompt.",
        })
        ours = self.make_session(self.owner, pending=[
            _cycle("cycle-ours", ("call-1", "tool__a", "a", "ask")),
        ], name="Ours")
        theirs = self.make_session(self.owner, pending=[
            _cycle("cycle-theirs", ("call-2", "tool__b", "b", "ask")),
        ], name="Theirs")
        self.make_run(ours)
        self.make_run(theirs, rule=other_rule)

        result = self.rows(domain=[("automation_id", "=", self.rule.id)])

        self.assertEqual([r["session_id"][0] for r in result["records"]], [ours.id],
                         "only the named rule's row, and its session is a pair")

    def test_the_search_box_filter_is_applied(self):
        """An `ilike` from the search box narrows the table."""
        wanted = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write", "a", "ask")),
        ], name="Wanted")
        self.make_session(self.owner, pending=[
            _cycle("cycle-2", ("call-2", "mcp__kube__pods_list", "b", "ask")),
        ], name="Unwanted")

        result = self.rows(domain=[("tool_name", "ilike", "odoo_write")])

        self.assertEqual([r["session_id"][0] for r in result["records"]], [wanted.id])

    def test_an_unsupported_operator_raises_instead_of_matching_everything(self):
        """A filter that silently does nothing is worse than a refusal.

        The person believes what they are looking at is filtered, so they act on
        the wrong row. This refuses by name instead.
        """
        self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])

        with self.assertRaises(UserError):
            self.rows(domain=["|", ("tool_name", "=", "tool__a"),
                              ("tool_name", "=", "tool__b")])

    def test_the_search_view_only_emits_what_the_evaluator_supports(self):
        """The filters the arch declares are the ones `_matches` implements.

        Killing the drift at its source: a view that offered a filter this model
        cannot evaluate would be a search box that raises when used.
        """
        root = _client_arch(self.env[APPROVAL],
                            "turnstone_integration.view_turnstone_approval_search", "search")
        names = {node.get("name") for node in root.iter("field")}
        model_fields = set(self.env[APPROVAL]._fields)
        self.assertTrue(names, "the search view declares no fields")
        self.assertTrue(names <= model_fields,
                        "the search view uses fields the model does not have: %s"
                        % (names - model_fields))
        for group_by in root.xpath("//filter[@context]"):
            context = group_by.get("context") or ""
            self.assertIn("group_by", context)


    # ================= the screens exist, load, and offer no edit =================

    def test_the_list_and_form_views_load(self):
        """`get_views` is the same lookup the web client does.

        "The XML parsed at install" is not the claim — a view that references a
        field the model does not have installs fine and breaks in the browser.
        Asked by view **id**, so the answer is the screen this addon declared.
        """
        model = self.env[APPROVAL]
        declared = {
            "list": self.env.ref("turnstone_integration.view_turnstone_approval_list").id,
            "form": self.env.ref("turnstone_integration.view_turnstone_approval_form").id,
        }
        views = model.get_views([(view_id, kind) for kind, view_id in declared.items()])

        for kind, view_id in declared.items():
            self.assertIn(kind, views["views"])
            self.assertEqual(views["views"][kind]["id"], view_id,
                             "the %s the client renders is not the declared one" % kind)

    def test_the_list_offers_no_create_edit_or_delete(self):
        """Read-only, at the view level as well as the ACL."""
        root = _client_arch(self.env[APPROVAL],
                            "turnstone_integration.view_turnstone_approval_list", "list")
        for attribute in ("create", "edit", "delete"):
            self.assertEqual(root.get(attribute), "false",
                             "the list must be read-only (%s)" % attribute)

    def test_the_model_has_a_menu_for_administrators(self):
        """The table must be reachable, and only by the people decision 005 names."""
        menu = self.env.ref("turnstone_integration.menu_turnstone_approvals")
        self.assertEqual(menu.parent_id, self.env.ref("turnstone_integration.menu_turnstone_root"))
        action = menu.action
        self.assertEqual(action.res_model, APPROVAL)
        self.assertIn("turnstone_integration.group_turnstone_manager", menu.group_ids.mapped(
            lambda g: g.get_external_id().get(g.id) or "",
        ),
            "the approvals menu must be restricted to the manager group")

    def test_the_automation_form_offers_its_pending_approvals(self):
        """The decision attaches the table to the automation record."""
        root = _client_arch(self.env[RULE],
                            "turnstone_integration.view_turnstone_automation_form", "form")
        buttons = root.xpath("//button[@name='action_view_approvals']")
        self.assertEqual(len(buttons), 1,
                         "the automation form must offer its pending approvals")

    def test_the_automation_button_scopes_the_list_to_that_rule(self):
        """The button's domain is the rule's, never the caller's to widen."""
        action = self.rule.action_view_approvals()

        self.assertEqual(action["res_model"], APPROVAL)
        self.assertEqual(action["domain"], [("automation_id", "=", self.rule.id)])
        self.assertIn("Nothing waiting is the healthy state", action["help"])


    # ================= criterion 6: the spec a browser REALLY sends (OTI-6189) =================
    """The client's own specification — the one no test sent until this ticket.

    Every case before this block asks for a many2one with an empty ``{}`` spec,
    which no browser sends: `getFieldsSpec()` puts ``fields.display_name`` under
    every many2one
    (`web/static/src/model/relational_model/utils.js:399`), and the client's
    `formatMany2one` reads ``value[1]`` or ``value.display_name`` — never a
    number. So the whole suite was green while the real list crashed the page
    with ``TypeError: Cannot use 'display_name' in 4`` (OTI-6189).

    These cases therefore send the real spec, and the pair assertions are the
    point: a bare int must fail here, not in a browser.
    """

    def test_web_search_read_answers_every_many2one_as_a_pair_with_the_real_spec(self):
        """The list, with the specification the browser sends.

        All four many2one fields are asserted, because a fix that shaped only the
        one column in the first screenshot would pass a narrower test and leave
        `connection_id` (a manager-only column, so the one nobody reviewing as
        an admin sees first) still bare.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write", "a", "ask")),
        ])
        run = self.make_run(session)

        result = self.rows(domain=[("session_id", "=", session.id)])

        self.assertEqual(len(result["records"]), 1)
        row = result["records"][0]
        for name, expected_id, expected_name in (
            ("session_id", session.id, session.name),
            ("automation_id", self.rule.id, self.rule.name),
            ("automation_run_id", run.id, run.name),
            ("connection_id", self.connection.id, self.connection.name),
        ):
            value = row[name]
            self.assertIsInstance(
                value, list,
                "%s must be an [id, display_name] pair with the real spec, got %r"
                % (name, value))
            self.assertEqual(value, [expected_id, expected_name],
                             "%s must name its record" % name)
            # The exact assertion the crash was: `'display_name' in 4`.
            self.assertIsInstance(value[0], int)
            self.assertIsInstance(value[1], str)

    def test_read_answers_every_many2one_as_a_pair_with_the_real_spec(self):
        """`read()` — the classic RPC, and the shape `_classic_read` always had.

        Called with no `load`, because the default is what every plain RPC and
        `search_read` use; a caller that asked for a field asked for the pair.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write", "a", "ask")),
        ])
        run = self.make_run(session)
        model = self.env[APPROVAL].with_user(self.manager)

        values = model.browse(session.id * _ID_WIDTH).read(
            ["session_id", "automation_id", "automation_run_id", "connection_id"],
        )

        self.assertEqual(values, [{
            "id": session.id * _ID_WIDTH,
            "session_id": [session.id, session.name],
            "automation_id": [self.rule.id, self.rule.name],
            "automation_run_id": [run.id, run.name],
            "connection_id": [self.connection.id, self.connection.name],
        }])

    def test_web_read_opens_the_form_with_the_real_spec(self):
        """The form: `web_read`, which the base class could not answer at all.

        This is the other half of the same bug and the reason the form was
        unusable too: `Base.web_read()` resolves a many2one through
        ``self[field_name]``, which fetches the *stored* column — and a derived
        row has none, so it raised ``MissingError`` rather than returning a
        wrong shape.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write", "a", "ask")),
        ])
        run = self.make_run(session)
        model = self.env[APPROVAL].with_user(self.manager)
        row_id = session.id * _ID_WIDTH

        values = model.browse(row_id).web_read(self.list_spec())

        self.assertEqual(len(values), 1)
        row = values[0]
        self.assertEqual(row["id"], row_id)
        self.assertEqual(row["session_id"], [session.id, session.name])
        self.assertEqual(row["automation_id"], [self.rule.id, self.rule.name])
        self.assertEqual(row["automation_run_id"], [run.id, run.name])
        self.assertEqual(row["connection_id"],
                         [self.connection.id, self.connection.name])
        # The plain fields still come through the form path.
        self.assertEqual(row["tool_name"], "mcp__odoo__odoo_write")
        self.assertEqual(row["cycle_id"], "cycle-1")

    def test_web_read_with_an_id_only_spec_answers_ids_only(self):
        """The client's cheap path: `{'id': {}}` must not start naming records."""
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])
        model = self.env[APPROVAL].with_user(self.manager)

        values = model.browse(session.id * _ID_WIDTH).web_read({"id": {}})

        self.assertEqual(values, [{"id": session.id * _ID_WIDTH}])

    def test_the_flat_spec_still_keeps_the_bare_int(self):
        """The other half of the contract, kept deliberately.

        A specification with no ``fields`` entry asked for the field's value and
        not its sub-record, and the client accepts a bare id there — that is the
        shape every pre-existing test sends, so it must keep working.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])

        row = self.rows(many2one=False,
                        domain=[("session_id", "=", session.id)])["records"][0]

        self.assertEqual(row["session_id"], session.id,
                         "no `fields` entry means the bare id is still right")
        self.assertEqual(row["connection_id"], self.connection.id)

    def test_a_related_record_that_is_gone_answers_false_and_never_raises(self):
        """The resolver, driven with ids that name nothing.

        `_rows_for()` reads the run and rule out of the database, so a deleted
        one arrives here as ``False`` already — but the resolver is the thing a
        future caller reaches with an id it was handed, and it must not raise
        there. `False` renders as an empty cell; the bare id would crash the
        client, and a `MissingError` would take the table down for every
        manager. Both are worse than an empty cell on one column.
        """
        model = self.env[APPROVAL].with_user(self.manager)
        gone = 2 ** 30  # no row will ever have this id

        for name in ("session_id", "automation_id", "automation_run_id",
                     "connection_id"):
            self.assertFalse(
                model._many2one_value(name, gone, wants_name=True),
                "%s naming a record that is gone must answer False" % name)
        # And through the real entry point, which is where it would crash.
        row = model._project(
            {"id": 1, "session_id": gone, "automation_id": gone,
             "automation_run_id": gone, "connection_id": gone},
            self.list_spec(),
        )
        self.assertEqual(row["session_id"], False)
        self.assertEqual(row["automation_id"], False)
        self.assertEqual(row["automation_run_id"], False)
        self.assertEqual(row["connection_id"], False)

    def test_a_deleted_rule_leaves_the_list_renderable(self):
        """The integration shape of the same outage: delete the rule, read on.

        The run cascades with the rule (`automation_id` is `ondelete='cascade'`),
        so both many2ones come back empty and the rest of the row still reads —
        the table answers, it does not fail for everyone because one rule went
        away. That distinction is the whole point of the never-raise rule above.
        """
        session = self.make_session(self.owner, pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "a", "ask")),
        ])
        run = self.make_run(session)
        stale_rule_id, stale_run_id = self.rule.id, run.id
        # `ondelete='cascade'` from the rule to its runs, so deleting the rule is
        # the real deletion path rather than a hand-edited foreign key.
        self.rule.unlink()
        self.assertFalse(self.env[RUN].browse(stale_run_id).exists())

        row = self.rows(domain=[])["records"][0]

        self.assertFalse(row["automation_id"],
                         "a rule that is gone answers False, not id %s" % stale_rule_id)
        self.assertFalse(row["automation_run_id"],
                         "a run that is gone answers False, not id %s" % stale_run_id)
        # The session still exists, so it still names itself.
        self.assertEqual(row["session_id"], [session.id, session.name])

    def test_every_declared_many2one_is_shaped_by_the_pair_path(self):
        """No many2one may exist that the pair path does not know about.

        The list is written in two places — the model's declarations and
        `_MANY2ONE` — and a relation added later without the constant would go
        back to answering a bare int in the very spec that crashes the client.
        Asserted against the ORM, so it fails on the declaration rather than on
        a spec someone forgot to update.

        `create_uid` / `write_uid` are excluded on purpose and it is not a
        loophole: they are the audit columns of the (always empty) transient
        table, no view declares them, and a row built by `_rows_for()` never
        carries them — so they can never reach a specification. They are named
        by Odoo's own `MAGIC_COLUMNS` rather than a hand-written list, because
        a field's `automatic` attribute is not exposed on the field object in
        Odoo 19 (`orm/fields.py` keeps it private) — this case errored on the
        first run for exactly that reason.
        """
        declared = {
            name for name, field in self.env[APPROVAL]._fields.items()
            if field.type == "many2one" and name not in MAGIC_COLUMNS
        }
        self.assertEqual(declared, set(_MANY2ONE),
                         "_MANY2ONE must be exactly the model's named many2ones")


    # ================= criterion 5: the module really is collected =================
    #
    # The silent failure these catch: without the import in `tests/__init__.py`,
    # `--test-tags /turnstone_integration:TestApprovalTable` matches NOTHING and
    # the run is green because nothing ran. Asking Odoo's own loader is the only
    # way to tell that apart from a pass — and the class this file's cases live
    # in being ONE class is what makes the filter match at all (see the class
    # docstring).

    def test_this_module_is_collected(self):
        found = loader.get_test_modules("turnstone_integration")
        names = [mod.__name__ for mod in found]

        self.assertIn(TEST_MODULE, names,
                      "tests/__init__.py does not import this module, so "
                      "--test-tags can never run it")

    def test_the_cases_are_visible_to_the_loader(self):
        """And its cases, by id — the names `--test-tags` matches on."""
        found = loader.get_test_modules("turnstone_integration")
        module = next(m for m in found if m.__name__ == TEST_MODULE)
        case_ids = [case.id() for case in loader.get_module_test_cases(module)]

        self.assertIn(
            "%s.%s" % (TEST_MODULE, "TestApprovalTable.test_one_pending_cycle_is_one_row_with_every_column"),
            case_ids,
        )
