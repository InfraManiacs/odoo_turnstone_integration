"""An idempotent READ survives a transient 404; nothing else retries at all.

WHY THIS FILE EXISTS

`GET /cluster/ws/{id}/detail` answering 404 is not proof the workstream is gone.
Through the route proxy it also means a routing/ownership miss for a node that
does not host the row — "Transparent retry on 404 (at most once) … can heal on
one retry" (`console/server.py:2973-2981`, OTI-5964) — and it is the console's
deliberately identical body for a row the caller may not see. Before this ticket
`TurnstoneClient._request()` raised `TurnstoneNotFound` on the FIRST 404, and
`turnstone_session._sync_from_server()` answers `TurnstoneNotFound` by clearing
the mirrored transcript. So one transient blip wiped the conversation the user
came to read (OTI-5729, decision 004).

The fix is in the client, and only in the client: a `GET` is attempted up to
`RETRY_ATTEMPTS` (3) times with `RETRY_BACKOFF_SECONDS` (0.5 s, 1.5 s) between
attempts, on a 404 or a `urllib.error.URLError`; `TurnstoneNotFound` is raised
only when the last attempt also failed. Every POST is single-shot, always — a
retried send is a duplicate message, a retried approve is a second decision.
401/403/409/5xx and a non-JSON body are statements rather than blips and raise
on the first attempt, exactly as before.

WHAT THESE CASES ASSERT, AND WHY THEY ASSERT IT THERE

Every case drives a REAL `TurnstoneClient` against a scripted transport that
records each attempt, rather than counting calls inside the client: the claim is
"how many requests reached the server", so the assertion belongs where the
request lands. The transport answers in the same shapes `urllib.request.urlopen`
produces — an `HTTPError` for a status, a `URLError` for a transport that never
got an answer — so the client's own classification runs unmodified.

`TurnstoneClient._sleep` — the one seam where a retry waits — is replaced by a
recorder while a case runs, so the cases can assert the backoff SCHEDULE (0.5 s
then 1.5 s) without spending the 2 s per failing read the real schedule costs,
and without letting a test that fails to retry pass by simply not waiting. The
patch is entered and left per case (or per sub-case), and never with
`patch.stopall()` — that would also stop the base fixture's network pin and
leave a later test talking to a real host. It patches that one method rather
than `time.sleep`, which is process-wide: freezing it would also freeze the
fixture's own timeouts.

NOT COVERED HERE

The session layer's response to `TurnstoneNotFound` (`_record_remote_gone`, the
archive read path, revive-on-send) is unchanged by this ticket and is tested
where it lives (`test_durability`, `test_archive_read_path`,
`test_session_revive`). This file stops at the exception boundary: what the
client hands its caller, and how many attempts it took to do it.
"""

import io
import json
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.turnstone_integration.models import turnstone_client
from odoo.addons.turnstone_integration.models.turnstone_client import (
    RETRY_ATTEMPTS,
    RETRY_BACKOFF_SECONDS,
    TurnstoneClient,
    TurnstoneConflict,
    TurnstoneError,
    TurnstoneNotFound,
)

#: A detail payload in the shape the real endpoint answers with, so a successful
#: retry returns something a caller could actually render.
DETAIL = {
    "persisted": {"ws_id": "ws-1", "state": "idle", "kind": "interactive"},
    "live": {"state": "idle", "tool_calls": 0, "tokens": 0, "context_ratio": 0.0},
    "messages": [
        {"role": "user", "content": "turn 0"},
        {"role": "assistant", "content": "turn 1"},
    ],
}

#: The literal token every case is given, so "did it reach a log line" can be
#: answered by searching for it rather than by pattern-matching a shape.
TOKEN = "retry-test-token-0123456789"


class ScriptedTransport:
    """`urllib.request.urlopen` answering from a script and recording attempts.

    Each script entry is one answer, consumed in order:

    * a ``dict`` / ``list`` — a 200 with that JSON body;
    * ``("status", code)`` — an `HTTPError` with that status;
    * ``("json", text)`` — a 200 whose body is not JSON (a proxy's HTML page);
    * ``("url", reason)`` — a `URLError`, the shape of a transport that never
      reached the server.

    A case scripts one answer more than a passing client would use, so a client
    that under-retries fails with "the script ran out" rather than by re-serving
    an earlier answer and looking like it worked.
    """

    def __init__(self, *script):
        self.script = list(script)
        self.requests = []

    def __call__(self, request, *args, **kwargs):
        self.requests.append(request)
        if not self.script:
            raise AssertionError(
                "the client made more attempts than the case scripted; the last "
                "request was %s %s"
                % (request.get_method(), getattr(request, "full_url", request))
            )
        answer = self.script.pop(0)
        if isinstance(answer, (dict, list)):
            return io.BytesIO(json.dumps(answer).encode())
        kind, value = answer
        if kind == "status":
            raise urllib.error.HTTPError(
                getattr(request, "full_url", str(request)), value,
                "scripted", {}, io.BytesIO(b'{"error": "scripted"}'),
            )
        if kind == "json":
            return io.BytesIO(value.encode())
        if kind == "url":
            raise urllib.error.URLError(value)
        raise AssertionError("unknown scripted answer %r" % (answer,))

    # -- reading what arrived ---------------------------------------------

    def methods(self):
        return [request.get_method() for request in self.requests]


@tagged("post_install", "-at_install")
class TestRetryOnTransient404(TransactionCase):
    """Decision 004's client half: retry the read, never the write."""

    def setUp(self):
        super().setUp()
        self.client = TurnstoneClient("http://turnstone.invalid", TOKEN)
        #: Every sleep the client asked for while the case ran, in order.
        self.sleeps = []

    def _sleep(self, seconds):
        """The recorder installed at the client's own wait seam."""
        self.sleeps.append(seconds)

    @contextmanager
    def _patched(self, transport):
        """Patch the transport and the client's `_sleep`, so the wait is observable.

        `_sleep` is `turnstone_client.TurnstoneClient._sleep`, not `time.sleep`: a
        patch on the `time` module is process-wide and would also freeze the
        fixture's own timeouts and any other thread's waiting. The seam is one
        method on the class under test, so what this records is exactly what that
        client waited.
        """
        with patch("urllib.request.urlopen", transport), \
                patch.object(TurnstoneClient, "_sleep", self._sleep):
            yield

    # -- the bounds themselves --------------------------------------------

    def test_the_bounds_are_the_decisions_bounds(self):
        """Criterion 1: 3 attempts total, 0.5 s then 1.5 s.

        Named here rather than only exercised below, because a case that
        happened to retry twice would still pass an assertion written as "some
        retries happened". The numbers are the decision, so they are pinned.
        """
        self.assertEqual(RETRY_ATTEMPTS, 3, "the first try plus 2 retries")
        self.assertEqual(
            RETRY_BACKOFF_SECONDS, (0.5, 1.5),
            "the backoff is the decision's schedule, not a guess",
        )
        self.assertEqual(
            len(RETRY_BACKOFF_SECONDS), RETRY_ATTEMPTS - 1,
            "one sleep per failed attempt except the last, which has nothing "
            "left to wait for",
        )

    # -- criterion 1 + 2: a GET heals, a GET that never heals raises last ---

    def test_a_detail_read_whose_first_404_heals_returns_the_server_s_answer(self):
        """Criterion 2: a 404 that heals on attempt 2 is not an expiry.

        This is the exact shape OTI-5729 reports: the route proxy answers 404
        once because the node it picked does not host the workstream, the next
        attempt reaches the node that does, and the conversation is served. The
        client must return that answer — not raise — or the session layer clears
        a transcript Turnstone still has.
        """
        transport = ScriptedTransport(("status", 404), DETAIL)
        with self._patched(transport):
            detail = self.client.session_detail("ws-1")

        self.assertEqual(detail, DETAIL, "the healed response must reach the caller whole")
        self.assertEqual(len(transport.requests), 2, "one retry, not none and not two")
        self.assertEqual(self.sleeps, [0.5],
                         "the retry waits the first backoff step, not a different one")
        for request in transport.requests:
            self.assertEqual(request.get_method(), "GET")
            self.assertTrue(
                request.full_url.endswith("/detail?message_limit=200"),
                "the retry must ask the same question as the first attempt: %s"
                % request.full_url,
            )

    def test_a_detail_read_that_404s_every_time_raises_only_after_the_last_attempt(self):
        """Criterion 2: the 404 is believed only when every attempt answered it.

        The count is the assertion: a client that retried and then raised after
        two attempts would look identical to the caller, so the evidence that it
        was bounded at three has to come from the transport.
        """
        transport = ScriptedTransport(
            ("status", 404), ("status", 404), ("status", 404), DETAIL,
        )
        with self._patched(transport):
            with self.assertRaises(TurnstoneNotFound):
                self.client.session_detail("ws-1")

        self.assertEqual(len(transport.requests), 3, "3 attempts total, then give up")
        self.assertEqual(self.sleeps, [0.5, 1.5],
                         "the full backoff schedule ran, in order")
        self.assertTrue(transport.script, "a fourth attempt was not expected")

    def test_a_transport_failure_is_retried_and_can_heal(self):
        """Rule: `URLError` retries too — a reset connection is not an answer.

        Before this ticket a transport failure raised `TurnstoneError` on the
        first attempt, which a poller reads as "the server is unreachable" and
        which the chat cannot tell from a real fault. One retry makes a blip a
        blip.
        """
        transport = ScriptedTransport(("url", "connection reset"), DETAIL)
        with self._patched(transport):
            detail = self.client.session_detail("ws-1")

        self.assertEqual(detail, DETAIL)
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(self.sleeps, [0.5])

    def test_a_transport_failure_that_never_heals_still_raises_a_transport_error(self):
        """A gone network must not be reported as a gone workstream.

        The distinction is the whole reason the session layer may act on
        `TurnstoneNotFound` and nothing else: exhausting the retries on
        `URLError` has to raise the transport error it always did, or a dead
        network would clear every transcript.
        """
        transport = ScriptedTransport(
            ("url", "connection reset"), ("url", "connection reset"),
            ("url", "connection reset"), DETAIL,
        )
        with self._patched(transport):
            with self.assertRaises(TurnstoneError) as caught:
                self.client.session_detail("ws-1")

        self.assertNotIsInstance(
            caught.exception, TurnstoneNotFound,
            "an unreachable server is not evidence about the workstream",
        )
        self.assertIn("Cannot reach Turnstone", str(caught.exception))
        self.assertEqual(len(transport.requests), 3)
        self.assertEqual(self.sleeps, [0.5, 1.5])

    # -- criterion 3: no POST is ever retried ------------------------------

    def test_a_send_that_404s_is_attempted_exactly_once(self):
        """The case the ticket names: a send is a side effect, so one attempt.

        A retry here is a duplicate message on a workstream that might have
        accepted the first one — the exact duplication shape the launch and
        send tickets exist to prevent.
        """
        transport = ScriptedTransport(("status", 404), DETAIL)
        with self._patched(transport):
            with self.assertRaises(TurnstoneNotFound):
                self.client.send("ws-1", "hello")

        self.assertEqual(len(transport.requests), 1, "a POST reached the server once")
        self.assertEqual(transport.methods(), ["POST"])
        self.assertEqual(self.sleeps, [], "a send must not even wait for a retry")

    def test_a_send_whose_transport_fails_is_attempted_exactly_once(self):
        """And the other 404-adjacent failure: a reset connection on a POST.

        The message may have arrived, so retrying it is the duplicate. The
        client cannot know, and must not guess by resending.
        """
        transport = ScriptedTransport(("url", "connection reset"), DETAIL)
        with self._patched(transport):
            with self.assertRaises(TurnstoneError):
                self.client.send("ws-1", "hello")

        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(self.sleeps, [])

    def test_every_write_method_is_single_shot(self):
        """Criterion 3: send, cancel, approve, cancel_queued — and the rest.

        Each is driven once with a 404 behind it, and each must have made one
        request. A bound added to `_request` for every verb — the tempting
        version of this fix — fails here for all of them at once.

        A coordinator's write goes to `/workstreams/...` rather than
        `/route/workstreams/...`, so both prefixes are covered: the retry is a
        decision about the method, and it must not leak back in on either
        surface.
        """
        writes = [
            ("send", "POST", lambda c: c.send("ws-1", "hello")),
            ("cancel", "POST", lambda c: c.cancel("ws-1")),
            ("cancel coordinator", "POST",
             lambda c: c.cancel("ws-c", kind="coordinator")),
            ("approve", "POST",
             lambda c: c.approve("ws-c", True, kind="coordinator")),
            # `cancel_queued` is a DELETE, not a POST: the queue entry is
            # dropped by id, and a retried DELETE is a second "not_found" the
            # user did not ask for. Named so this case cannot drift into
            # asserting "everything is POST" and silently skip it.
            ("cancel_queued", "DELETE", lambda c: c.cancel_queued("ws-1", "msg-1")),
            ("rewind", "POST", lambda c: c.rewind("ws-1", turns=1)),
            ("close", "POST", lambda c: c.close("ws-1")),
            ("retry", "POST", lambda c: c.retry("ws-1")),
        ]
        for label, verb, call in writes:
            with self.subTest(method=label):
                # Per sub-case, not per case: the recorder is shared, and the
                # previous sub-case's sleeps would otherwise make a retried
                # write look like it never waited.
                self.sleeps = []
                transport = ScriptedTransport(("status", 404), DETAIL)
                with self._patched(transport):
                    with self.assertRaises(TurnstoneError):
                        call(self.client)
                self.assertEqual(
                    len(transport.requests), 1,
                    "%s was attempted %d times; a write is single-shot"
                    % (label, len(transport.requests)),
                )
                self.assertEqual(transport.methods(), [verb], label)
                self.assertEqual(self.sleeps, [], label)

    # -- criterion 4: statements are not blips -----------------------------

    def test_401_403_409_and_5xx_raise_on_the_first_attempt(self):
        """Criterion 4: the statuses that mean something raise immediately.

        401/403 is about the token, 409 about the resource's existence, 5xx
        about the server — none of them can heal by asking again inside the same
        two seconds, and retrying a 401 would hammer an auth wall three times per
        poll.

        The 404 row is the contrast: the one status that *is* retried, asserted
        here so the two columns cannot drift apart.
        """
        cases = [
            (401, TurnstoneError, "rejected the API token"),
            (403, TurnstoneError, "rejected the API token"),
            (404, TurnstoneNotFound, "no such resource"),
            (409, TurnstoneConflict, "already has this resource"),
            (500, TurnstoneError, "HTTP 500"),
            (502, TurnstoneError, "HTTP 502"),
            (503, TurnstoneError, "HTTP 503"),
        ]
        for code, expected, fragment in cases:
            with self.subTest(code=code):
                self.sleeps = []
                attempts = RETRY_ATTEMPTS if code == 404 else 1
                transport = ScriptedTransport(
                    *([("status", code)] * attempts), DETAIL
                )
                with self._patched(transport):
                    with self.assertRaises(expected) as caught:
                        self.client.session_detail("ws-1")
                self.assertIn(fragment, str(caught.exception))
                self.assertEqual(
                    len(transport.requests), attempts,
                    "HTTP %s must be attempted %d time(s)" % (code, attempts),
                )
                self.assertEqual(
                    len(self.sleeps), attempts - 1,
                    "HTTP %s must wait %d time(s)" % (code, attempts - 1),
                )

    def test_a_non_json_body_is_not_retried(self):
        """A proxy's HTML page is a wrong-URL problem, not a blip.

        Asking the same wrong URL three times spends two seconds to arrive at
        the same answer, and the message ("is the URL pointing at the Turnstone
        console?") is the actionable one.
        """
        transport = ScriptedTransport(("json", "<html>not here</html>"), DETAIL)
        with self._patched(transport):
            with self.assertRaises(TurnstoneError) as caught:
                self.client.session_detail("ws-1")

        self.assertIn("non-JSON", str(caught.exception))
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(self.sleeps, [])

    # -- the log still says what happened, without the token ---------------

    def test_each_retry_is_logged_by_attempt_and_without_the_token(self):
        """The retry line names the attempt and the method, never the secret.

        One warning per attempt, saying which attempt, is how a person reading
        the log can tell "one blip, healed" from "the console is down". The line
        is built from the path and the failure's shape only — the body, which is
        where an echoed `Authorization` header would be, is not repeated.
        """
        logger_name = "odoo.addons.turnstone_integration.models.turnstone_client"
        transport = ScriptedTransport(
            ("status", 404), ("status", 404), ("status", 404), DETAIL,
        )
        with self._patched(transport):
            with self.assertLogs(logger_name, level="WARNING") as captured:
                with self.assertRaises(TurnstoneNotFound):
                    self.client.session_detail("ws-1")

        logged = "\n".join(captured.output)
        self.assertNotIn(TOKEN, logged, "the API token reached the retry line")
        self.assertIn("attempt 1 of 3", logged)
        self.assertIn("attempt 2 of 3", logged)
        self.assertNotIn("attempt 3 of 3", logged,
                         "the last attempt has no retry to announce")
        self.assertIn("HTTP 404", logged)
        self.assertIn("/cluster/ws/ws-1/detail", logged,
                      "the path is how a person knows which call failed")
