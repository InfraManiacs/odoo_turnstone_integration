#!/usr/bin/env python3
"""The mock's `POST .../cancel`, driven in-process — no Docker, no Odoo, no stack.

    python3 -m unittest tests.test_mock_cancel -v

WHY THIS FILE EXISTS

`POST /v1/api/workstreams/{ws_id}/cancel` (and its `/route/` twin) was the last
turn-control path with no behaviour: a `reserved()` stub answering 501. The
consequence was not a failing test — it was a missing one. Review OTI-5952 could
verify only the FAILURE branch of the chat's Stop button, because no server the
project can reach ever answered a successful cancel, so `acknowledgeStop`'s
"Stopped. The agent is no longer working on that turn." had never been produced
by anything. This suite is what makes that branch reachable, and it pins the
behaviour the browser will then be driven against.

WHAT 1.8.3 ACTUALLY SAYS (quoted, not inferred)

From `https://turnstone.cloud.avware.io/openapi.json`, read 2026-12-02:

    POST /v1/api/workstreams/{ws_id}/cancel
      summary: "Cancel in-flight generation on the coordinator session"
      description: "Cooperatively stops the active generation and resolves
        every pending approval cycle. Set ``force=true`` to retire a stuck
        worker immediately. The response includes a redacted snapshot of work
        dropped by the cancellation."
      requestBody: required FALSE
      responses: 200, 403, 404, 503

    POST /v1/api/route/workstreams/{ws_id}/cancel
      summary: "Proxy cancel to routed node"          (no description)
      requestBody: required TRUE
      responses: 200, 400, 404, 502, 503

    CancelRequest:  {"force": <boolean, default false>}          — nothing required
    CancelResponse: {"status": <string, default "ok">, "dropped": <object>}

So the envelope and the status word in these assertions are the SPEC'S. The
things the spec does not say — which `state` the session reports afterwards,
what happens to a held queue, what an already-idle cancel answers — are the
mock's assumptions, and the tests that depend on them say so in their own
docstrings and point at the README divergence table.

The companion file is `tests/test_mock_queue.py` for the queue this cancels;
`addons/turnstone_integration/tests/` are the acceptance suites that drive the
same mock over HTTP with the addon's own client.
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
            "MOCK_TURNSTONE_TOKEN": "cancel-token",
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
                "Authorization": "Bearer cancel-token",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def seed(self, ws_id="ws-1", **fields):
        body = {"kind": "interactive", "ws_id": ws_id}
        body.update(fields)
        status, payload = self.call("POST", "/v1/api/admin/mock/seed", body)
        # 201 for a create, 200 for `append` — the endpoint answers what it did.
        self.assertIn(status, (200, 201), payload)
        return payload

    def cancel(self, ws_id="ws-1", surface="route", body=None):
        return self.call(
            "POST", "/v1/api/%s/workstreams/%s/cancel" % (surface, ws_id), body
        )

    def remote(self, ws_id="ws-1"):
        """The session as every read surface reports it, not the store's copy."""
        status, body = self.call(
            "GET", "/v1/api/cluster/ws/%s/detail" % ws_id
        )
        self.assertEqual(status, 200, body)
        return body


class TestABusySessionStops(MockServerCase):
    """Criterion 1 and 2: the turn ends, and every surface says so."""

    def test_thinking_goes_idle_and_the_activity_is_cleared(self):
        """The core of the ticket: a busy session, cancelled, is not working.

        `thinking` is the state the dev seed puts a working session in and the
        state the Stop button is drawn for. After the cancel the session must be
        `idle` — the mock's assumption, and the one that matters: `idle` is a
        `SETTLED_STATE` in `turnstone_chat.js`, so `agentIsWorking()` is false
        and the client takes the SUCCESS branch of `acknowledgeStop`, which is
        the branch that could not be produced before this handler existed.
        """
        self.seed(state="thinking", activity="Reading invoice lines",
                  activity_state="thinking")
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "idle")
        self.assertEqual(body["activity"], "")
        self.assertEqual(body["activity_state"], "")

        # The same answer through the surface the addon actually reads, so a
        # passing test cannot be an artifact of the response body echoing what
        # the handler hoped for.
        detail = self.remote()
        self.assertEqual(detail["live"]["state"], "idle", detail["live"])
        self.assertEqual(detail["persisted"]["state"], "idle", detail["persisted"])
        self.assertEqual(detail["live"]["activity"], "")
        self.assertEqual(detail["live"]["activity_state"], "")
        self.assertEqual(detail["live"]["pending_approval_details"], [])

    def test_the_envelope_is_the_specs_cancel_response(self):
        """`status` and `dropped` are `CancelResponse`'s two documented keys.

        The status word is the schema's own default (`"ok"`); there is no other
        value the spec gives this path, so there is nothing else to assert.
        `dropped` must be an OBJECT even when nothing was dropped — the spec's
        "keys are omitted when not observable" describes an empty object, not an
        absent one, and a caller that has to test for a missing key is a caller
        that cannot tell "nothing dropped" from "old server".
        """
        self.seed(state="thinking")
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "ok")
        self.assertIsInstance(body["dropped"], dict)
        self.assertEqual(body["dropped"], {},
                         "a plain busy cancel dropped no pending work")
        self.assertTrue(body["changed"], "the turn really ended")

    def test_both_surfaces_cancel_their_own_kind(self):
        """Criterion 1: `/route/` and the console twin, each on its own kind.

        Turnstone splits per-session calls by kind: an interactive session lives
        behind the routing proxy, a coordinator on the console. A handler
        implemented on only one surface would 404 every session of the other
        kind — and the addon starts interactive sessions, so the missing one
        would be the one that is always used.
        """
        self.seed(kind="interactive", ws_id="ws-route", state="thinking")
        status, body = self.cancel(ws_id="ws-route", surface="route")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "idle")

        self.seed(kind="coordinator", ws_id="ws-console", state="thinking")
        status, body = self.call(
            "POST", "/v1/api/workstreams/ws-console/cancel", {}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "idle")
        self.assertEqual(self.remote("ws-console")["live"]["state"], "idle")

    def test_the_transcript_is_untouched(self):
        """A cancel ends a turn; it does not un-say what was already said.

        No row is appended and none is removed — the mock leaves no cancellation
        marker, because it has no live generation that could be interrupted
        mid-row (1.8.3's history mentions markers appearing "when present").
        """
        self.seed(state="thinking", messages=[
            {"role": "user", "content": "reconcile Q4"},
            {"role": "assistant", "content": "working on it"},
        ])
        before = self.remote()["messages"]
        self.cancel()
        after = self.remote()["messages"]
        self.assertEqual([row["content"] for row in after],
                         [row["content"] for row in before])
        self.assertEqual(len(after), 2)


class TestTheQueueDiesWithTheTurn(MockServerCase):
    """Criterion 2's second half, and the README's labelled assumption."""

    def test_a_held_message_is_dropped_and_reported(self):
        """**Unverified against a real server** — see the README divergence row.

        1.8.3 says nothing about a held interjection queue on the cancel path.
        The conservative reading is taken: the queue dies with the turn it was
        queued behind, rather than surviving to be delivered by a turn that no
        longer exists. What matters for the client is that the loss is REPORTED
        in `CancelResponse.dropped` instead of only being discoverable by
        polling, so the UI can say "that message was not sent".
        """
        self.seed(state="thinking", meta={"force_queued": True})
        status, body = self.call(
            "POST", "/v1/api/route/workstreams/ws-1/send", {"message": "also Q4"}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "queued", body)
        held_id = body["msg_id"]
        self.assertEqual(len(state.STORE.queue("ws-1")), 1, "the send was held")

        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["queued"], [], "the queue is gone")
        self.assertEqual(
            [entry["msg_id"] for entry in body["dropped"].get("queued", [])],
            [held_id],
            "the dropped message is named, so the caller learns what it lost",
        )
        self.assertEqual(state.STORE.queue("ws-1"), [])
        self.assertEqual(self.remote()["live"]["state"], "idle")

    def test_a_dropped_message_is_never_delivered_by_a_later_release(self):
        """The half that would otherwise be invisible: a cancelled queue must
        not land afterwards, or `dropped` would be a lie the transcript corrects."""
        self.seed(state="thinking", meta={"force_queued": True})
        self.call("POST", "/v1/api/route/workstreams/ws-1/send", {"message": "also Q4"})
        self.cancel()
        status, body = self.call(
            "POST", "/v1/api/admin/mock/queue/ws-1/release", {}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["released"], 0, "nothing was left to release")
        self.assertEqual(len(self.remote()["messages"]), 0,
                         "the cancelled message never became a transcript row")


class TestParkedOnAnApproval(MockServerCase):
    """Criterion: `pending_approval_details` behaviour is explicit and tested.

    This half is SPEC'D, not assumed: the coordinator path's own description says
    a cancel *"resolves every pending approval cycle"*. Resolving is not
    approving — nothing is resumed and no decision is recorded — the cycles
    simply stop being pending, which is exactly what the sentence says.
    """

    def test_cancel_clears_the_approval_and_leaves_attention(self):
        self.seed(state="attention", pending_approval_details=[{
            "cycle_id": "cycle-5961-1",
            "tool_calls": [{"name": "odoo_write", "arguments": "{}"}],
        }])
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "idle")
        self.assertEqual(body["pending_approval_details"], [])
        self.assertEqual(
            [c["cycle_id"] for c in body["dropped"].get("approvals", [])],
            ["cycle-5961-1"],
            "the resolved cycle is named in the dropped snapshot",
        )
        detail = self.remote()
        self.assertEqual(detail["live"]["pending_approval_details"], [])
        self.assertEqual(detail["live"]["state"], "idle")

    def test_every_pending_cycle_goes_not_just_the_first(self):
        """"resolves every pending approval cycle" — all of them.

        `resolve_approval` deliberately resolves exactly ONE (a person answers one
        prompt per click). A cancel is the opposite: the turn they belonged to is
        gone, so a rule that left the second one pending would leave the chat
        showing an approval card for work that will never run.
        """
        pending = [
            {"cycle_id": "cycle-a", "tool_calls": [{"name": "a", "arguments": "{}"}]},
            {"cycle_id": "cycle-b", "tool_calls": [{"name": "b", "arguments": "{}"}]},
        ]
        self.seed(state="attention", pending_approval_details=pending)
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["pending_approval_details"], [])
        self.assertEqual(
            sorted(c["cycle_id"] for c in body["dropped"]["approvals"]),
            ["cycle-a", "cycle-b"],
        )


class TestTheAwkwardStates(MockServerCase):
    """Idle, error, closed, and a missing id — each decided, not fallen into."""

    def test_cancel_on_an_idle_session_is_a_no_op_that_still_answers_ok(self):
        """**Assumption:** `CancelResponse` has no `not_running` vocabulary.

        Unlike `DELETE .../send`, whose two 200s (`removed`/`not_found`) the spec
        names, `CancelResponse` declares only `status` with the default `"ok"`.
        So a second cancel — a double click, two open tabs — answers `ok` too.
        The request's intent ("end the turn") is satisfied: there is no turn. The
        state is left alone rather than being re-written, so a test can tell
        "nothing moved" from "it moved to idle again".
        """
        self.seed(state="idle")
        before = state.STORE.get("ws-1")["updated_at"]
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["state"], "idle")
        self.assertEqual(body["dropped"], {}, "nothing was there to drop")
        self.assertFalse(body["changed"], "nothing was there to change")
        self.assertEqual(state.STORE.get("ws-1")["updated_at"], before,
                         "an idle cancel writes nothing at all")

    def test_an_error_session_is_not_revived_by_a_cancel(self):
        """`error` means the last turn ALREADY ended. There is nothing to stop,
        and flipping it to `idle` would be the mock claiming a recovery nobody
        asked for — so the state is left as the failure left it."""
        self.seed(state="error")
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "error")
        self.assertEqual(self.remote()["live"]["state"], "error")

    def test_a_closed_session_is_left_closed(self):
        """`closed` is terminal. The mock's close path is still a stub, so a
        closed session is seeded; cancelling one must not quietly reopen it."""
        self.seed(state="closed")
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "closed")
        self.assertEqual(self.remote()["live"]["state"], "closed")

    def test_an_unknown_workstream_is_404(self):
        status, body = self.cancel(ws_id="ws-nope")
        self.assertEqual(status, 404, body)
        self.assertIn("not found", body["error"])

    def test_the_wrong_surface_for_the_kind_is_404(self):
        """The split `resolve_session` enforces: a coordinator is not served by
        the routing proxy, and an interactive session is not served by console."""
        self.seed(kind="coordinator", ws_id="ws-coord", state="thinking")
        status, body = self.cancel(ws_id="ws-coord", surface="route")
        self.assertEqual(status, 404, body)

        self.seed(kind="interactive", ws_id="ws-int", state="thinking")
        status, body = self.call(
            "POST", "/v1/api/workstreams/ws-int/cancel", {}
        )
        self.assertEqual(status, 404, body)


class TestTheBody(MockServerCase):
    """`CancelRequest` is `{"force": <bool>}` and nothing is required."""

    def test_no_body_at_all_is_accepted(self):
        """The coordinator path declares `required: false`, and the proxy's
        required body is read as `{}` — the addon's own client sends `{}`."""
        self.seed(state="thinking")
        status, body = self.call("POST", "/v1/api/route/workstreams/ws-1/cancel")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "idle")

    def test_force_true_is_accepted_and_recorded(self):
        """`force` retires a stuck worker "immediately"; this server has no
        worker and no cooperative phase, so both modes land on the same end
        state. It is echoed in `dropped` so a test can see which mode it asked
        for rather than having to guess from an identical answer."""
        self.seed(state="thinking")
        status, body = self.cancel(body={"force": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "idle")
        self.assertTrue(body["force"])

    def test_force_must_be_a_boolean(self):
        """`"force": "true"` is a string, and reading it as truthy would be the
        mock accepting a body the real server refuses (the route path declares
        400)."""
        self.seed(state="thinking")
        status, body = self.cancel(body={"force": "true"})
        self.assertEqual(status, 400, body)
        self.assertIn("true or false", body["error"])
        self.assertEqual(state.STORE.get("ws-1")["state"], "thinking",
                         "a refused request changes nothing")

    def test_a_malformed_json_body_is_400(self):
        self.seed(state="thinking")
        request = urllib.request.Request(
            self.base + "/v1/api/route/workstreams/ws-1/cancel",
            data=b"{not json",
            method="POST",
            headers={"Authorization": "Bearer cancel-token",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                status, body = response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            status, body = exc.code, json.loads(exc.read() or b"{}")
        self.assertEqual(status, 400, body)
        self.assertIn("invalid JSON", body["error"])


class TestOffByDefault(MockServerCase):
    """Criterion 4: nothing that does not call cancel changes behaviour."""

    def test_a_send_after_an_armed_session_still_works_normally(self):
        """An unarmed session's send is `ok` and appends two rows, exactly as
        before — the cancel handler existing cannot change that, and this is the
        cheap assertion that says so."""
        self.seed(state="idle")
        status, body = self.call(
            "POST", "/v1/api/route/workstreams/ws-1/send", {"message": "hi"}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(len(body["turns"]), 2)

    def test_the_flag_is_a_boolean_not_the_leftover_string(self):
        """`changed` must be a BOOLEAN even when the only thing that moved was a
        stale activity string.

        A `bool(a) or b or c` chain returns the first TRUTHY OPERAND, not `True`,
        so an idle session holding "Reading invoice lines" reported
        `changed: "Reading invoice lines"` — truthy, and therefore invisible to
        every `assertTrue`. It was found by probing this exact case. The assertion
        is `is True` rather than `assertTrue` on purpose: that is the difference
        the bug lived in.
        """
        self.seed(state="idle", activity="Reading invoice lines",
                  activity_state="thinking")
        status, body = self.cancel()
        self.assertEqual(status, 200, body)
        self.assertIs(body["changed"], True)
        self.assertEqual(body["activity"], "", "the stale string is gone")
        self.assertEqual(body["activity_state"], "")

    def test_cancel_does_not_run_unless_it_is_called(self):
        """A session nobody cancels keeps its state and its held queue.

        The opposite request, asserted absent: implementing the handler must not
        make any other path start ending turns.
        """
        self.seed(state="thinking", activity="Reading invoice lines",
                  meta={"force_queued": True})
        self.call("POST", "/v1/api/route/workstreams/ws-1/send", {"message": "x"})
        self.assertEqual(state.STORE.get("ws-1")["state"], "thinking")
        self.assertEqual(len(state.STORE.queue("ws-1")), 1)


class TestTheRouteTable(MockServerCase):
    """The live table a person is told to check when a path answers 501."""

    def test_cancel_reports_implemented_on_both_surfaces(self):
        status, body = self.call("GET", "/v1/api/admin/mock/routes")
        self.assertEqual(status, 200, body)
        routes = [r for r in body["routes"]
                  if r["method"] == "POST" and r["path"].endswith("/cancel")]
        self.assertEqual(len(routes), 2, routes)
        for route in routes:
            self.assertTrue(route["implemented"],
                            "%s still answers 501: %r" % (route["path"], route))
            self.assertIsNone(route["owner"],
                              "an implemented path must not still name an owner")

    def test_stubs_still_exist_so_implemented_still_measures_something(self):
        """If `reserved()` stopped marking anything, every path would report
        itself implemented and the check above would pass for the wrong reason.
        `retry` and `close` really are still stubs."""
        status, body = self.call("GET", "/v1/api/admin/mock/routes")
        self.assertEqual(status, 200, body)
        stubs = [r for r in body["routes"] if not r["implemented"]]
        self.assertTrue(stubs, "every path reports implemented: %r" % (body,))
        self.assertTrue(
            [r for r in stubs if r["path"].endswith("/retry")],
            "retry should still be a stub: %r" % (stubs,),
        )


if __name__ == "__main__":
    unittest.main()
