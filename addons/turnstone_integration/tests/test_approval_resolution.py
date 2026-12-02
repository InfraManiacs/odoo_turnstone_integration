"""Clicking Approve or Deny actually resolves the approval, and clears the prompt.

WHY THIS FILE EXISTS

The mock's ``POST /v1/api/workstreams/{ws_id}/approve`` was a **501 stub**
(OTI-5934). Every approval run therefore stopped at "the click reached the
server": the mock's request log showed the POST, the mock answered
``501 not implemented in the mock yet: approval resolution``, and the client
correctly showed an error toast. Nothing past the boundary could be verified —
not that the prompt clears, not that the session leaves ``attention``, not that
``approve()``'s ``already_resolved`` no-op ever fires — because a server that
never resolves anything never has a second click land on a stale cycle.

So the mock now resolves (``state.resolve_approval``, ``server.handle_approve``)
and this file is the evidence that it does, stated the way the surface is used:

* **A seeded pending approval resolves.** The fixture plants the same
  ``PendingApprovalDetail`` ``scripts/dev-seed.py`` seeds for ``ws-dev-3`` — one
  envelope, ``cycle_id`` on it, the tool call under ``items[]`` — reads it back
  through the addon, clicks Approve, and asserts the mock cleared it and the
  session is ``idle``. Read from ``/detail`` afterwards, not from the approve
  response, because the response is the mock's own word and detail is what the
  chat polls.
* **Deny resolves it too.** A deny is the same operation with a different verb
  on a real server (a decision is recorded, the cycle stops being pending); the
  mock reproduces the state change and nothing else, because there is no agent
  here to tell anything to.
* **A second click on the same cycle is the client's ``already_resolved``
  no-op**, not an error. That path in ``turnstone_session.action_approve`` —
  written for a real server's 409 "stale cycle_id" — had never run against the
  mock, because the stub answered 501 before it could.
* **Nothing pending is a 200 with ``cycle_id: null``**, which is what
  ``ApproveResponse`` documents. A 404 there would be the mock inventing an
  error the real server does not send.

WHAT IS NOT TESTED HERE

The **browser**. No Chrome in the Odoo test image, so "the prompt disappears
from the conversation" is asserted where it is decidable — the mock's pending
list is empty and the synced session has no pending approval — and the click
itself belongs to ``scripts/browser-smoke.mjs`` / a manual run against the dev
stack. That split is the same one ``test_session_persistence`` makes for the
transcript, and for the same reason.
"""

import json

from odoo.tests import tagged

from odoo.addons.turnstone_integration.models.turnstone_client import (
    TurnstoneConflict,
    TurnstoneNotFound,
)

from .common import TurnstoneTransactionCase

#: The workstream the approval is planted on. Pinned so the assertion can name
#: it, which is the whole point of the mock's pinning.
WS_ID = "ws-approval-1"

#: The nested cycle ``scripts/dev-seed.py`` seeds for ``ws-dev-3``, reduced to
#: one tool call. Shaped like the real ``PendingApprovalDetail`` from 1.8.3:
#: ``cycle_id`` on the envelope, the call under ``items[]``, because
#: ``turnstone_session._flatten_approvals`` reads exactly those two levels.
PENDING = [
    {
        "cycle_id": "cycle-5934-1",
        "call_id": "call-5934-9",
        "judge_pending": False,
        "items": [
            {
                "call_id": "call-5934-9",
                "header": "Approval required",
                "preview": "odoo_write(model='account.move', ids=[42], "
                           "values={'invoice_date': '2026-11-30'})",
                "func_name": "mcp__odoo__odoo_write",
                "approval_label": "Re-date a draft invoice",
                "needs_approval": True,
                "heuristic_verdict": "ask",
            }
        ],
    },
]


@tagged("post_install", "-at_install")
class ApprovalCase(TurnstoneTransactionCase):
    """Shared arrangement: one seeded pending approval, and the helpers to read it."""

    def setUp(self):
        super().setUp()
        self.seed_pending()

    def seed_pending(self, ws_id=WS_ID, pending=None):
        """Plant a workstream that is waiting for a person.

        Through the mock's control plane, exactly as ``scripts/dev-seed.py``
        does it, so what the chat sees is a session the mock holds rather than a
        state this fixture invented in Python. ``activity`` is set because a
        resolved session must not still read "waiting for approval" in the rail,
        and that only means something if it read it before.
        """
        return self.mock.seed(
            kind="coordinator",
            ws_id=ws_id,
            name="Q4 invoice reconciliation",
            activity="Waiting for approval to re-date an invoice",
            activity_state="attention",
            pending_approval_details=PENDING if pending is None else pending,
            messages=[
                {"role": "user", "content": "Re-date the November drafts."},
                {"role": "assistant", "content": "I need your approval to write."},
            ],
        )

    def remote(self, ws_id=WS_ID):
        """The mock's own record — what the chat polls, not what Odoo thinks."""
        rows = {row["id"]: row for row in self.mock.workstreams()}
        self.assertIn(ws_id, rows, "the workstream is gone from the mock")
        return rows[ws_id]

    def open_session(self, ws_id=WS_ID):
        """An Odoo session mirrored from the mock, in ``attention``.

        Created with the ``ws_id`` already set and then synced, which is how the
        addon attaches to a workstream that already exists — the same path
        ``scripts/dev-seed.py`` uses (``adopt()``).
        """
        session = self.make_session(name="Approval session", ws_id=ws_id,
                                    kind="coordinator")
        session.sync_from_server()
        return session

    def approve_through_client(self, ws_id, approved, kind="coordinator", **kwargs):
        """The exact call the chat makes, through the addon's own client.

        ``action_approve`` reaches this through ``connection_id._client()``; going
        through the client here keeps the request body and the 409 handling in the
        loop, which is the half of the contract the mock has to be right about.

        ``kind`` is not optional in practice: ``TurnstoneClient._ws_prefix``
        sends a coordinator to the console path and everything else through the
        route proxy, and the mock enforces that pairing (a coordinator on the
        route path is a 404 "the routing proxy hosts interactive sessions
        only"). Leaving it to the default would have every assertion here fail as
        a 404 that says nothing about approvals — which is how this was found.
        """
        return self.connection._client().approve(ws_id, approved, kind=kind, **kwargs)


@tagged("post_install", "-at_install")
class TestSeededApprovalResolves(ApprovalCase):
    """AC 1 and 2: approve and deny both resolve the pending cycle."""

    def test_the_fixture_plants_a_real_pending_approval(self):
        """The arrangement itself, so a resolution test cannot pass vacuously.

        Without this, every assertion below would pass against a workstream that
        never had an approval — "nothing is pending" would be true from the
        start and prove nothing about the endpoint.
        """
        record = self.remote()
        self.assertEqual(record["state"], "attention")
        self.assertEqual(len(record["pending_approval_details"]), 1)
        self.assertEqual(record["pending_approval_details"][0]["cycle_id"],
                         "cycle-5934-1")

        session = self.open_session()
        self.assertEqual(session.state, "attention",
                         "a pending approval is what maps to attention")
        self.assertTrue(session.has_pending_approval)

    def test_approving_clears_the_pending_cycle_and_leaves_the_session_idle(self):
        """AC 1: approve resolves the cycle — in the mock's state, not just its reply.

        Asserted on ``/detail`` after the click rather than on the approve
        response, because detail is what the chat polls and what a person sees
        next. A response that claimed success while the state stayed
        ``attention`` would look identical in the response and wrong on screen.
        """
        self.open_session()
        answer = self.approve_through_client(WS_ID, True)

        self.assertEqual(answer.get("status"), "ok", answer)
        self.assertEqual(answer.get("cycle_id"), "cycle-5934-1",
                         "the resolved cycle is echoed, so a caller can match it")

        record = self.remote()
        self.assertEqual(record["pending_approval_details"], [],
                         "the pending approval survived an approve")
        self.assertEqual(record["state"], "idle",
                         "attention must become idle once nothing is pending")
        self.assertEqual(record["activity"], "",
                         "an idle session must not still read 'waiting for approval'")

    def test_denying_resolves_the_cycle_the_same_way(self):
        """AC 2: deny is not a different state, only a different verb.

        A real server records the decision either way and stops waiting; nothing
        about the *session's* observable state distinguishes approve from deny,
        because the difference is in what the agent is told and this server has
        no agent. Reproducing a difference (leaving a denied session in
        ``attention``, say) would be the mock inventing behaviour — and would
        leave a denied prompt on screen forever.
        """
        self.open_session()
        answer = self.approve_through_client(WS_ID, False)

        self.assertEqual(answer.get("status"), "ok", answer)
        self.assertEqual(answer.get("cycle_id"), "cycle-5934-1")
        record = self.remote()
        self.assertEqual(record["pending_approval_details"], [],
                         "a deny must clear the prompt as surely as an approve")
        self.assertEqual(record["state"], "idle")

    def test_the_mock_records_which_way_the_decision_went(self):
        """The request log is what proves a deny was sent as a deny.

        ``POST`` /approve reaches the mock either way, and if it answered
        identically for both, a client that dropped ``approved`` (or sent
        ``"false"`` as a string) would pass every test above. The logged body is
        the only place the verb is visible on the wire.
        """
        self.open_session()
        self.approve_through_client(WS_ID, False, feedback="not these invoices")

        calls = self.mock.request_log(method="POST")
        approves = [c for c in calls if c["path"].endswith("/approve")]
        self.assertEqual(len(approves), 1, [c["path"] for c in calls])
        self.assertEqual(approves[0]["status"], 200, approves[0])
        body = json.loads(approves[0]["body"])
        self.assertIs(body["approved"], False,
                      "the mock must be told which way the person decided")
        self.assertEqual(body["feedback"], "not these invoices")

    def test_the_prompt_is_gone_from_the_session_the_chat_reads(self):
        """AC: the prompt disappears — the client's own view, after a sync.

        ``action_approve`` ends with ``sync_from_server()``, so what a chat shows
        afterwards is the payload this asserts on: no pending approvals, state
        ``idle``, and the transcript untouched (a decision is not a turn).
        """
        session = self.open_session()
        before = len(session.message_ids)

        payload = session.action_approve(True)

        self.assertFalse(session.has_pending_approval,
                         "the prompt is still on the session after approving")
        self.assertEqual(payload["pending_approvals"], [])
        self.assertEqual(payload["state"], "idle")
        self.assertEqual(len(session.message_ids), before,
                         "resolving an approval must not append a turn")
        self.assertEqual(
            [m["body"] for m in payload["messages"]],
            ["Re-date the November drafts.", "I need your approval to write."],
            "the conversation itself is untouched by a decision",
        )


@tagged("post_install", "-at_install")
class TestApprovalOnAnEmptyCycle(ApprovalCase):
    """AC 3: nothing pending answers ``already_resolved`` or a null cycle, never a 501."""

    def test_a_second_click_is_the_already_resolved_no_op(self):
        """The path this whole ticket unblocked.

        ``turnstone_session.action_approve`` documents a second click on an
        approval that already landed: the real server answers 409 "stale
        cycle_id", ``TurnstoneClient.approve`` turns that into
        ``{"already_resolved": True}``, and the caller syncs instead of logging a
        second decision. Before OTI-5934 the mock answered 501, so this branch
        could not be reached at all — which is why ``test_session_create`` still
        covers it with a stub client and nothing covered the wire.
        """
        session = self.open_session()
        session.action_approve(True)

        second = self.approve_through_client(
            WS_ID, True, cycle_id="cycle-5934-1",
        )
        self.assertTrue(second.get("already_resolved"),
                        "a stale cycle must be reported as already resolved, got %r"
                        % (second,))

        calls = [c for c in self.mock.request_log(method="POST")
                 if c["path"].endswith("/approve")]
        self.assertEqual([c["status"] for c in calls], [200, 409],
                         "the second click must be a 409, which is what the client "
                         "reads as a no-op: %r" % (calls,))

    def test_the_early_return_logs_no_second_decision(self):
        """A click that lands on an already-resolved cycle records nothing.

        ``action_approve`` returns early on ``already_resolved`` precisely so the
        trail answers "who approved that restart" with one row rather than two.
        The branch is reachable only because the mock now answers the stale
        cycle with a 409: the session here still HOLDS the cycle id (a second
        click that raced the first response's sync, which is the case the
        client's comment describes) while the server no longer does.
        """
        session = self.make_session(
            name="Stale click", ws_id=WS_ID, kind="coordinator",
            pending_approval_json=json.dumps(PENDING),
        )
        session.sync_from_server()
        # The server resolves the cycle while this chat still shows the prompt.
        self.approve_through_client(WS_ID, True, cycle_id="cycle-5934-1")

        payload = session.action_approve(True)

        self.assertFalse(session.has_pending_approval)
        self.assertEqual(payload["pending_approvals"], [])
        self.assertFalse(self.env["turnstone.audit.log"].search([
            ("session_id", "=", session.id), ("action", "=", "tool_approve"),
        ]), "an already-resolved click must not log a decision")

    def test_a_stale_click_does_not_resolve_a_live_cycle_by_accident(self):
        """The 409 is about the id named, not about the session having anything.

        If the stale branch fell back to "resolve whatever is pending" (which is
        what the no-id path does, deliberately), a click on an OLD prompt would
        silently approve a NEW one — a person consenting to a tool call they were
        never shown. The cycle named here is one this mock never held, and the
        live prompt must still be there afterwards.
        """
        answer = self.approve_through_client(WS_ID, True, cycle_id="cycle-other")
        self.assertTrue(answer.get("already_resolved"), answer)

        record = self.remote()
        self.assertEqual([c["cycle_id"] for c in record["pending_approval_details"]],
                         ["cycle-5934-1"],
                         "the live cycle must survive a click aimed at another one")
        self.assertEqual(record["state"], "attention")

    def test_a_seeded_thinking_coordinator_stops_reading_waiting_for_approval(self):
        """The shape ``scripts/dev-seed.py`` actually seeds, which found this.

        ``ws-dev-3`` is seeded as a **coordinator in ``thinking``** with a pending
        cycle — believable, because a coordinator's children are still out while
        it asks about the write it wants. A resolution rule that only moved
        ``attention`` therefore left the dev fixture reading "Waiting for approval
        to re-date 2 invoices" on a session with nothing left to approve, which is
        what a person clicking Approve in the dev stack would have seen.
        """
        self.mock.seed(
            kind="coordinator", ws_id="ws-dev-3-shape", state="thinking",
            activity="Waiting for approval to re-date 2 invoices",
            activity_state="attention",
            pending_approval_details=PENDING,
        )
        self.approve_through_client("ws-dev-3-shape", True,
                                    cycle_id="cycle-5934-1")

        record = self.remote("ws-dev-3-shape")
        self.assertEqual(record["state"], "idle",
                         "a resolved coordinator must stop claiming a turn it is not "
                         "running — the mock runs nothing")
        self.assertEqual(record["activity"], "")
        self.assertEqual(record["activity_state"], "")

    def test_a_second_prompt_keeps_the_session_waiting(self):
        """Two cycles, one decision: the session is still waiting for a person.

        The addon maps a non-empty pending list to ``attention``, so reporting an
        idle session here would be a contradiction the next sync silently
        corrects — and would take the *second* prompt off a screen that should
        still be showing it. Only the last decision ends the wait.
        """
        two = [dict(PENDING[0], cycle_id="cycle-5934-1"),
               dict(PENDING[0], cycle_id="cycle-5934-2")]
        self.seed_pending(ws_id="ws-two-cycles", pending=two)

        first = self.approve_through_client("ws-two-cycles", True,
                                            cycle_id="cycle-5934-1")
        self.assertEqual(first.get("cycle_id"), "cycle-5934-1")
        self.assertEqual(first.get("state"), "attention",
                         "one of two cycles resolved is not a finished wait")
        record = self.remote("ws-two-cycles")
        self.assertEqual([c["cycle_id"] for c in record["pending_approval_details"]],
                         ["cycle-5934-2"])

        second = self.approve_through_client("ws-two-cycles", False,
                                             cycle_id="cycle-5934-2")
        self.assertEqual(second.get("state"), "idle")
        self.assertEqual(self.remote("ws-two-cycles")["pending_approval_details"], [])

    def test_an_errored_session_keeps_its_error(self):
        """Answering a tool question does not repair a crashed session.

        Only ``attention``/``thinking`` are states a resolved approval moves off;
        turning an ``error`` session idle would say the failure went away because
        somebody clicked Deny.
        """
        self.mock.seed(kind="coordinator", ws_id="ws-errored", state="error",
                       pending_approval_details=PENDING)
        answer = self.approve_through_client("ws-errored", False)
        self.assertEqual(answer.get("state"), "error")
        self.assertEqual(self.remote("ws-errored")["pending_approval_details"], [],
                         "the decision still resolved; only the state is left alone")

    def test_a_closed_session_refuses_the_decision(self):
        """A closed workstream has no live cycle, and 409 is what the spec declares.

        404 would be wrong — the workstream is right there — and a 200 would say
        a decision was recorded on a session that is not running.
        """
        self.mock.seed(kind="coordinator", ws_id="ws-closed", state="closed",
                       pending_approval_details=PENDING)
        with self.assertRaises(TurnstoneConflict) as caught:
            self.approve_through_client("ws-closed", True)
        self.assertIn("closed", str(caught.exception))
        self.assertEqual(len(self.remote("ws-closed")["pending_approval_details"]), 1)

    def test_approving_a_session_with_nothing_pending_is_a_null_cycle(self):
        """No cycle named and none pending: 200 with ``cycle_id: null``.

        That is ``ApproveResponse``'s documented answer — *"Approval cycle that
        was resolved, or null when none was pending"* — so it is not an error.
        A 404 or a 409 here would be the mock inventing a failure the real
        server does not send, and a client written against it would show a toast
        for a decision that simply arrived late.
        """
        self.mock.seed(kind="coordinator", ws_id="ws-quiet", name="Quiet")
        answer = self.approve_through_client("ws-quiet", True)
        self.assertEqual(answer.get("status"), "ok", answer)
        self.assertIsNone(answer.get("cycle_id"),
                          "nothing was pending, so no cycle was resolved")
        self.assertIs(answer.get("resolved"), False)
        self.assertEqual(self.remote("ws-quiet")["state"], "idle",
                         "a no-op decision must not move a session that was idle")

    def test_a_cycle_that_is_not_pending_is_a_stale_cycle_id(self):
        """Naming a cycle that is not there is the 409, not a silent 200.

        The difference matters: ``already_resolved`` means "your click worked
        before", and a 200 for a cycle the mock never held would say the same
        thing about an id that was simply wrong — e.g. a prompt from another
        session, which the UI would then mark as resolved.
        """
        self.open_session()
        answer = self.approve_through_client(WS_ID, True, cycle_id="cycle-not-here")
        self.assertTrue(answer.get("already_resolved"), answer)

        record = self.remote()
        self.assertEqual(len(record["pending_approval_details"]), 1,
                         "a stale id must not resolve the live cycle by accident")
        self.assertEqual(record["state"], "attention")

    def test_an_unknown_workstream_is_a_404(self):
        """The path still behaves like every other per-session path."""
        with self.assertRaises(TurnstoneNotFound) as caught:
            self.approve_through_client("ws-not-there", True)
        self.assertIn("no such resource", str(caught.exception))


@tagged("post_install", "-at_install")
class TestApproveBodyIsRefusedWhenWrong(ApprovalCase):
    """The request shape is 1.8.3's, and a wrong one is refused rather than guessed."""

    def post(self, payload, ws_id=WS_ID, surface="/v1/api/workstreams"):
        """A raw POST, bypassing the client, so a bad body really is sent.

        ``TurnstoneClient.approve`` always sends a bool and never omits the field,
        so the 400 paths are unreachable through it — and they are exactly the
        paths a hand-written ``curl`` or a future caller would hit.
        """
        import urllib.error
        import urllib.request

        from .common import MOCK_BASE_URL, MOCK_TOKEN

        body = json.dumps(payload).encode()
        request = urllib.request.Request(
            "%s%s/%s/approve" % (MOCK_BASE_URL, surface, ws_id),
            data=body, method="POST",
            headers={"Authorization": "Bearer %s" % MOCK_TOKEN,
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}")

    def test_missing_approved_is_a_400(self):
        """``approved`` is required in both request schemas (1.8.3)."""
        self.open_session()
        status, body = self.post({})
        self.assertEqual(status, 400, body)
        self.assertIn("approved", body["error"])
        self.assertEqual(len(self.remote()["pending_approval_details"]), 1,
                         "a refused body must not resolve anything")

    def test_a_string_approved_is_a_400(self):
        """``"approved": "false"`` is a string, and reading it as true would deny
        the opposite of what was asked — the one mistake worth being strict about."""
        self.open_session()
        status, body = self.post({"approved": "false"})
        self.assertEqual(status, 400, body)
        self.assertIn("true or false", body["error"])

    def test_deny_through_the_route_surface_resolves_an_interactive_session(self):
        """The proxy twin is the same handler, and it must not have been missed.

        ``both_surfaces`` declares the path twice so an interactive session's
        approval goes through the route proxy; a mock that implemented only the
        console path would answer 404 for every interactive session, which is
        every session the addon starts.
        """
        self.mock.seed(kind="interactive", ws_id="ws-route-approval",
                       pending_approval_details=PENDING)
        status, body = self.post(
            {"approved": False}, ws_id="ws-route-approval",
            surface="/v1/api/route/workstreams",
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["cycle_id"], "cycle-5934-1")
        self.assertEqual(self.remote("ws-route-approval")["state"], "idle")


@tagged("post_install", "-at_install")
class TestApproveIsNoLongerAStub(ApprovalCase):
    """The route table says so, from the running process.

    A test asserting the handler works could still pass if the route table kept
    a second, shadowing entry — and README.md's own count of implemented paths
    would be wrong. Read from ``/admin/mock/routes``, which is what a person
    debugging this harness is told to check.
    """

    def test_the_approve_routes_report_implemented(self):
        """Also proves no stub entry shadows them, and that stubs still exist.

        The second half matters: if `reserved()` had stopped marking anything as a
        stub (an accidentally dropped `is_stub`), this table would report every
        path as working and this check would pass for the wrong reason. Some
        paths really are still unimplemented (`cancel`, `retry`, `close`), so a
        table with no stubs at all is a bug in the reporting, not progress.
        """
        table = self.mock.routes()
        routes = [r for r in table["routes"] if r["path"].endswith("/approve")]
        self.assertEqual(len(routes), 2, routes)
        for route in routes:
            self.assertTrue(route["implemented"],
                            "%s is still a stub: %r" % (route["path"], route))
            self.assertIsNone(route["owner"],
                              "an implemented path must not still name an owner")
        self.assertTrue(
            [r for r in table["routes"] if not r["implemented"]],
            "every declared path reports itself implemented, so `implemented` is "
            "no longer measuring anything: %r" % (table,),
        )
