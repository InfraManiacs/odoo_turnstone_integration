"""Remove takes back the waiting message — and nothing else.

The owner's ask, verbatim from the ticket: *"ONE thing: let a user drop their
queued message without stopping the turn."*

The pieces existed separately before this ticket and none of them were joined
up: `_as_dict()` carried `queued_msg_id` (OTI-5948), `TurnstoneClient.cancel_queued`
sent a body, and `action_cancel_queued` existed — with a route nothing called.
What was missing was the wire between the browser and that route, and the one
distinction that makes the feature safe to click:

1. **The real `msg_id` travels.** 1.8.3's `DequeueRequest` requires it, and it
   is the only thing that says WHICH message to drop. Asserted from the mock's
   own request log, because a test that reads the argument a method was called
   with proves the method was called and nothing about what went on the wire —
   which is exactly the class of bug OTI-5947 §2.4 found (`{}` against a spec
   that requires `msg_id`, hidden by a 501 stub).
2. **`removed` clears it; `not_found` is explained.** Both are 200s and both
   mean the message will not be sent, but only the first means "you took it
   back". The second means the running turn already took it — a real race, and
   the message is on its way, so it must be said plainly rather than raised as
   an error over a click that did nothing wrong.
3. **The running turn is untouched.** No `POST .../cancel`, state still
   `thinking`, transcript unchanged. Remove is not a second Stop, and the way to
   prove it is that Stop's own request never appears.
4. **A stale click does not act on a message it was not drawn for.** The queue
   can move between the poll that drew the control and the click; sending the
   old id would answer `not_found` about a different message and clear the flag
   over one still held.

The rendered behaviour — that the control is ON the queued row and that clicking
it empties the row while the spinner keeps running — was checked in a browser
against the mock's queue arm (`scripts/check-queued-remove-browser.mjs`).
"""

import json
import os
import re

from unittest.mock import patch

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from .common import TurnstoneTransactionCase

#: Pinned so an assertion can name it.
WS_ID = "ws-queued-remove"

#: Two rows, so "the transcript did not change" is measurable.
SEEDED = [
    {"role": "user", "content": "Reconcile October."},
    {"role": "assistant", "content": "Working on it."},
]

CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_JS = "static/src/js/turnstone_chat.js"


def _read(relative_path):
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


@tagged("post_install", "-at_install")
class QueuedRemoveCase(TurnstoneTransactionCase):
    """A session that is WORKING with a message waiting behind the turn.

    ``state: "thinking"`` is load-bearing: a queue only exists behind an
    in-flight turn, so an ``idle`` fixture would let every "the turn kept
    running" assertion pass over a turn that never existed.
    """

    def seed(self, ws_id=WS_ID, kind="interactive", **fields):
        values = {
            "kind": kind,
            "ws_id": ws_id,
            "name": "Queued remove fixture",
            "state": "thinking",
            "activity": "Reading invoice lines",
            "activity_state": "thinking",
            "messages": list(SEEDED),
            "meta": {"force_queued": True},
        }
        values.update(fields)
        return self.mock.seed(**values)

    def open_session(self, ws_id=WS_ID, kind="interactive"):
        session = self.make_session(name="Queued remove", ws_id=ws_id, kind=kind)
        session.sync_from_server()
        return session

    def armed_session(self, body="never mind"):
        """The arrangement every case here starts from: a message *is* waiting."""
        self.seed()
        session = self.open_session()
        session.action_send(body)
        self.assertTrue(session.has_queued_message, "the fixture queued nothing")
        self.assertTrue(session.queued_msg_id, "the fixture queued without an id")
        return session

    def remote(self, ws_id=WS_ID):
        rows = {row["id"]: row for row in self.mock.workstreams()}
        self.assertIn(ws_id, rows, "the workstream is gone from the mock")
        return rows[ws_id]

    def transcript(self, ws_id=WS_ID):
        return [row.get("content") for row in self.remote(ws_id)["messages"]]

    def outbound(self, method=None, suffix=None):
        """What the addon actually put on the wire, newest last."""
        calls = self.mock.request_log(method=method, limit=200)
        if suffix:
            calls = [c for c in calls if c["path"].endswith(suffix)]
        return calls

    def deletes(self):
        return self.outbound(method="DELETE", suffix="/send")


@tagged("post_install", "-at_install")
class TestTheRealMsgIdTravels(QueuedRemoveCase):
    """Criterion 2: the request carries the id `DequeueRequest` requires."""

    def test_the_body_carries_the_id_the_send_answered_with(self):
        """Read off the wire, not off the call.

        `_as_dict()` has carried `queued_msg_id` since OTI-5948, so an assertion
        that the model HAD an id would pass against the broken client this
        ticket exists to fix. The mock's request log is what Odoo actually sent.
        """
        session = self.armed_session()
        wanted = session.queued_msg_id

        session.action_cancel_queued(msg_id=wanted)

        calls = self.deletes()
        self.assertEqual(len(calls), 1, [c["path"] for c in calls])
        self.assertEqual(calls[0]["status"], 200, calls[0])
        body = json.loads(calls[0]["body"])
        self.assertEqual(
            body.get("msg_id"), wanted,
            "DELETE .../send must name the message; an empty body is what the "
            "real API refuses with 400 (OTI-5947 §2.4)",
        )

    def test_the_id_the_browser_drew_the_control_for_is_the_one_used(self):
        """The route parameter, end to end through the model.

        The browser sends back the id it received, so a queue that moved on
        between the poll and the click is detected rather than guessed at.
        """
        session = self.armed_session()
        wanted = session.queued_msg_id

        result = session.action_cancel_queued(msg_id=wanted)

        self.assertEqual(json.loads(self.deletes()[0]["body"])["msg_id"], wanted)
        self.assertEqual(result["queue"], "removed", result)


@tagged("post_install", "-at_install")
class TestRemovedClearsIt(QueuedRemoveCase):
    """Criterion 3, first half: `removed` takes the indicator down."""

    def test_removed_clears_the_flag_and_the_id(self):
        session = self.armed_session()

        result = session.action_cancel_queued()

        self.assertEqual(result["queue"], "removed", result)
        self.assertFalse(session.has_queued_message,
                         "the message is gone and the row is still on screen")
        self.assertFalse(session.queued_msg_id)
        self.assertEqual(self.remote()["queue"], [],
                         "the message is still held on the server")

    def test_the_payload_the_browser_gets_says_it_is_gone(self):
        """The refreshed session IS the answer; a stale payload would redraw it."""
        session = self.armed_session()

        payload = session.action_cancel_queued()["session"]

        self.assertFalse(payload["has_queued_message"])
        self.assertIsNone(payload["queued_msg_id"])


@tagged("post_install", "-at_install")
class TestNotFoundIsExplained(QueuedRemoveCase):
    """Criterion 3, second half: the race, worded as a race."""

    def test_a_message_the_turn_already_took_answers_not_found(self):
        """The real race: dispatched between the last poll and the click.

        Reproduced the way it happens: the queue empties underneath Odoo, while
        the turn keeps running. Remove then names an id the queue no longer has,
        and the honest answer is `not_found` — not an error, and not silence.
        """
        session = self.armed_session()
        # Out of band, as the server's own dispatch would: the addon's client,
        # so the request is shaped exactly as a real one.
        self.connection._client().cancel_queued(WS_ID, session.queued_msg_id)
        self.assertEqual(self.remote()["queue"], [], "the fixture still holds it")
        self.assertTrue(session.has_queued_message,
                        "Odoo has not been told yet — that is the race")

        result = session.action_cancel_queued()

        self.assertEqual(
            result["queue"], "not_found",
            "the browser has to be told WHICH answer this was: `removed` means "
            "'you took it back', `not_found` means 'it had already gone', and "
            "only one of those is true here",
        )
        self.assertFalse(result["session"]["has_queued_message"],
                         "either answer means the message will not be sent")

    def test_not_found_is_not_an_error(self):
        """No raise: a click that raced the dispatch did nothing wrong.

        An error toast here would read as "your click failed" while the person's
        text was, in fact, being delivered.
        """
        session = self.armed_session()
        self.connection._client().cancel_queued(WS_ID, session.queued_msg_id)

        result = session.action_cancel_queued()  # must not raise

        self.assertEqual(result["queue"], "not_found")

    def test_a_stale_click_does_not_touch_a_different_message(self):
        """A queue that moved on is refreshed, never acted on with an old id.

        Sending the stale id would answer `not_found` about a message that is
        not the one on screen — and clearing on that would hide a message the
        server is still holding.
        """
        session = self.armed_session()
        current = session.queued_msg_id

        result = session.action_cancel_queued(msg_id="msg-from-an-earlier-poll")

        self.assertEqual(result["queue"], "stale", result)
        self.assertEqual(self.deletes(), [],
                         "a stale id must not be sent at all")
        self.assertTrue(
            self.env["turnstone.session"].browse(session.id).has_queued_message,
            "clearing on a stale click would hide the message still waiting",
        )
        self.assertEqual([e["msg_id"] for e in self.remote()["queue"]], [current])


@tagged("post_install", "-at_install")
class TestTheClearSurvivesThePoll(QueuedRemoveCase):
    """The defect a browser run found, pinned so it cannot come back.

    The chat polls every ~2 s, and a poll writes the session's header
    (`last_activity`) on every tick. `action_cancel_queued` makes a network
    round trip and then writes; at Odoo's REPEATABLE READ, a poll committing in
    that window made the write raise `SerializationFailure`, `_no_replay`
    swallowed it — correctly, the DELETE had already happened — and the message
    the user had just retracted stayed on screen until the turn ended.

    Measured before the fix: with the poll running, the clear lost that race on
    every attempt. The fix is that the session's write lock is taken BEFORE the
    round trip. This case proves the ordering ("before", not "with") because
    the ordering is the whole fix: a lock taken afterwards would already be too
    late, the snapshot having been fixed at the transaction's first statement.
    """

    def _holds_the_session_lock(self, session):
        """Does THIS transaction hold the session's advisory lock right now?

        Asked of Postgres rather than of the code: `pg_locks` is the only
        witness that says what a backend actually holds, and re-taking a
        transaction-scoped advisory lock succeeds whether or not it was already
        held, so a second `pg_try_…` call cannot tell the two apart.
        """
        self.env.cr.execute(
            """
            SELECT count(*) FROM pg_locks
             WHERE locktype = 'advisory'
               AND pid = pg_backend_pid()
               AND granted
               AND classid = %s
               AND objid = %s
            """,
            (0x54534E53, session.id),
        )
        return self.env.cr.fetchone()[0] > 0

    def test_the_write_lock_is_taken_before_the_remote_call(self):
        """The ordering IS the fix, so it is asserted at the moment it matters.

        A lock taken after the round trip is already too late: a REPEATABLE
        READ snapshot is fixed at the transaction's first statement, so a poll
        committing during the DELETE still makes the later clear conflict.
        Asserted inside a stand-in for the round trip, because that is the only
        point at which "before" and "after" differ.
        """
        session = self.armed_session()
        client = session.connection_id._client()
        held_during_the_call = []

        original = type(client).cancel_queued

        def watching_cancel_queued(*args, **kwargs):
            held_during_the_call.append(self._holds_the_session_lock(session))
            return original(*args, **kwargs)

        with patch.object(type(client), "cancel_queued", watching_cancel_queued):
            result = session.action_cancel_queued()

        self.assertEqual(result["queue"], "removed", result)
        self.assertEqual(
            held_during_the_call, [True],
            "the session lock must already be held when the DELETE is sent: "
            "taken afterwards it is too late, because the snapshot that makes "
            "the local clear conflict is fixed at the first statement",
        )

    def test_a_held_lock_reports_busy_and_sends_nothing(self):
        """When a poll holds the lock, this click does not fire a DELETE.

        Firing one would get an answer this transaction could not record, and
        then report nothing truthful about what happened to the message. Saying
        "busy" keeps the message on screen (it is still queued) and lets the
        person click again.

        The held lock is simulated by patching the try-lock to lose, not by a
        second connection: this test's own transaction still holds the session
        lock (``action_send`` took it and the test transaction has not
        committed), so a second connection asking for it with the BLOCKING
        ``pg_advisory_xact_lock`` would wait on this test forever — which is
        exactly how the first version of this case hung the suite.
        """
        session = self.armed_session()

        with patch.object(type(session), "_session_write_lock", lambda self: False):
            result = session.action_cancel_queued()

        self.assertEqual(result["queue"], "busy", result)
        self.assertEqual(self.deletes(), [],
                         "a DELETE was sent whose answer could not be recorded")
        self.assertTrue(
            self.env["turnstone.session"].browse(session.id).has_queued_message,
            "reporting the message as gone while it is still queued",
        )
        self.assertEqual([e["msg_id"] for e in self.remote()["queue"]],
                         [session.queued_msg_id])


@tagged("post_install", "-at_install")
class TestTheRunningTurnIsUntouched(QueuedRemoveCase):
    """Criterion 4: this is not a second Stop, and the wire proves it."""

    def test_stop_is_never_asked_for(self):
        """No `POST .../cancel`: the opposite request, asserted absent.

        The claim is not "state happens to still read thinking" — that could be
        true of a Stop the mock ignored. It is that this feature never asks for
        one.
        """
        session = self.armed_session()

        session.action_cancel_queued()

        cancels = [c for c in self.outbound(method="POST")
                   if c["path"].endswith("/cancel")]
        self.assertEqual(
            cancels, [],
            "Remove sent the turn-cancel request — that is a second Stop",
        )

    def test_the_turn_keeps_running_and_the_transcript_is_unchanged(self):
        session = self.armed_session()
        before = self.transcript()

        session.action_cancel_queued()

        self.assertEqual(self.remote()["state"], "thinking",
                         "the turn was stopped by removing a queued message")
        self.assertEqual(self.transcript(), before,
                         "removing a queued message changed the transcript")
        self.assertEqual(session.state, "thinking",
                         "Odoo's own label disagrees with the server's state")

    def test_the_message_does_not_arrive_when_the_turn_finishes(self):
        """Taken back is taken back: the release must not deliver it."""
        session = self.armed_session(body="never mind")

        session.action_cancel_queued()
        self.mock._call("POST", "/queue/%s/release" % WS_ID, {})

        self.assertNotIn("never mind", self.transcript())


@tagged("post_install", "-at_install")
class TestNothingQueuedIsQuiet(QueuedRemoveCase):
    """A click with nothing waiting is not a DELETE and not an error."""

    def test_a_session_with_nothing_queued_sends_nothing(self):
        self.seed(state="idle", activity=False, activity_state=False)
        session = self.open_session()

        result = session.action_cancel_queued()

        self.assertEqual(result["queue"], "none", result)
        self.assertEqual(self.deletes(), [],
                         "a DELETE whose only possible answer is `not_found`")


@tagged("post_install", "-at_install")
class TestTheRemoveControlIsOnTheQueuedRow(TransactionCase):
    """Criterion 1, statically: the control and its wire-up, in the source.

    The rendered behaviour is the browser check's job
    (`scripts/check-queued-remove-browser.mjs`); this pins the two things a
    template edit can silently break — the control being INSIDE the queued row
    and the call going to the route that already exists.
    """

    def setUp(self):
        super().setUp()
        self.xml = _read(CHAT_XML)
        self.js = _read(CHAT_JS)

    def test_the_control_lives_on_the_queued_row(self):
        """Where the person is looking at the thing they want to take back."""
        row = self.xml.index('class="o_ts_queued_turn"')
        control = self.xml.index("o_ts_queued_remove")
        row_close = self.xml.index("Subagents. A coordinator delegates")
        self.assertLess(row, control)
        self.assertLess(control, row_close,
                        "the Remove control is outside the queued row")

    def test_it_is_not_a_second_stop(self):
        """Deliberately absent from the header, where Stop lives.

        Two controls side by side that look alike and do opposite things is how
        someone ends a turn they meant to keep.
        """
        header = self.xml[: self.xml.index('class="o_ts_queued_turn"')]
        self.assertNotIn("o_ts_queued_remove", header)
        self.assertNotIn("cancelGeneration", _block(self.js, "async removeQueued()"))

    def test_it_calls_the_route_that_already_exists(self):
        """No new endpoint: the one `controllers/main.py` already serves."""
        body = _block(self.js, "async removeQueued()")
        self.assertIn('rpc("/turnstone/session/cancel_queued"', body)
        self.assertIn("msg_id: queued.msgId", body,
                      "the request must name the message")
        # The turn-cancel route appears nowhere near it.
        self.assertNotIn("/turnstone/session/cancel\"", body)

    def test_the_two_outcomes_are_worded_differently(self):
        """`not_found` is a race explained, not an error shown."""
        body = _block(self.js, "async removeQueued()")
        self.assertIn('res.queue === "not_found"', body)
        self.assertIn("already", body)
        self.assertIn("on its way", body)
        # The failure path is the RPC's, not the answer's: `not_found` must not
        # reach `fail()`, which is what raises a red toast.
        not_found = body[body.index('res.queue === "not_found"'):]
        self.assertNotIn("this.fail(", not_found.split("res.queue === \"removed\"")[0])

    def test_the_control_is_drawn_only_when_there_is_an_id(self):
        """`DequeueRequest` requires one; a dead button is worse than none."""
        self.assertIn('t-if="queued.msgId"', self.xml)


def _block(source, marker):
    """The `{ ... }` body that starts at `marker`, brace-balanced."""
    start = source.index(marker)
    opening = source.index("{", start)
    depth = 0
    for position in range(opening, len(source)):
        if source[position] == "{":
            depth += 1
        elif source[position] == "}":
            depth -= 1
            if depth == 0:
                return source[start : position + 1]
    raise AssertionError(f"{marker} is not closed")
