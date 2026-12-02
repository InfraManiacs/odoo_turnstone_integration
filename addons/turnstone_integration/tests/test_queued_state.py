"""`has_queued_message` tells the truth about what the server did with a send.

WHY THIS FILE EXISTS

`has_queued_message` was a field that existed purely as a promise: declared on
`turnstone.session` with help text, and appearing **nowhere else** in the
addon. Nothing wrote it, nothing read it, and it was absent from both JSON
payloads — so a client could not have rendered it even if a caller had set it by
hand (``discoveries/live-agent-state.md`` §1.4, §2.4, measured on a live dev
row: ``[k for k in d if "queu" in k]`` → ``[]`` on both surfaces).

The cause was one level down. `TurnstoneClient.send()` returned the
``SendResponse`` body and `_send_once` dropped it on the floor, so Odoo could
not tell a queued send from a dispatched one and never received the ``msg_id``
1.8.3's ``DequeueRequest`` requires. That is the chain this file pins, stated
the way the surface is used:

* **A queued send sets it — both promises.** ``queued`` (the live turn's
  interjection queue) and ``queued`` + ``deferred: true`` (the deferred-send
  list) are different promises and 1.8.3 says so explicitly, so both are driven
  here and ``queued_deferred`` is asserted to tell them apart. The ``msg_id``
  the response carried is kept, because it is the only handle a Remove has.
* **A drained queue clears it.** Two drains, because there are two: the turn
  finishing (``state`` leaves ``thinking``) and the message being taken back
  (``action_cancel_queued``, which clears on the server's own ``removed``).
  A stuck indicator is worse than none, which is the whole reason this half is
  tested rather than assumed.
* **A refusal is not a queue.** ``queue_full`` and ``attachments_busy`` mean
  NOTHING was accepted and the user's text must come back. Setting the flag for
  either would tell a user their message was going to arrive when the server
  had just declined it.
* **A dispatched send clears it too.** ``ok`` is positive evidence that no turn
  is in flight with something behind it, and it is the one signal available for
  the "queue drained while the user was typing another message" case.
* **It is on the wire.** ``_as_dict()`` carries all three keys, because a field
  the client cannot read is the exact defect this ticket closes.

WHAT IS NOT CLAIMED, AND IS ASSERTED AS THE OPPOSITE

**No detail response carries a queue key.** 1.8.3 publishes no "list my queued
messages" endpoint and no queue field on ``live`` or ``persisted`` (OTI-5947
§1.4; re-checked against the mock's detail body). So a poll cannot be TOLD that
a message is still held, and `_queue_vals` does not pretend otherwise: it
clears on positive evidence that no turn is in flight and leaves the flag alone
otherwise. ``test_a_working_session_keeps_the_flag`` pins that silence-is-not-
evidence rule, because inferring a *clear* there would make the indicator blink
off and on during a single long turn.

The admitted gap is asserted too, rather than left for someone to discover: once
the server has folded a queued message into a turn that is still running, the
state is still ``thinking`` and the flag stays up until the turn ends. There is
no API that draws that line, and inventing one would be the "wrong indicator"
this ticket is told to avoid.
"""

from odoo.tests import tagged

from odoo.addons.turnstone_integration.models.turnstone_client import (
    SendOutcome,
    TurnstoneError,
)

from .common import TurnstoneTransactionCase

#: The workstream every case arms. Pinned so an assertion can name it, and if a
#: case needs a different one it seeds its own.
WS_ID = "ws-queued-state"

#: The transcript a fixture starts with. Two rows and asserted as a LIST, not a
#: count: "the queued message did not reach the transcript" is only meaningful
#: against turns that were already there.
SEEDED = [
    {"role": "user", "content": "Reconcile October."},
    {"role": "assistant", "content": "Working on it."},
]


@tagged("post_install", "-at_install")
class QueuedStateCase(TurnstoneTransactionCase):
    """Arrange a session that is WORKING, with the queue arm under test.

    ``state: "thinking"`` is not decoration. A queue only exists behind an
    in-flight turn, so a fixture seated ``idle`` would let every assertion here
    pass against a session that was never busy — which is precisely the
    green-suite-empty-strip failure ``test_mock_queue`` was written to prevent.
    """

    def seed(self, ws_id=WS_ID, kind="interactive", **fields):
        values = {
            "kind": kind,
            "ws_id": ws_id,
            "name": "Queued state fixture",
            "state": "thinking",
            "activity": "Reading invoice lines",
            "activity_state": "thinking",
            "messages": list(SEEDED),
        }
        values.update(fields)
        return self.mock.seed(**values)

    def open_session(self, ws_id=WS_ID, kind="interactive"):
        """An Odoo session already mirrored from the mock.

        Created with ``ws_id`` set and synced, which is how the addon attaches
        to a workstream that already exists (``adopt()``) — the same path
        ``scripts/dev-seed.py`` uses, and the one that makes ``_send_once`` take
        the SEND branch rather than the create branch. The create branch has no
        ``SendResponse`` at all, so a test that went through it would be
        asserting on a response the server never sends.
        """
        session = self.make_session(name="Queued state", ws_id=ws_id, kind=kind)
        session.sync_from_server()
        return session

    def remote(self, ws_id=WS_ID):
        """The mock's own record — what the server holds, not what Odoo thinks."""
        rows = {row["id"]: row for row in self.mock.workstreams()}
        self.assertIn(ws_id, rows, "the workstream is gone from the mock")
        return rows[ws_id]

    def release(self, ws_id=WS_ID):
        """Let everything held dispatch, as the end of the running turn does."""
        return self.mock._call("POST", "/queue/%s/release" % (ws_id,), {})


@tagged("post_install", "-at_install")
class TestQueuedSendSetsTheFlag(QueuedStateCase):
    """AC 1 and 3: a queued send sets it, and the payload carries it."""

    def test_a_queued_send_sets_the_flag_and_keeps_the_msg_id(self):
        """The whole promise: queued is recorded, with the id Remove needs.

        Asserted from the SESSION after the real ``action_send`` path, not from
        the response body: the body was already correct before this ticket (the
        client returned it) and reading it again would prove nothing about what
        Odoo stored.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        self.assertFalse(session.has_queued_message,
                         "a session nothing has been sent to is not holding anything")

        session.action_send("and November too")

        self.assertTrue(session.has_queued_message,
                        "a `queued` send must be recorded as a message waiting "
                        "behind the turn; nothing else can tell the user")
        self.assertFalse(session.queued_deferred,
                         "the interjection queue is not the deferred-send list")
        self.assertTrue(session.queued_msg_id,
                        "1.8.3 sets msg_id on a queued response and it is the "
                        "only handle DELETE .../send accepts")
        held = self.remote()["queue"]
        self.assertEqual([entry["msg_id"] for entry in held],
                         [session.queued_msg_id],
                         "the id Odoo kept is not the id the server is holding")

    def test_a_deferred_send_sets_the_flag_and_says_which_promise(self):
        """``queued`` + ``deferred: true`` is still a queue, and a different one.

        1.8.3: a deferred send "dispatches as an ordinary full-fidelity send
        afterwards — it is NOT in a live turn's interjection queue". Folding the
        two into one flag would tell a user their message will ride along with
        the current turn when it will in fact arrive afterwards on its own, so
        both are asserted: the flag is set, and the axis that distinguishes them
        is set with it.
        """
        self.seed(meta={"queue_status": "deferred"})
        session = self.open_session()

        session.action_send("run the summary after this")

        self.assertTrue(session.has_queued_message,
                        "a deferred send is still a message the server is holding")
        self.assertTrue(session.queued_deferred,
                        "a deferred send is a DIFFERENT promise and must not be "
                        "reported as an interjection")
        self.assertTrue(session.queued_msg_id)

    def test_the_payload_carries_all_three_keys(self):
        """AC 2: a field the client cannot read is the defect being closed.

        The measured failure (OTI-5947 §1.4) was not "the field is wrong", it was
        that the field was **absent from the payload entirely** — ``[k for k in d
        if "queu" in k]`` returned ``[]`` on both the chat payload and the rail
        row. So this asserts the keys exist and carry the values, not merely that
        the model has fields.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        session.action_send("and November too")

        payload = session._as_dict()

        self.assertIn("has_queued_message", payload)
        self.assertTrue(payload["has_queued_message"])
        self.assertIn("queued_deferred", payload)
        self.assertFalse(payload["queued_deferred"])
        self.assertIn("queued_msg_id", payload)
        self.assertEqual(payload["queued_msg_id"], session.queued_msg_id)
        # `or None` rather than the raw field: the client distinguishes "nothing
        # queued" from "queued but the server gave no id" by truthiness, and a
        # bare `False` in JSON reads as a boolean where an id was expected.
        self.assertIsInstance(payload["queued_msg_id"], str)

    def test_an_idle_session_reports_no_queue_in_its_payload(self):
        """The negative half of the payload: nothing queued is honestly empty."""
        self.seed(state="idle", activity=False, activity_state=False)
        session = self.open_session()

        payload = session._as_dict()

        self.assertFalse(payload["has_queued_message"])
        self.assertFalse(payload["queued_deferred"])
        self.assertIsNone(payload["queued_msg_id"],
                          "no id must be `null`, not `false` or `''`")


@tagged("post_install", "-at_install")
class TestDrainedQueueClearsTheFlag(QueuedStateCase):
    """AC 1 and 3, the other half: a drain is a clear, and it is tested."""

    def test_the_turn_finishing_clears_it_on_the_next_sync(self):
        """The ordinary drain: the message dispatched, the session went idle.

        This is the case a stuck indicator would break — the turn ends, the
        message arrives, and the strip must go. The mock's ``release`` is what a
        finished turn does, so the fixture drives the same transition a real
        server makes rather than writing ``state`` behind the sync's back.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        session.action_send("and November too")
        self.assertTrue(session.has_queued_message)

        released = self.release()
        session.sync_from_server()

        self.assertEqual(released["released"], 1, released)
        self.assertFalse(session.has_queued_message,
                         "the queue drained and the indicator is still up — a "
                         "stuck indicator is worse than none")
        self.assertFalse(session.queued_deferred)
        self.assertFalse(session.queued_msg_id,
                         "the id of a message that has been dispatched must not "
                         "be offered to Remove")
        self.assertEqual(session.state, "idle")

    def test_an_idle_detail_response_clears_the_flag(self):
        """A poll that sees ``idle`` is positive evidence, on its own.

        Separate from the release case because the two diverge in practice: a
        user reopens a chat long after the turn ended, and the first thing Odoo
        hears is one ``idle`` detail response. If only ``release`` cleared it,
        every session whose queue drained while nobody was watching would come
        back with a permanent strip.

        The flag is set directly here so the sync is the ONLY thing that can
        clear it — with a queue armed, the release case would pass even if
        `_queue_vals` did nothing at all, and the drain rule would be untested.
        """
        self.seed(state="idle", activity=False, activity_state=False)
        session = self.open_session()
        session.sudo().write({
            "has_queued_message": True,
            "queued_deferred": False,
            "queued_msg_id": "msg-whatever",
        })

        session.sync_from_server()

        self.assertFalse(
            session.has_queued_message,
            "an idle session cannot be holding a message behind a turn that is "
            "not in flight",
        )
        self.assertFalse(session.queued_msg_id)

    def test_a_working_session_keeps_the_flag(self):
        """SILENCE IS NOT EVIDENCE: a poll of ``thinking`` must not clear it.

        This is the assertion that makes the whole indicator honest. A detail
        response carries no queue key (OTI-5947 §1.4), so ``thinking`` says
        nothing about whether the message is still waiting. Clearing on it would
        make the strip blink off on the very next poll after the user sent —
        a worse lie than never showing it, because the user would see their
        message acknowledged and then un-acknowledged.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        session.action_send("and November too")
        self.assertTrue(session.has_queued_message)

        session.sync_from_server()   # the turn is still running
        session.sync_from_server()   # and still running

        self.assertTrue(session.has_queued_message,
                        "a poll of a running session cleared the flag; the detail "
                        "response carries no queue key, so it cannot have known")
        self.assertTrue(session.queued_msg_id)

    def test_a_folded_message_still_running_keeps_it_up_until_the_turn_ends(self):
        """The admitted gap, asserted rather than discovered later.

        The mock's ``release`` dispatches the held message AND finishes the turn
        in one write, which a real server does not have to do: a message can be
        folded into a turn that keeps running. Then the state is still
        ``thinking`` and the flag stays up — the API draws no line between
        "folded in and running" and "still waiting", so Odoo cannot either.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        session.action_send("and November too")
        self.assertTrue(session.has_queued_message)

        # The queue empties while the session keeps working. Done through the
        # addon's own client, not `action_cancel_queued`, so Odoo is never told:
        # this is the window where the server has dispatched (or dropped) the
        # message and the turn it was behind is still running.
        held = self.remote()["queue"]
        self.connection._client().cancel_queued(WS_ID, held[0]["msg_id"])
        session.sync_from_server()

        self.assertEqual(self.remote()["queue"], [], "the queue is empty")
        self.assertEqual(self.remote()["state"], "thinking")
        self.assertTrue(
            session.has_queued_message,
            "the queue is empty but the turn is still running, and the detail "
            "response cannot tell — clearing here would be a guess. The flag "
            "clears when the turn ends (see the test above) or when Remove is "
            "clicked.",
        )

    def test_removing_the_message_clears_it_without_stopping_the_turn(self):
        """``action_cancel_queued`` is the one immediate, positive clear.

        The turn keeps running, so the next sync sees ``thinking`` and — by the
        rule above — must not clear anything. So the clear has to happen here,
        on the server's own ``removed`` answer, or the strip would outlive the
        message it is describing.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        session.action_send("never mind")
        msg_id = session.queued_msg_id
        self.assertTrue(msg_id)

        session.action_cancel_queued()

        self.assertFalse(session.has_queued_message,
                         "the message was taken back and the strip is still up")
        self.assertFalse(session.queued_msg_id)
        self.assertEqual(self.remote()["queue"], [],
                         "the message is still held on the server")
        self.assertEqual(self.remote()["state"], "thinking",
                         "Remove must not stop the turn it was queued behind")
        # And the id Odoo sent is the id the server had: `not_found` would have
        # cleared the flag too, so this asserts the dequeue really removed it.
        self.assertNotIn(msg_id, [e["msg_id"] for e in self.remote()["queue"]])

    def test_a_second_remove_is_quiet_and_does_not_raise(self):
        """A double click is not an error — both answers mean "not going to send".

        ``removed`` and ``not_found`` are both 200s for exactly this reason. The
        first click clears the flag, so a second click finds nothing to do and
        must not send a DELETE whose only answer is ``not_found``, nor raise.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        session.action_send("never mind")
        session.action_cancel_queued()

        session.action_cancel_queued()   # must not raise

        self.assertFalse(session.has_queued_message)

    def test_a_forgotten_workstream_clears_it(self):
        """A 404 takes the queue with it; the flag must not outlive the remote.

        The queue is node-local and in-memory, so a workstream Turnstone no
        longer has cannot be holding a message — and a flag left up over a
        session that will never move again is a permanent lie.
        """
        self.seed(meta={"force_queued": True})
        session = self.open_session()
        session.action_send("and November too")
        self.assertTrue(session.has_queued_message)

        self.mock.expire_workstream(WS_ID)
        session.sync_from_server()

        self.assertTrue(session.remote_gone)
        self.assertFalse(session.has_queued_message)
        self.assertFalse(session.queued_msg_id)


@tagged("post_install", "-at_install")
class TestRefusedSendIsNotAQueue(QueuedStateCase):
    """A refusal is NOT a queue: the text goes back to its sender."""

    def test_queue_full_does_not_set_the_flag_and_keeps_the_text_unsent(self):
        """``queue_full`` means nothing was accepted, so nothing is waiting.

        Setting the flag here would be the one lie with a cost attached: the
        user would believe their message is going to arrive when the server has
        just declined it, and they would stop retrying. It raises instead, which
        the controller turns into the toast ``failedSend`` restores the draft
        from.
        """
        self.seed(meta={"queue_status": "queue_full"})
        session = self.open_session()
        before = list(SEEDED)

        with self.assertRaises(TurnstoneError) as caught:
            session.action_send("and November too")

        self.assertIn("queue", str(caught.exception).lower())
        self.assertFalse(session.has_queued_message,
                         "a refused message was recorded as waiting")
        self.assertFalse(session.queued_msg_id)
        self.assertEqual(
            [row["content"] for row in self.remote()["messages"]],
            [row["content"] for row in before],
            "a refused send reached the transcript",
        )

    def test_attachments_busy_does_not_set_the_flag(self):
        """The other refusal, and it gets its own sentence.

        1.8.3: "attachments can't ride a queued turn; retry when idle". Telling
        the user the queue was full would be telling them to back off when what
        they should do is wait for the turn to finish — different advice, so a
        different message.
        """
        self.seed(meta={"queue_status": "attachments_busy"})
        session = self.open_session()

        with self.assertRaises(TurnstoneError) as caught:
            session.action_send("here is the invoice pdf")

        self.assertIn("file", str(caught.exception).lower())
        self.assertFalse(session.has_queued_message)
        self.assertFalse(session.queued_msg_id)

    def test_the_session_does_not_claim_to_be_working_after_a_refusal(self):
        """No spinner over a message the server never took.

        The refusal raises BEFORE the local write, so a session that was idle
        stays idle. This is the same invariant ``test_durability`` pins for a
        forgotten workstream, and for the same reason: `thinking` written over
        nothing is how the first message used to vanish silently.
        """
        self.seed(state="idle", activity=False, activity_state=False,
                  meta={"queue_status": "queue_full"})
        session = self.open_session()

        with self.assertRaises(TurnstoneError):
            session.action_send("and November too")

        self.assertEqual(session.state, "idle")


@tagged("post_install", "-at_install")
class TestDispatchClearsTheFlag(QueuedStateCase):
    """``ok`` is the other clean signal, and it clears."""

    def test_a_dispatched_send_clears_a_previously_queued_flag(self):
        """``ok`` is proof nothing is waiting, so it clears — before the sync.

        The case: a user queues a follow-up, the queue is gone, and they send
        again. The server takes the new message as a FRESH TURN (``ok``), which
        it could not do while holding a queued one — that is the evidence.

        The fixture parks the send in ``attention`` (``force_approval``) so the
        session is still IN FLIGHT afterwards. Without that, an ``ok`` send
        lands the session in ``idle`` and `_queue_vals` would clear the flag on
        its own — the test would pass even if `_send_once` dropped the outcome
        on the floor, which is the exact defect being fixed.
        """
        self.seed(force_approval=True)
        session = self.open_session()
        self.assertIn(session.state, ("thinking", "attention"))
        # A stale queue, as a session that was holding one a poll never noticed
        # draining would have.
        session.sudo().write({
            "has_queued_message": True,
            "queued_deferred": False,
            "queued_msg_id": "msg-stale",
        })

        session.action_send("a fresh turn")

        self.assertEqual(session.state, "attention",
                         "the fixture must leave the turn in flight, or this "
                         "test proves nothing about the send path")
        self.assertFalse(
            session.has_queued_message,
            "an `ok` send is proof nothing is waiting: the server would have "
            "queued this message otherwise",
        )
        self.assertFalse(session.queued_msg_id,
                         "a stale id must not survive a dispatch")
        self.assertIsNone(session._as_dict()["queued_msg_id"])


@tagged("post_install", "-at_install")
class TestSendOutcomeClassification(QueuedStateCase):
    """The classifier itself, so the five statuses cannot drift silently.

    Unit-level and deliberately so: this is the one place that decides what a
    status string MEANS, and a case that only went through HTTP could not drive
    the unknown-status branch at all (no server sends one).
    """

    def test_the_five_documented_statuses(self):
        for status, dispatched, queued, refused in (
            ("ok", True, False, False),
            ("queued", False, True, False),
            ("queue_full", False, False, True),
            ("attachments_busy", False, False, True),
        ):
            outcome = SendOutcome(status=status, deferred=False, msg_id="msg-1")
            self.assertTrue(outcome.known, status)
            self.assertIs(outcome.dispatched, dispatched, status)
            self.assertIs(outcome.queued, queued, status)
            self.assertIs(outcome.refused, refused, status)

    def test_deferred_is_a_queued_status_with_a_different_promise(self):
        outcome = SendOutcome.from_body(
            {"status": "queued", "deferred": True, "msg_id": "msg-9"}
        )
        self.assertTrue(outcome.known)
        self.assertTrue(outcome.queued,
                        "deferred is still `queued`: the server is holding it")
        self.assertTrue(outcome.deferred,
                        "and it must say which list it is on")
        self.assertEqual(outcome.msg_id, "msg-9")

    def test_an_unknown_status_is_known_false_and_none_of_the_three(self):
        """A sixth answer must not read as `ok` — the one reading that lies."""
        outcome = SendOutcome.from_body({"status": "invented_later"})
        self.assertFalse(outcome.known)
        self.assertFalse(outcome.dispatched)
        self.assertFalse(outcome.queued)
        self.assertFalse(outcome.refused)
        self.assertEqual(outcome.raw_status, "invented_later")

    def test_a_body_that_says_nothing_is_not_a_dispatch(self):
        """No `status` key is silence, not success.

        `SendOutcome.from_body` must not raise on a non-object either: the
        message has already been POSTed by the time a caller reads this, so an
        exception here would report a delivered message as a failed one.
        """
        for body in ({}, None, "not a dict", [], {"status": None}):
            outcome = SendOutcome.from_body(body)
            self.assertFalse(outcome.known, body)
            self.assertFalse(outcome.dispatched, body)
            self.assertFalse(outcome.queued, body)
            self.assertEqual(outcome.status, "", body)

    def test_an_empty_msg_id_is_none_not_an_empty_string(self):
        """So `if session.queued_msg_id` is a usable test everywhere."""
        self.assertIsNone(SendOutcome(status="queued", msg_id="").msg_id)
        self.assertIsNone(SendOutcome(status="queued", msg_id=None).msg_id)
        self.assertIsNone(SendOutcome(status="queued", msg_id=17).msg_id)
