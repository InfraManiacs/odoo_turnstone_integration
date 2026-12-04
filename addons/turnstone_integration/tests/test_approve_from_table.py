"""Deciding a pending approval from its row, without opening the chat.

#5977 built the Pending approvals table; every row is a pointer to the chat
(`action_open_session()`). This file is #5979's half — decision 005 §3's "sees
the table, opens a row, reviews a read-only stream, approves or denies".

WHY ONE CLASS

Odoo's `--test-tags` filter matches a test by its CLASS name:
`/turnstone_integration:TestApproveFromTable` collects every case in a class with
that name and nothing else. Splitting the criteria into a class each makes the
command collect nothing, and Odoo reports "0 failed of 0 tests" — a green run
that proved nothing (`tests/test_approval_table.py` documents the same trap;
#5988 and #5991 each hit it).

WHAT EACH BLOCK PROVES

1. **The stream renders before any remote call, through the archive read path.**
   `action_transcript()` returns `turnstone.session._archive_payload()` when the
   server offers it, the chat's stored view otherwise — the same precedence the
   chat's `threadMessages` getter applies, plus `read_only: True`. A second
   renderer would pass a hand-written expectation and disagree with the chat
   about what the conversation is.
2. **Approve and Deny call `action_approve()` exactly once per click, then
   re-render.** The arity is asserted on the mock's request log, not on a stub:
   a retried approve is a second decision and doubles the remote reads.
3. **Any `group_turnstone_manager` member may approve an automation session's
   tool call; a session's owner may approve their own; everyone else is refused
   with `AccessError`.** Each case goes through `action_decide()` — the entry a
   forged click reaches — in an environment bound to the user in question.
4. **A failed approval raises with the server's reason and leaves the row
   pending.** The client turns the `UserError` into the `display_notification`;
   this asserts the half that would be wrong if the error were swallowed.
5. **`already_resolved` answers `answered_elsewhere` without raising.** A second
   click on an already-resolved cycle is a no-op, not a failure, and it logs no
   second decision.

THE FIXTURE IS THE MOCK'S, NOT A STUB, WHEREVER A REQUEST GOES OUT

`TurnstoneTransactionCase` pins every socket to the mock's host and resets the
mock before each test (`tests/common.py` states the rule). The payloads planted
here are the observed 1.8.3 shape (`discoveries/turnstone-approval-policy.md`
§4), including the plain-string `heuristic_verdict` the mock really sends.

Tagged `post_install` with `-at_install`: `TransactionCase` carries
`{'standard', 'at_install'}` and `@tagged` *adds*, so `post_install` alone would
run every case twice (`testing/odoo-test-runner-behaviour.md`).
"""

import json

from odoo.exceptions import AccessError, UserError
from odoo.tests import loader, new_test_user, tagged

from odoo.addons.turnstone_integration.models.turnstone_approval import _ID_WIDTH

from .common import MockTurnstone, TurnstoneTransactionCase

APPROVAL = "turnstone.approval"
SESSION = "turnstone.session"
RUN = "turnstone.automation.run"
RULE = "turnstone.automation"
TEST_MODULE = "odoo.addons.turnstone_integration.tests.test_approve_from_table"

#: The workstream the approval is planted on. Pinned so the assertion can name
#: it, which is the whole point of the mock's pinning.
WS_ID = "ws-approve-1"
CYCLE_ID = "cycle-5979-1"
CALL_ID = "call-5979-4"
TOOL_NAME = "mcp__odoo__odoo_write"

#: One `PendingApprovalDetail` envelope, in the shape 1.8.3 sends: `cycle_id` on
#: the envelope, the call under `items[]`, because
#: `turnstone_session._flatten_approvals()` reads exactly those two levels.
PENDING = [
    {
        "cycle_id": CYCLE_ID,
        "call_id": CALL_ID,
        "judge_pending": False,
        "items": [
            {
                "call_id": CALL_ID,
                "header": "Approval required",
                "preview": "odoo_write(model='account.move', ids=[42], "
                           "values={'invoice_date': '2026-11-30'})",
                "func_name": TOOL_NAME,
                "approval_label": "Re-date a draft invoice",
                "needs_approval": True,
                # The observed shape: a plain STRING, not a verdict object.
                "heuristic_verdict": "ask",
            }
        ],
    },
]

TURNS = [
    {"role": "user", "content": "Re-date the November drafts."},
    {"role": "assistant", "content": "I need your approval to write."},
]


@tagged("post_install", "-at_install")
class TestApproveFromTable(TurnstoneTransactionCase):
    """The whole flow, as ONE class — the name `--test-tags` matches."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rule = cls.env[RULE].create({
            "name": "Nightly re-dating",
            "agent_id": cls.agent.id,
            "trigger_type": "manual",
            # Required on the rule, and deliberately trivial: nothing here
            # launches a run, so the prompt is never rendered.
            "prompt_template": "Re-date the November drafts.",
        })
        # The identity a run can borrow: not a person, so it can never decide.
        cls.automation_user = new_test_user(
            cls.env, login="approve-automation-bot", name="Automation User",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        # A second ordinary Turnstone User, for "somebody else's session": the
        # fixture's own `user` is this file's owner, and a case that reused it
        # as both would pass for the wrong reason.
        cls.other = new_test_user(
            cls.env, login="approve-other", name="Another Turnstone User",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )

    def setUp(self):
        super().setUp()
        self.seed_pending()
        self.session = self.open_session()
        self.make_run(self.session)

    # -- fixtures ----------------------------------------------------------

    def seed_pending(self, ws_id=WS_ID, pending=None):
        """A workstream waiting for a person, planted through the mock.

        `activity` is set because a resolved session must not still read "waiting
        for approval" in the rail, and that only means something if it read it
        before.
        """
        return self.mock.seed_transcript(
            ws_id,
            TURNS,
            kind="coordinator",
            name="Q4 invoice reconciliation",
            activity="Waiting for approval to re-date an invoice",
            activity_state="attention",
            pending_approval_details=PENDING if pending is None else pending,
        )

    def open_session(self, ws_id=WS_ID, user=None, pending=None):
        """An Odoo session mirrored from the mock, owned by `user`.

        `user` is not optional in practice for the authorization cases: the row
        is derived from the SESSION, so "another user's session" has to be
        another user's ROW, and a session created as the default owner would
        make every seat case pass for the wrong reason.

        `pending` seeds that session's own cycle. Omitted, the fixture's shared
        ``PENDING`` is planted — and a second session needs its OWN ws_id (which
        the caller supplies) because the mock 409s on a ws_id already in use.
        """
        if ws_id != WS_ID:
            # A second session is a second workstream, and the mock's `seed`
            # refuses a ws_id it already holds. `setUp` planted only WS_ID, so
            # anything else has to plant itself.
            self.seed_pending(ws_id=ws_id, pending=pending)
        session = self.make_session(user or self.owner(), name="Approval session",
                                    ws_id=ws_id, kind="coordinator")
        session.sync_from_server()
        self.assertEqual(session.state, "attention", "the fixture did not mirror")
        self.assertTrue(session.has_pending_approval)
        return session

    def owner(self):
        """The session's owner: this ticket's ordinary Turnstone User."""
        return self.user

    def make_run(self, session, rule=None):
        """The `done` run that started `session`, made the way a launch makes one.

        `turnstone.automation.run.create()` refuses a state other than `queued`,
        so the fixture goes through the same transitions the launch service uses
        rather than writing `done` and hoping.
        """
        run = self.env[RUN].create({
            "automation_id": (rule or self.rule).id,
            "idempotency_key": "key-%s-%s" % (session.id, session.ws_id),
        })
        return run._mark_running()._mark_done(session)

    def row(self, session=None, user=None, ordinal=0):
        """The approval row as the browser reaches it: `browse(<synthetic id>)`."""
        session = session or self.session
        return self.as_user(user or self.admin_user)[APPROVAL].browse(
            session.id * _ID_WIDTH + ordinal
        )

    def forget(self, ws_id=WS_ID):
        """Turn retention on, expire the workstream, and prove it went."""
        self.mock.set_retention(max_workstreams=1)
        self.mock.expire_workstream(ws_id, reason="OTI-5979 approve from table")
        self.assertIn(
            ws_id, [row.get("ws_id") for row in self.mock.retention()["expired"]],
            "the mock has no tombstone, so it never forgot this workstream",
        )

    def approve_calls(self):
        """The approve requests that actually reached the mock."""
        return [c for c in self.turnstone_calls()
                if c["method"] == "POST" and c["path"].endswith("/approve")]

    def turnstone_calls(self, since=None):
        """The requests that reached the mock's REAL API, not its own plumbing.

        Three kinds of entry are excluded, and each would make an assertion about
        "nothing went out" fail for a reason that is not the product:

        * ``/v1/api/admin/mock/…`` — the harness's control plane, which is how a
          test reads this log. Counting it would count the measurement.
        * ``/health`` — the mock CONTAINER's own docker healthcheck, which runs
          every two seconds for the whole suite. It is not Odoo traffic and it
          has no session in it.

        This is how the rest of the suite filters too (`test_auto_continuation`
        matches on the path it cares about); a bare length comparison against the
        whole log is a race with the harness's own instrumentation.
        """
        return [
            entry for entry in self.mock.request_log(limit=1000)
            if not entry.get("path", "").startswith("/v1/api/admin/")
            and entry.get("path") != "/health"
            and (since is None or entry.get("seq", 0) > since)
        ]

    def audit_rows(self, session=None):
        return self.env["turnstone.audit.log"].sudo().search([
            ("session_id", "=", (session or self.session).id),
            ("action", "in", ("tool_approve", "tool_deny")),
        ])

    # ================= 1: the stream, before any remote call =================

    def test_the_stream_is_the_archive_read_path_not_a_second_renderer(self):
        """`action_transcript()` returns the chat's own stream, plus two facts.

        Asserted against the session's own `_archive_payload()` rather than a
        hand-written shape: a second renderer would pass a shape this test
        invented and disagree with the chat about what the conversation is.
        """
        payload = self.row().action_transcript()

        self.assertEqual(payload["archive"], self.session._archive_payload(),
                         "the row's stream is not the archive read path's payload")
        self.assertTrue(payload["read_only"],
                        "the pane must say it is read-only, not merely lack a composer")
        self.assertEqual(payload["session_id"], self.session.id)
        self.assertEqual(payload["cycle_id"], CYCLE_ID)
        self.assertEqual(payload["call_id"], CALL_ID)
        self.assertEqual(payload["tool_name"], TOOL_NAME)

    def test_the_stream_renders_before_any_remote_call(self):
        """No request reaches Turnstone to read the stream.

        The stream is Odoo's own copy of turns it already holds, so reading it
        must not be a round trip: the chat polls every two seconds and the pane
        opens on a click. The mock's request log is the only thing that can say
        "nothing went out".

        Counted EXCLUDING the control plane (`/v1/api/admin/mock/…`): reading
        this log is itself a request the mock records, so a bare length
        comparison would count the measurement and fail on its own instrumentation
        — which is exactly how this test failed the first time.
        """
        before = self.turnstone_calls()
        mark = before[-1]["seq"] if before else 0

        self.row().action_transcript()

        self.assertEqual(self.turnstone_calls(since=mark), [],
                         "reading the stream contacted Turnstone; it is Odoo's own copy")

    def test_a_live_remote_is_disclosed_rather_than_drawn_as_an_empty_thread(self):
        """`available` stays the server's own: the chat holds this view, not the archive.

        A 404 clears `pending_approval_json` (`_record_remote_gone()`), so an
        approval row can never meet an available archive. The stream then renders
        the chat's own stored view — what the person is actually deciding about —
        and `available: False` is the server's honest answer, not an empty pane.
        """
        payload = self.row().action_transcript()

        self.assertFalse(payload["archive"]["available"],
                         "a live remote must never render from the archive")
        self.assertFalse(payload["remote_gone"])
        self.assertEqual(payload["source"], "view")
        self.assertEqual([m["body"] for m in payload["messages"]],
                         [m["body"] for m in self.session._as_dict()["messages"]],
                         "the stream is not the chat's own stored view")

    def test_an_archived_transcript_is_what_the_stream_offers_when_the_remote_is_gone(self):
        """The archive arm, when there is one: the same rows the chat renders.

        Reached here by expiring the workstream and then re-inserting the cycle
        the row names — the one shape where a row and an archive coexist, and the
        reason the precedence is written down rather than assumed: the archive is
        the only copy of the conversation, and the row is the thing being decided
        about before it can be forgotten.
        """
        self.forget()
        self.session.sync_from_server()
        archive = self.session._archive_payload()
        self.assertTrue(archive["available"], "the fixture did not archive")
        # Put the question back on the row: a decision that arrived after the 404.
        self.session.sudo().write({
            "pending_approval_json": json.dumps(PENDING),
            "state": "attention",
        })

        payload = self.row().action_transcript()

        self.assertEqual(payload["source"], "archive")
        self.assertEqual(payload["archive"], archive,
                         "the stream is not the archive read path's payload")
        self.assertEqual([m["body"] for m in payload["messages"]], [m["body"] for m in archive["messages"]])

    # ================= 2: one decision per click =================

    def test_approving_sends_one_decision_and_clears_the_row(self):
        """One approve POST per click — not two, and the row leaves the table.

        `action_approve()` ends in `sync_from_server()`, so a second call doubles
        the remote reads and can race #detect into a duplicate turn.
        """
        before = len(self.approve_calls())

        result = self.row().action_decide(True)

        self.assertTrue(result["answered"])
        self.assertFalse(result["answered_elsewhere"])
        self.assertEqual(len(self.approve_calls()) - before, 1,
                         "the decision reached the server %d times"
                         % (len(self.approve_calls()) - before))
        body = json.loads(self.approve_calls()[-1]["body"])
        self.assertIs(body["approved"], True)
        self.assertEqual(body["cycle_id"], CYCLE_ID)

        # The re-render: the rows are derived, so the cycle leaving the payload
        # IS the row leaving the table.
        self.assertFalse(self.session.has_pending_approval)
        self.assertIsNone(self.row().action_transcript(),
                          "the row is still on the table after approving it")
        self.assertEqual(len(self.audit_rows()), 1)
        self.assertEqual(self.audit_rows().action, "tool_approve")
        self.assertEqual(self.audit_rows().tool_name, TOOL_NAME)

    def test_denying_sends_one_decision_with_its_feedback(self):
        """Deny is the same operation with a different verb, once, and says why."""
        before = len(self.approve_calls())

        result = self.row().action_decide(False, feedback="not these invoices")

        self.assertTrue(result["answered"])
        self.assertEqual(len(self.approve_calls()) - before, 1)
        body = json.loads(self.approve_calls()[-1]["body"])
        self.assertIs(body["approved"], False)
        self.assertEqual(body["feedback"], "not these invoices")
        self.assertFalse(self.session.has_pending_approval)
        self.assertEqual(self.audit_rows().action, "tool_deny")

    # ================= 3: who may decide =================

    def test_an_administrator_may_decide_any_automation_session(self):
        """Any `group_turnstone_manager` member may decide — not the owner alone.

        An automation's `run_as` can be the automation user, who is not a person
        who can log in (`turnstone_automation.py:893`), so the decision has to be
        reachable by the admins.
        """
        theirs = self.open_session(ws_id="ws-approve-other", user=self.other)
        self.make_run(theirs)

        result = self.row(theirs, user=self.admin_user).action_decide(True)

        self.assertTrue(result["answered"])
        self.assertFalse(theirs.has_pending_approval)

    def test_the_owner_may_decide_their_own(self):
        """An ordinary Turnstone User decides their own session's cycle."""
        result = self.row(user=self.user).action_decide(True)

        self.assertTrue(result["answered"])
        self.assertFalse(self.session.has_pending_approval)

    def test_another_turnstone_user_is_refused_and_the_row_stays_pending(self):
        """A second Turnstone User is refused with `AccessError`, not shown nothing.

        Asserted on the mock's log as well as the exception: a refusal that had
        already sent the decision would look identical to the caller and be wrong
        on the server.
        """
        before = len(self.approve_calls())

        with self.assertRaises(AccessError):
            self.row(user=self.other).action_decide(True)

        self.assertEqual(len(self.approve_calls()) - before, 0,
                         "a refused decision still went out")
        self.assertTrue(self.session.has_pending_approval,
                        "a refused decision must leave the row pending")
        self.assertFalse(self.audit_rows(), "a refused decision was logged")

    def test_an_outsider_is_refused_both_the_stream_and_the_decision(self):
        """Reading the stream IS reading the session, so the same rule governs it."""
        with self.assertRaises(AccessError):
            self.row(user=self.outsider).action_transcript()
        with self.assertRaises(AccessError):
            self.row(user=self.outsider).action_decide(True)
        self.assertTrue(self.session.has_pending_approval)

    def test_the_automation_user_is_refused_the_decision(self):
        """The automation user is not a person, and gets no personal approval.

        It is neither the session's owner nor a manager, so `_check_owner()`
        refuses it. A special case that let it through would be an unattended
        identity approving its own tool calls — the thing decision 005 §1 exists
        to prevent.
        """
        with self.assertRaises(AccessError):
            self.row(user=self.automation_user).action_decide(True)

        self.assertTrue(self.session.has_pending_approval)

    # ================= 4: an honest failure =================

    def test_a_decision_needs_a_boolean(self):
        """A string "true" is refused rather than read as approval.

        The client sends a boolean; a `"true"` string read as approvable would
        record the opposite of what was meant.
        """
        before = len(self.approve_calls())

        with self.assertRaises(UserError):
            self.row().action_decide("true")

        self.assertEqual(len(self.approve_calls()) - before, 0)
        self.assertTrue(self.session.has_pending_approval,
                        "a refused decision must leave the row pending")

    def test_a_forged_row_id_decides_nothing(self):
        """An id no cycle names returns None — the row is gone, not decided.

        The synthetic id is `session * 1000 + ordinal`, so it is guessable. A
        forged id must not fall back to "decide whatever is pending", which would
        be a person consenting to a tool call they were never shown.
        """
        forged = self.row(ordinal=7)
        before = len(self.approve_calls())

        self.assertIsNone(forged.action_transcript())
        self.assertIsNone(forged.action_decide(True))

        self.assertEqual(len(self.approve_calls()) - before, 0,
                         "a forged row id still sent a decision")
        self.assertTrue(self.session.has_pending_approval)

    def test_a_row_that_names_more_than_one_cycle_decides_nothing(self):
        """A recordset holding more than one row is None, not "the first one".

        `browse([id, id])` is a caller that named two rows; answering it by
        taking `self[0]` is how a click decides about a row a person was not
        looking at.
        """
        empty = self.as_user(self.admin_user)[APPROVAL].browse()

        self.assertIsNone(empty.action_transcript())
        self.assertIsNone(empty.action_decide(True))

    # ================= 5: already_resolved is a no-op, not an error =================

    def test_a_second_click_answers_answered_elsewhere_and_logs_nothing(self):
        """The decision landed before this click: say so, do not raise.

        The server answers 409 "stale cycle_id" for a cycle that is no longer
        pending; `TurnstoneClient.approve` turns that into
        `{"already_resolved": True}`. The row reports `answered_elsewhere` and
        logs no second decision, because the first click already recorded it.
        """
        self.row().action_decide(True)
        self.assertEqual(len(self.audit_rows()), 1)

        # The row still names the cycle (a second tab that raced the first
        # response's sync) while the server no longer holds it.
        self.session.sudo().write({
            "pending_approval_json": json.dumps(PENDING),
            "state": "attention",
        })
        before = len(self.approve_calls())

        second = self.row().action_decide(True)

        self.assertFalse(second["answered"])
        self.assertTrue(second["answered_elsewhere"])
        self.assertNotIn("error", second,
                         "an already-resolved click must not read as a failure")
        self.assertEqual(len(self.approve_calls()) - before, 1,
                         "the click must still have been sent exactly once")
        self.assertEqual(len(self.audit_rows()), 1,
                         "an already-resolved click logged a second decision")

    # ================= the module really is collected =================

    def test_this_module_is_collected(self):
        """Without the import in `tests/__init__.py`, `--test-tags` matches NOTHING.

        Asking Odoo's own loader is the only way to tell "collected" from "green
        because nothing ran".
        """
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
            "%s.%s" % (TEST_MODULE, "TestApproveFromTable.test_approving_sends_one_decision_and_clears_the_row"),
            case_ids,
        )
