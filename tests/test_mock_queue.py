#!/usr/bin/env python3
"""The mock's send queue, driven in-process — no Docker, no Odoo, no OTI stack.

    python3 -m unittest tests.test_mock_queue -v

WHY THIS FILE EXISTS, NEXT TO `addons/turnstone_integration/tests/test_mock_queue.py`

That suite is the acceptance evidence: it drives the mock over the network with
the addon's own ``TurnstoneClient``, so it proves the queue is reachable the way
the product reaches it. This one is the harness's own unit test, and it exists
because three things about a queue cannot be arranged over HTTP:

* **A release that mixes interjections and deferred messages.** The HTTP arm is
  one value per session, so a session cannot be told "queue this one, park that
  one" in a single test; calling ``state.MockState`` directly can, and the order
  and shape of the resulting transcript is exactly what 1.8.3 promises.
* **A ``msg_id`` scoped to its workstream.** Dequeueing session A's id on
  session B must be ``not_found`` — an id a buggy client picked up from the
  wrong tab must not silently cancel somebody else's message.
* **``reset()`` clearing the queue and restarting the ids.** The suites share
  one mock process, so a held message that survived a reset would leak into the
  next test as a message nobody sent.

It runs in about a second and needs nothing installed, which is what makes it
usable while editing ``state.py``/``server.py`` themselves.
"""

import io
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "docker", "mock-turnstone"))

import server  # noqa: E402  - path is set up above
import state  # noqa: E402


class MockServerCase(unittest.TestCase):
    """One in-process server per class, reset before every test."""

    @classmethod
    def setUpClass(cls):
        config = server.Config({
            "MOCK_TURNSTONE_HOST": "127.0.0.1",
            "MOCK_TURNSTONE_PORT": "0",
            "MOCK_TURNSTONE_TOKEN": "queue-token",
            "MOCK_TURNSTONE_LOG_LEVEL": "WARNING",
        })
        # `make_server` prints the bound address, which is noise in a test run.
        with redirect_stdout(io.StringIO()):
            cls.srv = server.make_server(config)
        cls.thread = threading.Thread(
            target=cls.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        state.reset()

    # -- transport ---------------------------------------------------------

    def call(self, method, path, body=None):
        """One request. The status comes back WITH the body, 4xx included."""
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer queue-token",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def seed(self, ws_id="ws-1", **fields):
        body = {"kind": "interactive", "ws_id": ws_id, "state": "thinking"}
        body.update(fields)
        status, payload = self.call("POST", "/v1/api/admin/mock/seed", body)
        # 201 for a create, 200 for `append` — the endpoint answers what it did.
        self.assertIn(status, (200, 201), payload)
        return payload

    def send(self, message="hello", ws_id="ws-1", surface="route"):
        return self.call(
            "POST", "/v1/api/%s/workstreams/%s/send" % (surface, ws_id),
            {"message": message},
        )

    def dequeue(self, msg_id, ws_id="ws-1", surface="route"):
        return self.call(
            "DELETE", "/v1/api/%s/workstreams/%s/send" % (surface, ws_id),
            {"msg_id": msg_id},
        )


class TestTheArm(MockServerCase):
    """How a session is told to queue, and that saying nothing changes nothing."""

    def test_unarmed_is_ok_with_no_id(self):
        self.seed()
        status, body = self.send()
        self.assertEqual(status, 200, body)
        self.assertEqual((body["status"], body["deferred"], body["msg_id"]),
                         ("ok", False, None))
        self.assertEqual(len(body["turns"]), 2, "an ok send still appends its turn")

    def test_force_queued_is_the_shorthand_for_queue_status_queued(self):
        self.seed(meta={"force_queued": True})
        self.assertEqual(self.send()[1]["status"], "queued")

        self.seed(ws_id="ws-2", meta={"queue_status": "queued"})
        self.assertEqual(self.send(ws_id="ws-2")[1]["status"], "queued")

    def test_queue_status_wins_over_the_boolean(self):
        """So a test can go from `force_queued` to a specific status without a reseed."""
        self.seed(meta={"force_queued": True, "queue_status": "queue_full"})
        self.assertEqual(self.send()[1]["status"], "queue_full")

    def test_queue_status_ok_clears_the_arm(self):
        self.seed(meta={"force_queued": True})
        self.assertEqual(self.send()[1]["status"], "queued")
        self.seed(append=True, messages=[], queue_status="ok")
        self.assertEqual(self.send()[1]["status"], "ok")
        self.assertEqual(len(state.STORE.queue("ws-1")), 1,
                         "clearing the arm stops queueing; it does not deliver or "
                         "drop what is already held")

    def test_a_bad_arm_is_refused_with_the_values_it_accepts(self):
        status, body = self.call("POST", "/v1/api/admin/mock/seed", {
            "kind": "interactive", "ws_id": "ws-bad", "queue_status": "maybe",
        })
        self.assertEqual(status, 400, body)
        for value in ("queued", "deferred", "queue_full", "attachments_busy", "auto"):
            self.assertIn(value, body["error"])

    def test_force_queued_must_be_a_boolean(self):
        status, body = self.call("POST", "/v1/api/admin/mock/seed", {
            "kind": "interactive", "ws_id": "ws-bad", "force_queued": "true",
        })
        self.assertEqual(status, 400, body)


class TestEveryStatus(MockServerCase):
    """The five documented answers, plus the release path, one each."""

    EXPECTED = {
        "queued": ("queued", False),
        "deferred": ("queued", True),
        "queue_full": ("queue_full", False),
        "attachments_busy": ("attachments_busy", False),
    }

    def test_each_status_holds_the_message_and_answers_its_own_body(self):
        for arm, (status_value, deferred) in self.EXPECTED.items():
            with self.subTest(arm=arm):
                state.reset()
                self.seed(ws_id="ws-" + arm, meta={"queue_status": arm})
                code, body = self.send(ws_id="ws-" + arm)
                self.assertEqual(code, 200, body)
                self.assertEqual((body["status"], body["deferred"]), (status_value, deferred))
                self.assertTrue(body["msg_id"], "every held message has an id")
                self.assertEqual(body["turns"], [], "nothing was dispatched")
                self.assertEqual(body["state"], "thinking",
                                 "a held send leaves the session working")
                self.assertEqual(len(state.STORE.queue("ws-" + arm)), 1)

    def test_auto_releases_in_the_same_request(self):
        self.seed(meta={"queue_status": "auto"})
        code, body = self.send("one request, both halves")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["status"], "queued")
        self.assertTrue(body["msg_id"], "the queue path still ran")
        self.assertEqual(body["released"], 1)
        self.assertEqual([row["role"] for row in body["turns"]],
                         ["user", "assistant"])
        self.assertEqual(body["state"], "idle")
        self.assertEqual(state.STORE.queue("ws-1"), [], "nothing is left held")


class TestDequeue(MockServerCase):
    """``DELETE .../send``: removed, not_found, and the 400 the spec requires."""

    def test_removed_then_not_found(self):
        self.seed(meta={"force_queued": True})
        msg_id = self.send()[1]["msg_id"]

        status, body = self.dequeue(msg_id)
        self.assertEqual((status, body["status"]), (200, "removed"), body)
        self.assertEqual(body["queued"], [])

        status, body = self.dequeue(msg_id)
        self.assertEqual((status, body["status"]), (200, "not_found"), body)

    def test_a_missing_msg_id_is_400(self):
        self.seed(meta={"force_queued": True})
        for body in ({}, {"msg_id": ""}, {"msg_id": 7}):
            with self.subTest(body=body):
                status, payload = self.dequeue(body.get("msg_id") if body else None)
                self.assertEqual(status, 400, payload)

    def test_an_id_from_another_workstream_is_not_found(self):
        """Ids are scoped to the workstream in the path."""
        self.seed(ws_id="ws-a", meta={"force_queued": True})
        self.seed(ws_id="ws-b", meta={"force_queued": True})
        msg_a = self.send(ws_id="ws-a")[1]["msg_id"]
        self.send(ws_id="ws-b")

        status, body = self.dequeue(msg_a, ws_id="ws-b")

        self.assertEqual((status, body["status"]), (200, "not_found"), body)
        self.assertEqual(len(state.STORE.queue("ws-a")), 1,
                         "another session's dequeue cancelled ws-a's message")

    def test_the_workstream_must_exist(self):
        status, body = self.dequeue("msg-000001", ws_id="ws-nowhere")
        self.assertEqual(status, 404, body)

    def test_a_removed_message_is_not_delivered_by_a_release(self):
        self.seed(meta={"force_queued": True})
        msg_id = self.send("never mind")[1]["msg_id"]
        self.dequeue(msg_id)

        state.STORE.release_queue("ws-1")

        self.assertEqual(state.STORE.transcript("ws-1"), [])


class TestRelease(MockServerCase):
    """What a finished turn does with what was held."""

    def test_interjections_fold_into_one_row_and_deferred_do_not(self):
        """Mixed arises: the case one arm per session cannot express.

        Two interjections and two deferred messages, queued in arrival order.
        The interjections must land as ONE user row (the real coalescing), and
        each deferred one as a send of its own — in queue order, interjections
        first, because the interjection queue rides the live turn and the
        deferred list is dispatched after it.
        """
        self.seed()
        state.STORE.enqueue("ws-1", "first interjection", status="queued")
        state.STORE.enqueue("ws-1", "parked one", status="queued", deferred=True)
        state.STORE.enqueue("ws-1", "second interjection", status="queued")
        state.STORE.enqueue("ws-1", "parked two", status="queued", deferred=True)

        result = state.STORE.release_queue("ws-1", reply="ok")

        self.assertEqual(result["released"], 4)
        users = [row["content"] for row in state.STORE.transcript("ws-1")
                 if row["role"] == "user"]
        self.assertEqual(users, [
            "first interjection\n\nsecond interjection",
            "parked one",
            "parked two",
        ])

    def test_release_leaves_the_session_idle_and_clears_the_activity(self):
        self.seed(activity="Reading invoice lines", activity_state="thinking")
        state.STORE.enqueue("ws-1", "later", status="queued")

        state.STORE.release_queue("ws-1")

        record = state.STORE.get("ws-1")
        self.assertEqual(record["state"], "idle")
        self.assertEqual(record["activity"], "")

    def test_nothing_held_is_a_no_op(self):
        self.seed()
        self.assertEqual(state.STORE.release_queue("ws-1")["released"], 0)
        self.assertEqual(state.STORE.transcript("ws-1"), [])

    def test_the_tokens_move_with_the_released_turns(self):
        """A released message is a real turn, so it costs what a turn costs."""
        self.seed(tokens=0)
        state.STORE.enqueue("ws-1", "four words here", status="queued")
        result = state.STORE.release_queue("ws-1", reply="a reply")
        self.assertEqual(result["tokens"], state.STORE.get("ws-1")["tokens"])
        self.assertGreater(result["tokens"], 0)


class TestResetClearsTheQueue(MockServerCase):
    """A held message must not survive into the next test."""

    def test_reset_empties_the_queue_and_restarts_the_ids(self):
        self.seed(meta={"force_queued": True})
        first = self.send()[1]["msg_id"]
        self.assertEqual(first, "msg-000001")

        state.reset()
        self.seed(ws_id="ws-2", meta={"force_queued": True})
        second = self.send(message="again", ws_id="ws-2")[1]["msg_id"]

        self.assertEqual(second, "msg-000001", "ids restart with the store")
        self.assertEqual(state.STORE.queue("ws-2")[0]["message"], "again")


class TestTheRouteTable(MockServerCase):
    """The live table a person is told to check when a path answers 501."""

    def test_delete_send_is_implemented_on_both_surfaces(self):
        status, body = self.call("GET", "/v1/api/admin/mock/routes")
        self.assertEqual(status, 200, body)
        deletes = [r for r in body["routes"]
                   if r["method"] == "DELETE" and r["path"].endswith("/send")]
        self.assertEqual(len(deletes), 2, deletes)
        for route in deletes:
            self.assertTrue(route["implemented"], route)
            self.assertIsNone(route["owner"], route)


if __name__ == "__main__":
    unittest.main()
