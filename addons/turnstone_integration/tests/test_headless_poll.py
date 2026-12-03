"""A `done` run's session is polled, so a headless approval reaches Odoo.

WHY THIS FILE EXISTS

`turnstone_automation_run.py:46` used to say, in as many words, *"This module
does not poll headless sessions"*. That sentence was the defect (decision 005,
OTI-5976): `has_pending_approval` is written by
`turnstone.session.sync_from_server()`, and nothing called that for a session a
person had never opened. So an automation that hit a tool approval sat in
`approve_tools` forever, the Odoo row still said `thinking`, and nobody could
see it — the run history looked perfectly healthy because the *launch* had
succeeded, which it had.

These cases are the ticket's acceptance criteria, stated against the mock
Turnstone server rather than against the code's own bookkeeping:

1. **A `done` run's pending approval is recorded without opening its chat.** The
   mock holds a session parked on an approval; the poll runs; Odoo's session row
   has `has_pending_approval` and the payload, and the run is still `done`.
2. **GET only, no runs created, bounded, one lock per session.** Asserted on the
   mock's request log — the only place "we did not POST" is a fact rather than a
   reading of our own source — and on the batch's own ceiling and rotation.
3. **A healed 404 keeps the transcript.** The mock cannot script a transient
   404, so the socket is replaced for one attempt (exactly what
   `test_retry_on_transient_404` does): the poll must reach nothing but `GET`,
   the client's bounded retry must heal it, and the stored turns must still be
   there afterwards. A real 404 still records gone and still clears.

WHAT THIS FILE DELIBERATELY DOES NOT TEST

Concurrency. A `TransactionCase` hands out cursors over one connection behind a
re-entrant lock, so two "concurrent" pollers never overlap and a test written
that way passes whatever the code does (the same reason `test_automation_worker`
sends its concurrency case to `scripts/check-concurrency.py`). What IS tested is
each wall the claim is built from, in isolation: the lock is re-entrant within a
transaction (so a nested caller is not refused), and the post-lock re-read is
what refuses a session that moved between the search and the claim.
"""

import io
import json
import urllib.error
from unittest.mock import patch

from odoo.tests import tagged

from odoo.addons.turnstone_integration.models.turnstone_automation_run import (
    DRAIN_CRON_XMLID,
    DRAIN_LOCK_NAMESPACE,
    POLL_BATCH_SIZE,
    POLL_CRON_XMLID,
    POLL_LOCK_NAMESPACE,
)
from odoo.addons.turnstone_integration.models.turnstone_client import TurnstoneClient, TurnstoneError

from .common import TurnstoneTransactionCase

RUN = "turnstone.automation.run"
SESSION = "turnstone.session"

#: The workstream the approval is planted on. Pinned so the assertions can name
#: it; the mock's own `ws_id` generator skips pinned ids.
WS_ID = "ws-headless-poll-1"

#: The nested pending-approval cycle 1.8.3 sends, reduced to one tool call: the
#: envelope carries `cycle_id`, the call lives under `items[]`, and
#: `_detail_vals` is what turns a non-empty list into `attention`.
PENDING = [
    {
        "cycle_id": "cycle-5976-1",
        "call_id": "call-5976-9",
        "judge_pending": False,
        "items": [
            {
                "call_id": "call-5976-9",
                "header": "Approval required",
                "preview": "odoo_write(model='res.partner', ids=[7], "
                           "values={'name': 'Acme'})",
                "func_name": "mcp__odoo__odoo_write",
                "approval_label": "Rename a partner",
                "needs_approval": True,
                "heuristic_verdict": "ask",
            }
        ],
    },
]


class ScriptedOnce:
    """`urllib.request.urlopen`, failing the first N detail reads, then passing through.

    The mock server has no fault injection (its README reserves failure modes
    for OTI-5740), and the one shape this ticket must prove is *not* a mock
    behaviour anyway: a detail read that 404s once and then answers. So the
    socket is replaced for that many calls to `/cluster/ws/.../detail` and
    passed through for everything else — the mock's own control plane in the
    fixture included.

    The 404 is an `HTTPError`, which is what `urlopen` raises for a status and
    what `TurnstoneClient._request_once` classifies into `TurnstoneNotFound`; a
    stub of the client instead would prove a mock agreed with itself.

    `real` is the `urlopen` that was in force **before** this patch — the
    fixture's mock-only pin — captured by the caller. It must be captured then,
    not looked up at call time: at call time the module attribute is this
    object, and digging it out again would recurse into itself. It is the pin
    rather than the stdlib function, so a case that started talking to a real
    host would still fail loudly.

    Every request is recorded, whoever it was for, so a case can assert on
    methods as well as on outcomes.
    """

    def __init__(self, real, fail_first=1, status=404):
        self.real = real
        self.fail_first = fail_first
        self.status = status
        self.detail_attempts = 0
        self.requests = []

    def __call__(self, request, *args, **kwargs):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        self.requests.append(request)
        if "/cluster/ws/" in url and url.split("?")[0].endswith("/detail"):
            self.detail_attempts += 1
            if self.detail_attempts <= self.fail_first:
                raise urllib.error.HTTPError(
                    url, self.status, "Not Found", {}, io.BytesIO(
                        b'{"error": "workstream not found"}')
                )
        return self.real(request, *args, **kwargs)

    def methods(self):
        return [r.get_method() for r in self.requests]


def _mock_requests(mock, path_prefix=None, method=None):
    """The mock's own request log: what actually reached the server."""
    return mock.request_log(path_prefix=path_prefix, method=method, limit=500)


@tagged("post_install", "-at_install")
class HeadlessPollCase(TurnstoneTransactionCase):
    """Fixtures: a rule, a `done` run with a session, and a chat nobody opens."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company

    def setUp(self):
        super().setUp()
        self.rule = self._rule()

    # -- fixtures ----------------------------------------------------------

    def _rule(self, **vals):
        defaults = {
            "name": "Headless poll rule",
            "company_id": self.company.id,
            "agent_id": self.agent.id,
            # `manual` on purpose: a live trigger would have an adapter queue
            # runs from the fixture's own writes, and these cases are about the
            # poll, not about the adapter.
            "trigger_type": "manual",
            "target_model_id": self.env["ir.model"]._get("res.partner").id,
            "prompt_template": "Look at {{ name }}.",
            "run_as": "fixed_user",
            "run_as_user_id": self.user.id,
        }
        defaults.update(vals)
        return self.env["turnstone.automation"].create(defaults)

    def _done_run(self, session=None, key="event:1", rule=None):
        """A `done` run naming `session`, created the way the launch creates it.

        The state is driven through the model's own transitions rather than
        written: a run that claimed `done` on insert is refused by `create()`,
        and a test that worked around that would be testing a row the system
        cannot produce.
        """
        run = self.env[RUN].sudo().create({
            "automation_id": (rule or self.rule).id,
            "idempotency_key": key,
            "trigger_res_model": "res.partner",
            "trigger_res_id": 1,
        })
        run._mark_running()
        run._mark_done(session)
        return run

    def _session(self, ws_id=WS_ID, user=None, **vals):
        """An Odoo session mirroring a workstream, owned by `user`."""
        values = {
            "name": "Headless session",
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "ws_id": ws_id,
            "state": "thinking",
        }
        values.update(vals)
        return self.make_session(user=user or self.user, **values)

    def _seed_pending(self, ws_id=WS_ID, pending=None, messages=None):
        """Plant a workstream parked on a tool approval, with a transcript.

        Through the mock's control plane — so the poll's read is a real HTTP
        `GET` answered from the mock's own state, not a dict a fixture invented.
        """
        return self.mock.seed(
            kind="interactive",
            ws_id=ws_id,
            name="Q4 partner cleanup",
            activity="Waiting for approval to rename a partner",
            activity_state="attention",
            pending_approval_details=PENDING if pending is None else pending,
            messages=messages or [
                {"role": "user", "content": "Rename Acme to Acme Holdings."},
                {"role": "assistant", "content": "I need your approval to write."},
            ],
        )

    # -- assertions used by more than one case -----------------------------

    def assert_mirrored_pending(self, session):
        """The approval is ON the Odoo row, with its payload and state."""
        self.assertTrue(
            session.has_pending_approval,
            "the poll did not record the pending approval on session %s; a "
            "headless run parked on a tool call is the whole defect" % session.id,
        )
        payload = json.loads(session.pending_approval_json or "[]")
        self.assertEqual(
            [cycle.get("cycle_id") for cycle in payload],
            ["cycle-5976-1"],
            "the payload stored is not the one the server sent",
        )
        self.assertEqual(
            session.state, "attention",
            "a session holding a pending approval reads as waiting for a person",
        )

    def bodies(self, session):
        """The mirrored transcript, as the chat would render it."""
        return [m.body for m in session.sudo().message_ids.sorted("sequence")]


class TestHeadlessPoll(HeadlessPollCase):
    """The four criteria, in the order the ticket states them.

    One class rather than four, because the test filter `--test-tags
    /turnstone_integration:TestHeadlessPoll` matches a class name exactly: a
    second class would be invisible to the command the ticket prescribes. The
    section comments below are the criteria boundaries.
    """

    def test_a_done_runs_pending_approval_reaches_odoo(self):
        """The case the ticket is named for, end to end through HTTP.

        Nothing in this test opens a chat: no controller, no `action_open_chat`,
        no user-facing read. The only thing that touches the session is
        `_poll_launched_sessions()`, which is what the cron calls.
        """
        self._seed_pending()
        session = self._session()
        run = self._done_run(session)

        self.assertFalse(
            session.has_pending_approval,
            "the fixture already looks approved-for; the poll would prove nothing",
        )

        polled = self.env[RUN]._poll_launched_sessions()

        self.assertEqual(polled.ids, run.ids, "the poll read the wrong runs")
        self.assert_mirrored_pending(session)
        self.assertEqual(
            run.state, "done",
            "the poll must not move a run: `done` is about the launch, and the "
            "approval is the session's own state",
        )
        self.assertEqual(
            self.bodies(session),
            ["Rename Acme to Acme Holdings.", "I need your approval to write."],
            "the poll should have mirrored the transcript too",
        )

    def test_the_session_still_belongs_to_its_owner(self):
        """The write keeps the session's own `user_id` — `sudo()` is not a move.

        The cron runs as `base.user_root`, so the read is `sudo()`. If that
        privilege leaked into `user_id`, the session would silently become
        root's and leave its owner's work list — the "do not widen who can see
        the session" rule, asserted where it would break.
        """
        self._seed_pending()
        session = self._session()
        self._done_run(session)

        self.env[RUN]._poll_launched_sessions()
        session.invalidate_recordset()

        self.assertEqual(session.user_id, self.user)
        self.assertNotEqual(session.user_id, self.env.ref("base.user_root"))

    def test_an_ordinary_user_still_cannot_read_someone_elses_polled_session(self):
        """And the poll grants no visibility it did not have.

        The row rule is unchanged by this ticket; the case is here because
        "sudo() in a cron" is exactly how a record rule gets quietly bypassed
        for everyone afterwards.
        """
        self._seed_pending()
        session = self._session()
        self._done_run(session)
        self.env[RUN]._poll_launched_sessions()

        with self.assertRaises(Exception):
            self.as_user(self.outsider)[SESSION].search(
                [("id", "=", session.id)]
            ).read(["name"])

        visible = self.as_user(self.user)[SESSION].search([("id", "=", session.id)])
        self.assertEqual(visible.ids, [session.id], "the owner lost their session")

    # -- criterion 2: GET only, no runs created, bounded, one lock per session.

    def test_the_poll_only_ever_sends_get(self):
        """Asserted on the mock's request log, not on our own source.

        A `POST` here would be an approve, a cancel or a send made on a
        person's behalf — the one thing a detection cron must never do. The log
        is the server's own account of what reached it, so it cannot be fooled
        by a code path that builds a request and drops it.
        """
        self._seed_pending()
        session = self._session()
        self._done_run(session)

        self.env[RUN]._poll_launched_sessions()

        # Only Turnstone's own surface counts: the fixture's control-plane reads
        # (`/v1/api/admin/mock/...`) are this test's own instrumentation, and
        # including them would let a poll that sent nothing look busy.
        new = [
            row for row in _mock_requests(self.mock)
            if not row["path"].startswith("/v1/api/admin/mock/")
        ]
        self.assertTrue(new, "the poll made no request to Turnstone at all")
        self.assertEqual(
            {row["method"] for row in new}, {"GET"},
            "the poll must be GET-only; it sent: %r"
            % [(row["method"], row["path"]) for row in new],
        )
        self.assertTrue(
            any("/cluster/ws/%s/detail" % WS_ID in row["path"] for row in new),
            "the poll did not read the session's detail: %r"
            % [row["path"] for row in new],
        )

    def test_the_poll_creates_and_moves_no_run(self):
        """No run may appear, and a `done` run must stay `done`."""
        self._seed_pending()
        session = self._session()
        run = self._done_run(session)
        runs = self.env[RUN].sudo()

        before = runs.search([])
        self.env[RUN]._poll_launched_sessions()

        self.assertEqual(
            runs.search([]).ids, before.ids,
            "the poll created or deleted a run; it reads launches, it does not "
            "make them",
        )
        self.assertEqual(run.state, "done")

    def test_only_done_runs_are_polled(self):
        """`queued` belongs to the drain, and the two crons must not collide.

        A second session is planted for a run that never launched: polling it
        would be the drain's job (and it does not exist there yet), so it must
        be left alone. The `done` run's session is read, and only that one.
        """
        self._seed_pending(ws_id=WS_ID)
        done_session = self._session(ws_id=WS_ID)
        self._done_run(done_session, key="event:done")

        self._seed_pending(ws_id="ws-headless-queued")
        queued_session = self._session(ws_id="ws-headless-queued", state="idle")
        self.env[RUN].sudo().create({
            "automation_id": self.rule.id,
            "idempotency_key": "event:queued",
            "trigger_res_model": "res.partner",
            "trigger_res_id": 1,
            "session_id": queued_session.id,
        })

        polled = self.env[RUN]._poll_launched_sessions()

        self.assertEqual(len(polled), 1)
        self.assertEqual(polled.session_id, done_session)
        self.assertFalse(
            queued_session.has_pending_approval,
            "the poll read a queued run's session; the drain owns that row",
        )

    def test_closed_and_remote_gone_sessions_are_skipped(self):
        """The two answers the ticket names: finished, and already lost."""
        self._seed_pending(ws_id="ws-closed")
        closed = self._session(ws_id="ws-closed", state="closed")

        self._seed_pending(ws_id="ws-gone")
        gone = self._session(ws_id="ws-gone", state="error", remote_gone=True)

        self._seed_pending(ws_id="ws-live")
        live = self._session(ws_id="ws-live")

        self._done_run(closed, key="event:closed")
        self._done_run(gone, key="event:gone")
        self._done_run(live, key="event:live")

        polled = self.env[RUN]._poll_launched_sessions()

        self.assertEqual(polled.session_id, live, "only the live session is work")
        self.assert_mirrored_pending(live)
        self.assertFalse(closed.has_pending_approval)
        self.assertFalse(gone.has_pending_approval)

    def test_an_error_session_is_still_polled(self):
        """`error` is a failed TURN, not a closed question — so it is read.

        Deliberately separate from the closed/gone case above, and deliberately
        WITHOUT `remote_gone`: a session that only ever appears in these tests
        alongside `remote_gone=True` cannot tell the two rules apart, and adding
        `error` to `POLL_SKIP_STATES` would still pass. Turnstone reports a
        failed turn as `error` too, a turn can be retried, and the poll is how a
        recovered session's approval reaches Odoo — so skipping it would blind
        the poll to exactly the run that needs a person.
        """
        self._seed_pending(ws_id="ws-errored")
        errored = self._session(ws_id="ws-errored", state="error")
        self._done_run(errored, key="event:errored")

        self.assertFalse(errored.remote_gone, "the fixture already reads as gone")

        polled = self.env[RUN]._poll_launched_sessions()

        self.assertEqual(
            polled.session_id, errored,
            "an `error` session was skipped; a failed turn that recovers is "
            "exactly what this poll exists to notice",
        )
        self.assert_mirrored_pending(errored)

    def test_the_batch_is_bounded_and_rotates(self):
        """A ceiling, and a rotation: newest-first would starve the backlog.

        `POLL_BATCH_SIZE` sessions are read per tick, and the ones read are the
        ones that have waited longest — so a deployment with more live sessions
        than the batch still reaches all of them, in turn, instead of polling
        the same newest ones forever.
        """
        limit = 2
        self.assertGreater(POLL_BATCH_SIZE, limit, "the fixture's limit is sane")

        for n in range(3):
            self._seed_pending(ws_id="ws-batch-%d" % n)
            session = self._session(ws_id="ws-batch-%d" % n, state="idle")
            # A sync stamps `last_activity`, so the fixture sets it explicitly:
            # the point is which sessions the batch picks, not when the test
            # happened to create them.
            session.sudo().write({"last_activity": "2026-12-01 0%d:00:00" % n})
            self._done_run(session, key="event:batch:%d" % n)

        first = self.env[RUN]._poll_launched_sessions(limit=limit)
        self.assertEqual(
            len(first), limit,
            "the poll read %s sessions for a limit of %s" % (len(first), limit),
        )
        self.assertEqual(
            [s.ws_id for s in first.session_id],
            ["ws-batch-0", "ws-batch-1"],
            "the batch did not take the sessions that waited longest",
        )

        second = self.env[RUN]._poll_launched_sessions(limit=limit)
        self.assertEqual(
            second.session_id[0].ws_id, "ws-batch-2",
            "the next tick did not reach the session the first one left behind: "
            "it read %r instead" % [s.ws_id for s in second.session_id],
        )
        self.assertEqual(len(second), limit, "the second tick is bounded too")

    def test_a_limit_of_zero_reads_nothing(self):
        """`0` is a disabled tick, not an unbounded one."""
        self._seed_pending()
        session = self._session()
        self._done_run(session)

        self.assertFalse(self.env[RUN]._poll_launched_sessions(limit=0))
        self.assertFalse(session.has_pending_approval)

    # -- the lock ----------------------------------------------------------

    def test_the_lock_is_reentrant_within_one_transaction(self):
        """A nested caller is not refused by its own lock.

        `pg_try_advisory_xact_lock` is re-entrant per transaction, which is what
        lets the claim be called from a caller that already holds it (a test, a
        retry, a future second caller) without a self-deadlock. The namespace is
        this module's own, so a session id and a run id can never be the same
        lock.
        """
        session = self._session()
        claim = self.env[RUN]._claim_session_for_poll

        self.assertTrue(claim(session), "the first claim was refused")
        self.assertTrue(claim(session), "a nested claim must not refuse itself")
        self.assertNotEqual(
            POLL_LOCK_NAMESPACE, DRAIN_LOCK_NAMESPACE,
            "the poll must not share the drain's lock namespace",
        )

    def test_the_post_lock_re_read_refuses_a_session_that_moved(self):
        """Wall 2: the lock says the row is ours, not what state it is in.

        The status is applied by a second writer the way a concurrent sync
        would — a 404 landing while this transaction waited — and the claim,
        holding the lock, still refuses, because only the database's answer
        decides whether the read is still wanted.
        """
        self._seed_pending()
        session = self._session()
        self._done_run(session)

        # What `_record_remote_gone()` leaves behind: the same row, marked gone.
        session.sudo().write({"remote_gone": True, "state": "error"})

        self.assertFalse(
            self.env[RUN]._claim_session_for_poll(session),
            "the claim polled a session already recorded gone",
        )

    # -- criterion 3: a healed 404 keeps the transcript; a real one still clears.

    def _patch_detail(self, fail_first, status=404):
        """Replace the socket for the next `fail_first` detail reads.

        The value of `urllib.request.urlopen` at this instant is the fixture's
        mock-only pin (the class patcher installed it), so that is what the
        transport passes everything else to — the pin stays in force for every
        call this case makes.
        """
        transport = ScriptedOnce(
            real=urllib.request.urlopen, fail_first=fail_first, status=status,
        )
        return transport, patch("urllib.request.urlopen", transport)

    def test_a_404_that_heals_keeps_the_headless_transcript(self):
        """The shape OTI-5729 reports: one blip, then the real answer.

        Through the poll, not through a direct sync, because the poll is what
        will be running unattended: a cron that cleared a headless transcript on
        one proxy miss would destroy the only copy of a conversation nobody had
        opened yet.
        """
        self._seed_pending()
        session = self._session()
        self._done_run(session)

        transport, patched = self._patch_detail(fail_first=1)
        with patched:
            self.env[RUN]._poll_launched_sessions()

        self.assertEqual(
            transport.detail_attempts, 2,
            "the client did not retry the 404 exactly once: %s attempts"
            % transport.detail_attempts,
        )
        self.assert_mirrored_pending(session)
        self.assertFalse(session.remote_gone, "a healed 404 recorded the session gone")
        self.assertEqual(
            self.bodies(session),
            ["Rename Acme to Acme Holdings.", "I need your approval to write."],
            "the transcript was lost on a 404 the client healed",
        )
        self.assertIn(
            "GET", {r.get_method() for r in transport.requests},
            "the retried attempt was not a GET",
        )

    def test_a_real_404_still_records_gone_and_clears(self):
        """And the other half: when every attempt answers 404, the loss is real.

        The transcript is cleared, because the workstream is genuinely gone and
        keeping a header that describes it would be a claim about a conversation
        the server no longer has. `remote_gone` is the reason attached.
        """
        self._seed_pending()
        session = self._session()
        self._done_run(session)
        self.assertTrue(self.bodies(session) == [], "the fixture started mirrored")

        transport, patched = self._patch_detail(fail_first=99)
        with patched:
            self.env[RUN]._poll_launched_sessions()

        self.assertTrue(session.remote_gone, "a real 404 was not recorded")
        self.assertTrue(
            session.sync_note, "the loss was recorded without a reason"
        )
        self.assertEqual(
            transport.detail_attempts, 3,
            "the client's bound is 3 attempts; it made %s"
            % transport.detail_attempts,
        )
        self.assertEqual(
            self.bodies(session), [], "a real 404 must clear the transcript"
        )

    def test_a_turnstone_error_on_one_session_does_not_stop_the_batch(self):
        """One unreachable server, one dead session, and the rest still read.

        `_poll_one` swallows `TurnstoneError` deliberately: if it did not, the
        first broken session would silence the whole poll, which is the same
        class of bug as the one this ticket fixes (a failure that is invisible
        because it happens quietly, on a timer).
        """
        self._seed_pending(ws_id="ws-throws")
        throws = self._session(ws_id="ws-throws")

        self._seed_pending(ws_id="ws-fine")
        fine = self._session(ws_id="ws-fine")

        self._done_run(throws, key="event:throws")
        self._done_run(fine, key="event:fine")

        original = type(self.env[SESSION]).sync_from_server

        def flaky(records, *args, **kwargs):
            if records.id == throws.id:
                raise TurnstoneError("scripted: the connection refused")
            return original(records, *args, **kwargs)

        with patch.object(type(self.env[SESSION]), "sync_from_server", flaky):
            polled = self.env[RUN]._poll_launched_sessions()

        self.assertEqual(
            [run.session_id for run in polled], [throws, fine],
            "both runs should be reported as read (one of them failed, which is "
            "a logged outcome, not a skipped one)",
        )
        self.assert_mirrored_pending(fine)
        self.assertFalse(
            throws.has_pending_approval,
            "the failure wrote something to the session it could not read",
        )



    # The record itself: a cron that exists, on five minutes, as root.

    def test_the_poll_cron_exists_and_calls_the_poll(self):
        cron = self.env.ref(POLL_CRON_XMLID, raise_if_not_found=False)
        self.assertTrue(cron, "the poll cron was never created")
        self.assertEqual(
            cron.model_id.model, RUN,
            "the cron's model must be the run model `model` is bound to",
        )
        self.assertIn("_poll_launched_sessions", cron.code)
        self.assertEqual((cron.interval_number, cron.interval_type),
                         (5, "minutes"))
        self.assertEqual(cron.user_id, self.env.ref("base.user_root"))
        self.assertTrue(cron.active, "a shipped-but-inactive cron detects nothing")

    def test_it_does_not_collide_with_the_drain_cron(self):
        """Two crons, one run table, disjoint work — and different triggers."""
        drain = self.env.ref(DRAIN_CRON_XMLID)
        poll = self.env.ref(POLL_CRON_XMLID)
        self.assertNotEqual(drain.id, poll.id)
        self.assertIn("_drain_queue", drain.code)
        self.assertNotIn("_drain_queue", poll.code)
        self.assertNotIn("_poll_launched_sessions", drain.code)
