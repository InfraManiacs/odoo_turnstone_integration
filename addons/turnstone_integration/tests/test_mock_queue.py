"""The mock can QUEUE a send, and a queued send can be taken back (OTI-5954).

WHY THIS FILE EXISTS

Every ticket that draws the queue (a "Queued — arrives when the current step
finishes" strip, a Remove control, a composer that says what will happen before
it sends) needs a server that actually queues. The mock never did: it answered
``status: "ok"``, ``deferred: false``, ``msg_id: null`` for every send and put
the session straight back to ``idle``, and ``DELETE .../send`` was a 501 stub
(``discoveries/live-agent-state.md`` §2.5). A queue UI tested against that passes
while showing nothing — the failure mode is a green suite and an empty strip.

So the mock gained a queue, and this file is the evidence, stated the way the
surface is used:

* **Five documented statuses, one each.** 1.8.3's ``SendResponse.status`` is
  ``ok``, ``queued``, ``queued`` + ``deferred: true``, ``queue_full`` and
  ``attachments_busy``. Each is produced on demand by an arm on the session
  (``meta.force_queued`` or ``meta.queue_status``) and asserted from the body
  ``TurnstoneClient.send`` really returns, not from a hand-built dict.
* **A queued send is HELD.** Nothing appears in the transcript and the session
  stays ``thinking``: the two facts the whole queue surface exists to show. A
  mock that appended the turn "helpfully" would let a client that ignores
  ``status`` pass.
* **``DELETE .../send`` works end to end.** ``removed`` for the id the send
  answered with, ``not_found`` for anything else, and a second Remove is a
  ``not_found`` rather than an error — a double click is not a failure.
* **The message really was let go**, checked by dispatching what was held and
  reading the transcript: two follow-ups arrive as ONE user row joined by a
  blank line, which is what OTI-5828 measured a real server doing.
* **Off by default.** The last test drives an unarmed session and asserts the
  old body exactly. Without it, "off by default" is a claim in a README.

WHAT IS NOT TESTED HERE

The addon's *own* queue handling. ``turnstone_session._send_once`` throws the
send response away today and ``cancel_queued`` sends no ``msg_id`` (OTI-5947
§2.4); both are the subject of the client-side tickets, not this fixture one.
This file therefore calls the mock through ``TurnstoneClient`` — the same
transport, headers and URL prefixes the addon uses — and reads the body the
addon will one day parse. When those tickets land, their tests exercise this
mock exactly as this file does.
"""

import json

from odoo.tests import tagged

from odoo.addons.turnstone_integration.models.turnstone_client import TurnstoneError

from .common import TurnstoneTransactionCase

#: The session every test arms. Pinned so an assertion can name it, and seeded
#: ``thinking`` so "a queued send leaves it working" has something to leave.
WS_ID = "ws-queue-1"

#: The two rows a fixture starts with, in one place so "nothing moved" can be
#: asserted against what was planted rather than against a count.
SEEDED = [
    {"role": "user", "content": "Reconcile October."},
    {"role": "assistant", "content": "Working on it."},
]


@tagged("post_install", "-at_install")
class MockQueueCase(TurnstoneTransactionCase):
    """Shared helpers: seed an armed session, send, and read the mock back."""

    def seed_session(self, ws_id=WS_ID, kind="interactive", **fields):
        """A session that is working, with the queue arm in ``fields``.

        ``state: "thinking"`` by default because a queue only exists behind an
        in-flight turn: a send to an idle session is dispatched, not queued, and
        a fixture that seeded ``idle`` would make every assertion here pass
        against a session that was never busy.
        """
        values = {
            "kind": kind,
            "ws_id": ws_id,
            "name": "Queue fixture",
            "state": "thinking",
            "activity": "Reading invoice lines",
            "activity_state": "thinking",
            "messages": list(SEEDED),
        }
        values.update(fields)
        return self.mock.seed(**values)

    def send(self, message="and November too", ws_id=WS_ID, kind="interactive",
             **body):
        """``POST .../send`` through the addon's own client.

        ``TurnstoneClient.send`` sends ``{"message": ...}`` and returns the body
        unread — which is exactly what the queue work has to change on the client
        side. Using it here keeps the request body, the bearer token and the
        console/route split in the loop: a test that drove the mock's own
        ``urllib`` would pass against a URL the addon never calls.
        """
        client = self.connection._client()
        if body:
            # The client's send() takes one field. A test that needs more (a
            # client_send_id) goes through the raw request the client wraps, so
            # the body is still the shape 1.8.3 declares.
            return client._request(
                "POST", "%s/%s/send" % (client._ws_prefix(kind), ws_id),
                dict(body, message=message),
            )
        return client.send(ws_id, message, kind=kind)

    def dequeue(self, msg_id, ws_id=WS_ID, kind="interactive"):
        """``DELETE .../send`` with 1.8.3's ``DequeueRequest`` body.

        Not ``TurnstoneClient.cancel_queued``: that sends ``{}``, which the spec
        declares invalid (``msg_id`` is required) and which the real server would
        answer 400 for. The client's call is one of the defects OTI-5947 §2.4
        recorded; asserting ``removed`` through it would be asserting a request
        the API does not accept.
        """
        client = self.connection._client()
        return client._request(
            "DELETE", "%s/%s/send" % (client._ws_prefix(kind), ws_id),
            {"msg_id": msg_id},
        )

    def release(self, ws_id=WS_ID):
        """Let everything held dispatch, as a finished turn would."""
        return self.mock._call("POST", "/queue/%s/release" % (ws_id,), {})

    def detail(self, ws_id=WS_ID):
        """The ``/cluster/ws/{id}/detail`` body — what the chat polls.

        Through the addon's own client (``session_detail``) rather than the
        mock's control plane: the control plane's ``_call`` prefixes
        ``/v1/api/admin/mock``, so it cannot address a Turnstone path, and using
        the engine's real entry point keeps the request shape in the loop.
        """
        return self.connection._client().session_detail(ws_id)

    def remote(self, ws_id=WS_ID):
        """The mock's own record, read from its snapshot."""
        rows = {row["id"]: row for row in self.mock.workstreams()}
        self.assertIn(ws_id, rows, "the workstream is gone from the mock")
        return rows[ws_id]

    def transcript(self, ws_id=WS_ID):
        """The session's transcript as the mock serves it."""
        return self.remote(ws_id)["messages"]


@tagged("post_install", "-at_install")
class TestQueuedSendIsHeld(MockQueueCase):
    """AC 1: a queued send answers ``queued`` with a real ``msg_id``, and holds."""

    def test_force_queued_answers_queued_with_an_id_and_holds_the_message(self):
        """The whole promise in one test: the status, the id, and no turn.

        The transcript is asserted unchanged, not merely "one row short": a
        fixture that started empty would make ``message_count: 0`` pass whether
        the message was held or dropped, and the point is that the two turns that
        were already there are still the only ones.
        """
        self.seed_session(meta={"force_queued": True})
        before = self.transcript()

        body = self.send("and November too")

        self.assertEqual(body["status"], "queued", body)
        self.assertIs(body["deferred"], False,
                      "the interjection queue is not the deferred list")
        self.assertTrue(body.get("msg_id"),
                        "1.8.3 sets msg_id on queued responses, and it is the "
                        "only way to take the message back: %r" % (body,))
        self.assertEqual(self.transcript(), before,
                         "a queued message reached the transcript before the turn "
                         "it was queued behind finished")

    def test_the_session_is_still_working_after_a_queued_send(self):
        """The state a chat polls stays ``thinking`` — this is the queue's point.

        The old mock put the session back to ``idle`` on every send, so a chat
        polling detail saw a finished conversation and drew no spinner and no
        queued strip. Asserted through ``/detail`` because that is what the chat
        reads, not through the send body the addon ignores today.
        """
        self.seed_session(meta={"force_queued": True})
        self.send()

        detail = self.detail()
        self.assertEqual(detail["live"]["state"], "thinking",
                         "a send that was queued must not report the turn finished")
        self.assertEqual(detail["live"]["activity"], "Reading invoice lines",
                         "the turn's own activity string must survive a queued send")

    def test_the_message_id_is_the_handle_the_dequeue_takes(self):
        """The id is real: it names the held message, and the queue exposes it.

        Read from the mock's record rather than from the response, because the
        response could echo an id that names nothing — which is the failure a
        ``msg_id``-only assertion cannot see.
        """
        self.seed_session(meta={"force_queued": True})
        body = self.send("follow-up one")

        held = self.remote()["queue"]
        self.assertEqual(len(held), 1, held)
        self.assertEqual(held[0]["msg_id"], body["msg_id"])
        self.assertEqual(held[0]["message"], "follow-up one")
        self.assertEqual(held[0]["deferred"], False)


@tagged("post_install", "-at_install")
class TestDequeue(MockQueueCase):
    """AC 2: ``DELETE .../send`` removes a held message, and says so honestly."""

    def test_removed_for_the_id_the_send_answered_with(self):
        self.seed_session(meta={"force_queued": True})
        body = self.send("take me back")

        answer = self.dequeue(body["msg_id"])

        self.assertEqual(answer["status"], "removed", answer)
        self.assertEqual(answer["msg_id"], body["msg_id"])
        self.assertEqual(self.remote()["queue"], [],
                         "the message is still held after a successful dequeue")
        self.assertEqual([row["content"] for row in self.transcript()],
                         [row["content"] for row in SEEDED],
                         "a removed message must never reach the transcript")

    def test_not_found_for_an_id_the_queue_never_had(self):
        """A 200 with ``not_found``, not a 404: that is what 1.8.3 documents.

        A 404 here would be the mock inventing an error the real server does not
        send, and a client reading it as "your request was wrong" would show a
        failure for a Remove that simply had nothing to do.
        """
        self.seed_session(meta={"force_queued": True})

        answer = self.dequeue("msg-does-not-exist")

        self.assertEqual(answer["status"], "not_found", answer)
        self.assertEqual(self.remote()["queue"], [], "nothing was there to remove")

    def test_a_second_remove_is_not_found_and_not_an_error(self):
        """A double click on Remove must not fail.

        The first click took the message back; the second names an id that is no
        longer queued. Both are "it is not going to be sent", which is why the
        real endpoint answers ``not_found`` rather than a conflict.
        """
        self.seed_session(meta={"force_queued": True})
        body = self.send()
        self.assertEqual(self.dequeue(body["msg_id"])["status"], "removed")

        self.assertEqual(self.dequeue(body["msg_id"])["status"], "not_found")

    def test_removing_one_leaves_the_others_queued(self):
        """Ids are per message, so Remove takes exactly one.

        Seeded with two held messages: a handler that cleared the whole queue on
        any ``msg_id`` would pass the single-message tests above and lose a
        message the user never asked it to lose.
        """
        self.seed_session(meta={"force_queued": True})
        first = self.send("first")
        second = self.send("second")

        self.assertEqual(self.dequeue(first["msg_id"])["status"], "removed")
        held = self.remote()["queue"]
        self.assertEqual([entry["msg_id"] for entry in held], [second["msg_id"]],
                         "removing one message took another with it")

    def test_a_missing_msg_id_is_a_400(self):
        """``DequeueRequest`` requires ``msg_id``; the mock must not guess.

        This is the body ``TurnstoneClient.cancel_queued`` sends today (``{}``),
        and it is the reason the 501 stub hid the defect: the real server refuses
        this request, so a mock that accepted it would certify a broken client.
        """
        self.seed_session(meta={"force_queued": True})
        client = self.connection._client()
        with self.assertRaises(TurnstoneError) as caught:
            client._request(
                "DELETE", "%s/%s/send" % (client._ws_prefix("interactive"), WS_ID), {}
            )
        self.assertIn("400", str(caught.exception))

    def test_the_message_stays_gone_when_the_turn_finishes(self):
        """Dequeue is not a pause: the release must not deliver it after all."""
        self.seed_session(meta={"force_queued": True})
        body = self.send("never mind")
        self.dequeue(body["msg_id"])

        result = self.release()

        self.assertEqual(result["released"], 0, result)
        self.assertNotIn("never mind",
                         [row.get("content") for row in self.transcript()])


@tagged("post_install", "-at_install")
class TestEveryDocumentedStatus(MockQueueCase):
    """AC 3: the five statuses ``SendResponse`` documents, one each."""

    def test_ok_is_the_unarmed_default(self):
        self.seed_session()
        body = self.send()
        self.assertEqual(body["status"], "ok", body)
        self.assertIs(body["deferred"], False)
        self.assertIsNone(body["msg_id"], "an ok send has nothing to retract")

    def test_queued(self):
        self.seed_session(meta={"queue_status": "queued"})
        body = self.send()
        self.assertEqual(body["status"], "queued", body)
        self.assertIs(body["deferred"], False, body)
        self.assertTrue(body["msg_id"])
        self.assertEqual(len(self.remote()["queue"]), 1)

    def test_deferred_is_a_different_promise_not_a_different_status(self):
        """``queued`` + ``deferred: true``: still queued, still retractable.

        1.8.3 tells the client to word these differently ("held until the current
        command finishes" vs "arrives when the current step finishes"), so both
        halves are asserted here: the status is the same and the flag is not.
        """
        self.seed_session(meta={"queue_status": "deferred"})
        body = self.send("after the command window")
        self.assertEqual(body["status"], "queued", body)
        self.assertIs(body["deferred"], True, body)
        self.assertTrue(body["msg_id"], "a deferred message is retractable too")
        held = self.remote()["queue"]
        self.assertEqual(len(held), 1)
        self.assertIs(held[0]["deferred"], True)

    def test_queue_full(self):
        """A refusal the client must show, with the text kept — not a 500.

        The status is a 200 on the wire (the send was well formed; the queue was
        not ready), which is exactly why a client can miss it: nothing about the
        HTTP response says anything went wrong.
        """
        self.seed_session(meta={"queue_status": "queue_full"})
        before = self.transcript()

        body = self.send("too much at once")

        self.assertEqual(body["status"], "queue_full", body)
        self.assertEqual(self.transcript(), before,
                         "a refused send must not appear in the transcript")

    def test_attachments_busy(self):
        """Files cannot ride a queued turn; the refusal names itself."""
        self.seed_session(meta={"queue_status": "attachments_busy"})
        before = self.transcript()

        body = self.send("here is the invoice", attachment_ids=["att-1"])

        self.assertEqual(body["status"], "attachments_busy", body)
        self.assertEqual(self.transcript(), before)

    def test_the_statuses_are_distinguishable_from_one_another(self):
        """Five arms, five bodies — the assertion a UI switch keys on.

        Run in one test so the comparison is between the five rather than against
        literals alone: a handler that answered ``queued`` for everything would
        pass every individual test above except ``ok`` and this one.
        """
        seen = {}
        for arm in ("ok", "queued", "deferred", "queue_full", "attachments_busy"):
            self.mock.reset()
            ws_id = "ws-%s" % arm
            self.seed_session(ws_id=ws_id, meta={"queue_status": arm})
            seen[arm] = self.send(ws_id=ws_id)

        self.assertEqual(
            {arm: (body["status"], body["deferred"]) for arm, body in seen.items()},
            {
                "ok": ("ok", False),
                "queued": ("queued", False),
                "deferred": ("queued", True),
                "queue_full": ("queue_full", False),
                "attachments_busy": ("attachments_busy", False),
            },
        )


@tagged("post_install", "-at_install")
class TestReleaseDeliversTheQueue(MockQueueCase):
    """The other half of ``queued``: the message arrives when the turn ends."""

    def test_two_follow_ups_fold_into_one_user_row(self):
        """Coalescing, exactly as the real server does it (OTI-5828).

        Two messages sent while the agent worked arrived as ONE history row
        carrying both, joined by a blank line. A client that promises "queued —
        arrives when the current step finishes" has to be tested against that
        merge, because a one-row-per-message transcript is a shape the real
        server cannot produce.
        """
        self.seed_session(meta={"force_queued": True})
        self.send("and November too")
        self.send("also the credit notes")

        result = self.release()

        self.assertEqual(result["released"], 2, result)
        user_rows = [row for row in self.transcript() if row["role"] == "user"]
        self.assertEqual(len(user_rows), 2,
                         "two follow-ups must land as one extra user row, not two")
        self.assertEqual(user_rows[-1]["content"],
                         "and November too\n\nalso the credit notes")

    def test_the_session_is_idle_again_once_the_queue_has_landed(self):
        self.seed_session(meta={"force_queued": True})
        self.send()
        self.release()

        detail = self.detail()
        self.assertEqual(detail["live"]["state"], "idle")
        self.assertEqual(detail["live"]["activity"], "",
                         "a finished turn must not keep its activity string")
        self.assertEqual(detail["live"]["tokens"] > 0, True)

    def test_a_deferred_message_is_dispatched_on_its_own(self):
        """Deferred is not folded: it goes as an ordinary full-fidelity send.

        Two deferred messages produce two user rows, unlike two interjections.
        The difference is the whole reason the API distinguishes them, so a mock
        that folded both would erase it.
        """
        self.seed_session(meta={"queue_status": "deferred"})
        self.send("first deferred")
        self.send("second deferred")

        self.release()

        user_rows = [row["content"] for row in self.transcript()
                     if row["role"] == "user"]
        self.assertEqual(user_rows[-2:], ["first deferred", "second deferred"],
                         "deferred messages must not be coalesced")

    def test_release_with_nothing_held_is_a_no_op(self):
        self.seed_session()
        before = self.transcript()
        result = self.release()
        self.assertEqual(result["released"], 0, result)
        self.assertEqual(self.transcript(), before)


@tagged("post_install", "-at_install")
class TestOffByDefault(MockQueueCase):
    """AC 4: an unarmed session behaves exactly as it did before this ticket.

    The suite this file belongs to is the proof only if the mock's *old* body is
    asserted here: every queue test above arms a session, so all of them would
    pass against a mock that queued everything and broke every other suite.
    """

    def test_an_unarmed_send_still_answers_ok_and_dispatches_at_once(self):
        self.seed_session()
        before = len(self.transcript())

        body = self.send("a normal message")

        self.assertEqual(body["status"], "ok", body)
        self.assertIs(body["deferred"], False, body)
        self.assertIsNone(body["msg_id"], body)
        self.assertEqual(len(self.transcript()), before + 2,
                         "a normal send still appends the user turn and its reply")
        self.assertEqual(self.remote()["state"], "idle",
                         "a normal send still finishes the turn immediately")
        self.assertEqual(self.remote()["queue"], [], "nothing may be held")

    def test_clearing_the_arm_returns_a_session_to_ok(self):
        """``queue_status: "ok"`` stops the queueing without a reseed.

        A suite that arms one session should not have to remember which test armed
        it: the seed is how a test says "from now on, this one answers ok".
        """
        self.seed_session(meta={"force_queued": True})
        self.assertEqual(self.send()["status"], "queued")

        self.mock.seed(ws_id=WS_ID, append=True, messages=[], queue_status="ok")

        self.assertEqual(self.send()["status"], "ok")

    def test_both_send_surfaces_queue(self):
        """A coordinator queues through the console path, an interactive session
        through the proxy — the arm is on the record, not on a route.

        ``TurnstoneClient._ws_prefix`` picks the surface from the kind, so a mock
        that armed only one path would give a coordinator's follow-up a different
        answer from an interactive session's, which no real server does.
        """
        self.seed_session(ws_id="ws-queue-coord", kind="coordinator",
                          meta={"force_queued": True})

        body = self.send(ws_id="ws-queue-coord", kind="coordinator")

        self.assertEqual(body["status"], "queued", body)
        self.assertTrue(body["msg_id"])


@tagged("post_install", "-at_install")
class TestTheMockSaysItImplementsDequeue(MockQueueCase):
    """The route table, from the running process: no 501 stub shadows the handler."""

    def test_delete_send_reports_implemented_on_both_surfaces(self):
        routes = [r for r in self.mock.routes()["routes"]
                  if r["method"] == "DELETE" and r["path"].endswith("/send")]
        self.assertEqual(len(routes), 2, routes)
        for route in routes:
            self.assertTrue(route["implemented"],
                            "%s still answers 501: %r" % (route["path"], route))
            self.assertIsNone(route["owner"],
                              "an implemented path must not still name an owner")


@tagged("post_install", "-at_install")
class TestTheRequestLogShowsWhatWasAsked(MockQueueCase):
    """The evidence trail: a queued send is visible as a send on the wire.

    A client that never sends anything cannot be debugged from a state
    assertion — the log is how "the composer swallowed it" is told apart from
    "the mock held it".
    """

    def test_the_dequeue_arrived_with_the_id(self):
        self.seed_session(meta={"force_queued": True})
        body = self.send()
        self.dequeue(body["msg_id"])

        calls = [c for c in self.mock.request_log(method="DELETE")
                 if c["path"].endswith("/send")]
        self.assertEqual(len(calls), 1, [c["path"] for c in calls])
        self.assertEqual(calls[0]["status"], 200, calls[0])
        self.assertEqual(json.loads(calls[0]["body"])["msg_id"], body["msg_id"])
