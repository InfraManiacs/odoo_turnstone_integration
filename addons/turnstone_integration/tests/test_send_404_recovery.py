"""A send 404 with a surviving row is a recoverable failure, not a dead end (OTI-6484).

The incident (`discoveries/2026-12-08-coordinator-not-found-404.md`): Turnstone's
console answers `POST …/send` on a workstream whose in-memory coordinator was
evicted or lost in a restart with a durable `404 {"error": "coordinator not
found"}` — while `GET …/detail` still returns 200 with the row, transcript and
config intact. Before OTI-6484 that was a dead end: the client raised "the
session may have been deleted on the server" (false — nothing was deleted), the
200 detail meant `_record_remote_gone()` never fired, the session stayed `idle`,
and the continuation ladder (`continue_once()`) — the one path that can rebuild
the session — was never reached.

What `_send_404()` must do instead, per the ticket:

* verify with one cheap detail GET;
* **row persisted** -> run the continuation ladder and deliver the message to
  the row it names — a `/send` carrying the user's text to the new row's
  workstream on a revive (OTI-6487: before that fix the payload said "landed"
  and no send ever happened) — with a message that never says "deleted";
* **row really gone** -> keep today's behaviour: the original 404 raises;
* log the branch at WARNING with the workstream id and the detail's verdict.

These are unit-level tests with a stubbed client (no Docker here, so
`scripts/test-odoo.sh` cannot run them); the client's 404 and the 200 detail are
mocked, exactly as the ticket asks.
"""

from unittest.mock import patch

from odoo import fields

from odoo.addons.turnstone_integration.models.turnstone_client import (
    TurnstoneClient,
    TurnstoneError,
    TurnstoneNotFound,
)
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


class _Stub(TurnstoneClient):
    """A canned client that records calls and answers a send with a 404.

    Subclasses the real client (as `test_send_idempotency.StubClient` does) so
    the session code exercises the real interface; only the two calls the fix
    makes — the send and the follow-up detail — are answered here.
    """

    def __init__(self, detail=None):
        self._detail = detail
        self.calls = []

    def send(self, ws_id, message, kind=None):
        self.calls.append(("send", ws_id, message))
        raise TurnstoneNotFound(
            "Turnstone has no such resource (HTTP 404 on /workstreams/%s/send). "
            "The session may have been deleted on the server." % ws_id
        )

    def session_detail(self, ws_id):
        self.calls.append(("session_detail", ws_id))
        if isinstance(self._detail, Exception):
            raise self._detail
        return self._detail

    def called(self, name):
        return [c for c in self.calls if c[0] == name]

    @staticmethod
    def persisted_detail(state="idle"):
        """The detail the incident's session answers: 200, row present, live gone."""
        return {
            "persisted": {"ws_id": "ws-dead", "state": state,
                          "kind": "coordinator", "node_id": "console"},
            # `live` is null in the incident: the coordinator is out of memory.
            "live": None,
            "messages": [{"role": "user", "content": "old turn"}],
        }


class _ReviveStub(_Stub):
    """The stub for the revive case: a working client for the NEW row.

    The dead workstream still 404s on send; the revived row (`ws-revived`) gets
    a healthy send and a detail its sync can apply — everything except the row
    the incident killed behaves normally.
    """

    ALIVE_DETAIL = {
        "persisted": {"ws_id": "ws-revived", "state": "thinking",
                      "kind": "coordinator", "node_id": "console"},
        "live": {"state": "thinking", "tool_calls": 0, "tokens": 0,
                 "context_ratio": 0.0},
        "messages": [{"role": "user", "content": "old turn"}],
    }

    def send(self, ws_id, message, kind=None):
        self.calls.append(("send", ws_id, message))
        if ws_id == "ws-dead":
            raise TurnstoneNotFound(
                "Turnstone has no such resource (HTTP 404 on /workstreams/%s/send). "
                % ws_id
            )
        return {"status": "ok"}

    def session_detail(self, ws_id):
        self.calls.append(("session_detail", ws_id))
        if ws_id == "ws-dead":
            return _Stub.persisted_detail()
        if ws_id == "ws-revived":
            return dict(self.ALIVE_DETAIL)
        return _Stub.persisted_detail()


@tagged("post_install", "-at_install")
class TestSend404Recovery(TransactionCase):
    """`_send_404()`: check the 404 against the detail, then recover or keep it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Stub Turnstone",
            "base_url": "http://stub.invalid",
            "api_token": "stub-token",
            "is_default": True,
        })

    def _session(self, **vals):
        return self.env["turnstone.session"].create(dict(
            {"name": "Dead coordinator", "connection_id": self.connection.id,
             "ws_id": "ws-dead", "kind": "coordinator"},
            **vals
        ))

    def _archive(self, body="old turn", seq=0, session=None):
        """Plant one archived turn, on the sync's own path (OTI-6487 cleanup).

        Field-for-field the shape `test_session_revive.py`'s `_archive` uses —
        `ws_id`, `session_name`, `connection_id` and `body_bytes` included — so
        this file's fixtures agree with the rest of the suite's.
        """
        session = session or self.session
        return self.env["turnstone.turn"].create({
            "session_id": session.id,
            "ws_id": session.ws_id or False,
            "session_name": session.name,
            "connection_id": self.connection.id,
            "observed_seq": seq,
            "role": "user",
            "body": body,
            "body_bytes": len(body.encode()),
        })

    def _patched(self, client):
        return patch.object(type(self.connection), "_client",
                            lambda self, timeout=None: client)

    # -- the incident: send 404s, detail 200s with a persisted row -----------

    def test_a_persisted_row_goes_to_the_continuation_ladder(self):
        """The dead end is gone: the send's 404 lands on the ladder, once.

        `_try_resume` answers `unsupported_kind` for a coordinator on its
        existing workstream (the console create endpoint takes no `resume_ws`,
        OTI-5939) and there is no archived transcript here, so the ladder ends
        `impossible` — but the POINT of this test is the route: the 404 no
        longer dead-ends, `continue_once()` ran, and the user was told the
        truth instead of "may have been deleted".
        """
        session = self._session()
        client = _Stub(detail=_Stub.persisted_detail())
        with self._patched(client):
            with self.assertRaises(UserError) as caught:
                session.action_send("hello")
        self.assertEqual(len(client.called("session_detail")), 1,
                         "the 404 must be checked with exactly one detail GET")
        message = str(caught.exception)
        self.assertNotIn("deleted", message.lower(),
                         "the message must not claim the session was deleted — "
                         "the row survives (OTI-6484)")
        self.assertIn("new conversation", message.lower(),
                         "the ladder's impossible reason must offer a way "
                         "forward, not just a refusal")

    def test_a_persisted_row_with_an_archive_is_revived_and_the_message_delivered(self):
        """The full recovery: ladder revives, AND the user's message is sent.

        With archived turns, `continue_once()` revives from the archive; the
        new row's create carries the archive seed as its `initial_message`
        (decisions/002 §7.1), and OTI-6487 added the half that was missing:
        a SECOND send — a `/send` carrying "hello" to the NEW row's
        workstream — so the payload's `id` is the new row's AND the message
        actually arrived. Asserting only the id is what pinned the old
        false-delivery contract.
        """
        session = self._session()
        client = _ReviveStub()
        # The archived half of the ladder: one turn exists, so the revive applies.
        self._archive(session=session)

        created = []

        def fake_ensure_started(rec_self, first_message=None, **kwargs):
            created.append((rec_self.id, first_message))
            rec_self.sudo().write({
                "ws_id": "ws-revived", "state": "thinking",
                "last_activity": fields.Datetime.now(),
            })
            return rec_self

        with self._patched(client), \
                patch.object(type(session), "_ensure_started",
                             fake_ensure_started):
            result = session.action_send("hello")

        self.assertEqual(len(created), 1,
                         "the revived row's create carries the archived seed")
        self.assertNotEqual(created[0][1], "hello",
                            "the revive seeds its FIRST message from the archive; "
                            "the user's message is a separate delivery")
        self.assertEqual(result["id"], created[0][0],
                         "the payload names the row the message landed in")
        # The delivery itself (OTI-6487): a send to the NEW row's workstream,
        # carrying the user's text. This is the assertion the old test lacked.
        self.assertIn(
            ("send", "ws-revived", "hello"), client.calls,
            "the user's message must be delivered to the revived row's "
            "workstream — the payload claims it landed there",
        )

    def test_the_gone_warning_names_the_verdict(self):
        """Criterion 3: a 404 and a 200-without-a-row are different evidence.

        The "genuinely gone" WARNING must say WHICH the detail said, so the
        log does not blur "the workstream does not exist" into "it exists but
        describes no row".
        """
        session = self._session()
        logger = "odoo.addons.turnstone_integration.models.turnstone_session"

        class GoneStub(_Stub):
            def session_detail(self, ws_id):
                self.calls.append(("session_detail", ws_id))
                raise TurnstoneNotFound("no such workstream (HTTP 404)")

        with self._patched(GoneStub()), self.assertLogs(logger, level="WARNING") as logs:
            with self.assertRaises(TurnstoneNotFound):
                session.action_send("hello")
        joined = "\n".join(logs.output)
        self.assertIn("ws-dead", joined)
        self.assertIn("404", joined,
                      "the WARNING must name the detail's verdict: a 404 here")

        other = self._session(name="Also gone")
        with self._patched(_Stub(detail={"error": "workstream not found"})), \
                self.assertLogs(logger, level="WARNING") as logs2:
            with self.assertRaises(TurnstoneNotFound):
                other.action_send("hello")
        joined2 = "\n".join(logs2.output)
        self.assertIn("ws-dead", joined2)
        self.assertIn("200", joined2,
                      "the WARNING must name the detail's verdict: a 200 with "
                      "no persisted row reads differently from a 404")

    def test_a_genuinely_gone_row_keeps_today_s_behaviour(self):
        """A 404 on BOTH surfaces is the case the old message was written for."""
        session = self._session()

        class GoneStub(_Stub):
            def session_detail(self, ws_id):
                self.calls.append(("session_detail", ws_id))
                raise TurnstoneNotFound(
                    "Turnstone has no such resource (HTTP 404 on /cluster/ws/%s/detail)."
                    % ws_id
                )

        client = GoneStub()
        with self._patched(client):
            with self.assertRaises(TurnstoneNotFound) as caught:
                session.action_send("hello")
        self.assertIn("may have been deleted", str(caught.exception),
                      "the deleted-session message is accurate when the row "
                      "really is gone (OTI-6484 criterion 4)")

    def test_a_detail_that_carries_no_persisted_block_is_also_gone(self):
        """A 200 whose body describes no row is not evidence of a surviving row."""
        session = self._session()
        client = _Stub(detail={"error": "workstream not found"})
        with self._patched(client):
            with self.assertRaises(TurnstoneNotFound):
                session.action_send("hello")

    def test_a_detail_failure_is_not_read_as_gone_and_the_send_404_still_raises(self):
        """A 5xx on the check is evidence about the connection, not the session.

        The send's own 404 must still be the answer (it is durable and true),
        and the follow-up failure must not turn it into a revive of a session
        Turnstone may well still hold.
        """
        session = self._session()
        client = _Stub(detail=TurnstoneError("Turnstone returned HTTP 500"))
        with self._patched(client):
            with self.assertRaises(TurnstoneNotFound):
                session.action_send("hello")
        # No ladder ran: the row was not verified, so nothing was rebuilt.
        self.assertEqual(session.continuation_path, False)

    def test_the_branch_is_logged_at_warning_with_the_workstream_and_verdict(self):
        """The owner's complaint: "I'm not getting a detailed error log".

        The recoverable branch must leave one WARNING line naming the session,
        the workstream and what the detail said — not a single INFO.
        """
        session = self._session()
        client = _Stub(detail=_Stub.persisted_detail(state="idle"))
        # The logger is the model module's: `turnstone_session` (the class sets
        # no `_name`-based logger), the one `_send_404`'s WARNING goes to.
        with self._patched(client), self.assertLogs(
            "odoo.addons.turnstone_integration.models.turnstone_session",
            level="WARNING",
        ) as logs:
            with self.assertRaises(UserError):
                session.action_send("hello")
        joined = "\n".join(logs.output)
        self.assertIn("ws-dead", joined)
        self.assertIn("persisted", joined)

    def test_a_normal_send_never_pays_for_the_check(self):
        """No regression: a send that succeeds does no detail-check work.

        `_send_404` runs only on a 404, so a healthy send must show exactly one
        call (the send) and nothing else from this fix.
        """
        session = self._session()

        class OkStub(_Stub):
            def send(self, ws_id, message, kind=None):
                self.calls.append(("send", ws_id, message))
                return {"status": "ok"}

        client = OkStub(detail=_Stub.persisted_detail())
        with self._patched(client):
            session.action_send("hello")
        self.assertEqual(client.called("send"), [("send", "ws-dead", "hello")])
        self.assertEqual(client.called("session_detail"), [])