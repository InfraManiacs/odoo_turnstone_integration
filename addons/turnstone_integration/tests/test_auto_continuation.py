"""A message on an old conversation picks it up — once, automatically.

WHY THIS FILE EXISTS

OTI-5941 made the CHOOSER (`continue_conversation()`), OTI-5939 and OTI-5940
built the two rungs, and OTI-5942 made Send call the chooser before it sends.
None of that makes continuation *automatic* under real conditions, because a
chat is not one caller in one tab making one request:

* a user sends the same message twice (a slow first click, then Enter again);
* two tabs are open on the same conversation, both polling every 2 seconds;
* the browser retries a request it never saw the answer to;
* Odoo's own `service.model.retrying()` re-runs the whole handler after a
  serialisation failure, up to five times.

Each of those is a way to continue ONE conversation TWICE — two forks, or two
revived rows with the same archive replayed into both, and the user's message
delivered into whichever won. This file pins the four claims that make the
trigger safe rather than merely present:

1. **Automatic.** The first message on a closed or forgotten conversation
   continues it, with no second user step: `action_send()` runs the ladder and
   then delivers, in one request.
2. **One continuation.** Two attempts yield ONE act. The key is derived from
   the row and the workstream it is continuing from (§ `_continuation_key()`),
   the act takes a blocking per-session lock, and the second attempt ADOPTS the
   first's answer instead of starting again.
3. **No second session.** A retried request finds the row the first one made
   (`continuation_key`) and routes to it. Asserted as a row COUNT across the
   whole model, because a per-session assertion passes for the exact bug this
   exists to prevent: two conversation rows, each individually correct.
4. **Delivered exactly once.** The continuation names the row; the message goes
   to that row, once, and the request log proves a single `/send`.

WHAT IS *NOT* TESTED HERE, AND WHY

* **Real concurrency.** Every `TransactionCase` cursor shares one connection
  behind a re-entrant lock (`odoo/tests/test_cursor.py`), so two test cursors
  are never in flight at once and a "concurrent" case here would pass whatever
  the code did. That is `scripts/check-concurrency.py`'s job. What IS tested is
  every DECISION the fix makes, one call at a time: the key's derivation, the
  adoption lookup, the lock's presence and order, and the delivery target.
* **The rungs themselves.** `_try_resume()` is `test_session_resume.py`'s,
  `_revive_from_archive()`'s tiers are `test_session_revive.py`'s, and the
  chooser's ladder is `test_session_continuation.py`'s. This file drives them
  through `action_send()`/`continue_once()` and asserts only what the trigger
  adds.
* **The UI.** #5943 owns the narration and #5946 verifies it in a browser; no
  case here reads JavaScript.

THE ONE RULE THIS FILE ENFORCES ON ITSELF

Every "exactly once" claim is asserted on something OUTSIDE the code under
test — the mock's request log, the mock's workstream count, or a row count —
never on the value the code returned to say it did the right thing.
"""

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import TurnstoneTransactionCase

SESSION = "turnstone.session"


def _function_body(func):
    """A function's source WITHOUT its docstring and comments.

    The structural cases below assert on the ORDER of calls in a body. The
    docstrings of these methods name every call they make — that is what makes
    them worth reading — so searching the whole source would pass for a body
    that had been reordered into nonsense, and the case would be decoration.
    Comments are stripped for the same reason: a comment that mentions a call
    the code no longer makes would be the same lie in a different font.
    """
    import inspect
    import re
    import textwrap

    source = textwrap.dedent(inspect.getsource(func))
    # Drop the docstring: everything between the first `"""` and the next one.
    source = re.sub(r'^\s*(async\s+)?def\b.*?:\n', '', source, count=1)
    source = re.sub(r'^\s*("""|\'\'\').*?\1\n', '', source, count=1, flags=re.S)
    # Drop whole-line comments and inline comments (strings never contain `#`
    # in these bodies, and the calls asserted on are plain attribute paths).
    source = re.sub(r"(?m)^\s*#.*$", "", source)
    source = re.sub(r"\s+#[^\n'\"]*$", "", source)
    return source

#: Distinct logins from every other suite in this module, so sharing a database
#: with them cannot hit a unique-constraint surprise.
AUTO_OTHER = "auto-continuation-other"

#: Pinned workstream ids, so a fixture reads as the arrangement it is.
AUTO_CLOSED_WS = "ws-auto-closed"
AUTO_GONE_WS = "ws-auto-gone"
AUTO_LIVE_WS = "ws-auto-live"

#: A two-turn transcript: "the whole prior conversation" is a claim about more
#: than one row, and a replay seed needs something to replay.
AUTO_TRANSCRIPT = [
    {"role": "user", "content": "what changed this week?"},
    {"role": "assistant", "content": "two deploys and a rollback"},
]


class _AutoContinuationFixture(TurnstoneTransactionCase):
    """The arrangements every case needs, built once per class of behaviour."""

    def _closed_session(self, ws_id=AUTO_CLOSED_WS, **vals):
        """A session in the state a continuation is defined against.

        `state` is a mirror field a user may not set directly, so the fixture
        writes it with `sudo()`; everything else goes through the user's own
        environment, as `make_session` intends.
        """
        session = self.make_session(name="Old chat", ws_id=ws_id, **vals)
        session.sudo().write({"state": "closed"})
        return session

    def _archive(self, session, turns=None):
        """Plant archived turns through the one path there is.

        `turnstone.turn` refuses `write()` and `unlink()` for everyone, so the
        archive is append-only by construction; `create()` with `sudo()` is what
        the sync itself does.
        """
        Turn = self.env["turnstone.turn"].sudo()
        for turn in turns or AUTO_TRANSCRIPT:
            Turn.create({
                "session_id": session.id,
                "ws_id": session.ws_id or False,
                "session_name": session.name,
                "connection_id": self.connection.id,
                "observed_seq": turn.get("seq") or (AUTO_TRANSCRIPT.index(turn) + 1),
                "role": turn["role"],
                "body": turn["content"],
                "body_bytes": len(turn["content"].encode()),
            })
        return session

    def _session_count(self):
        return self.env[SESSION].sudo().search_count([])

    def _create_requests(self):
        """The workstream creates the mock received."""
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/workstreams/new")
        ]

    def _send_requests(self):
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/send")
        ]

    def _workstream_ids(self):
        return self.mock.workstream_ids()


# =====================================================================
# 1. AUTOMATIC: THE FIRST MESSAGE CONTINUES THE CONVERSATION
# =====================================================================


@tagged("post_install", "-at_install")
class TestAutomaticContinuation(_AutoContinuationFixture):
    """AC 1: no separate "reopen" step — the message IS the trigger."""

    def test_a_message_on_a_closed_conversation_continues_it(self):
        """The whole point of the ticket, in one call.

        Before this, a closed row refused the send outright ("This session is
        closed. Start a new one."), and the client had to run the continuation
        itself and route to whatever it answered. Now the send does both: the
        ladder runs, the message goes to the row it named, and the user typed
        nothing but the message.

        Asserted on the SESSION STATE rather than on a return value, because the
        return value of a send is a mirror payload and "the conversation is
        usable again" is a fact about the row.

        `closed` is the state that has to be GONE, not any particular state that
        has to replace it: the send writes `thinking` on its way out and then
        `sync_from_server()` applies the server's own answer for the fresh fork
        (`idle` on the mock), and pinning either one would be pinning which
        mirror pass happened last rather than whether the conversation can be
        talked to.
        """
        self.mock.seed_transcript(
            AUTO_CLOSED_WS, AUTO_TRANSCRIPT, state="closed",
        )
        session = self._closed_session()
        source_ws = session.ws_id

        session.action_send("and what about this week?")

        self.assertNotEqual(
            session.state, "closed",
            "the send left the session unusable, so the continuation it needs "
            "did not happen",
        )
        self.assertNotEqual(
            session.ws_id, source_ws,
            "the send did not fork the closed workstream, so the conversation "
            "was not continued",
        )
        self.assertEqual(session.continuation_path, "resumed")
        self.assertEqual(
            len(self._send_requests()), 1,
            "the message was not delivered — the continuation ran and the send "
            "did not follow it",
        )

    def test_a_message_on_a_forgotten_conversation_revives_it(self):
        """The second rung, reached by a send rather than by a button.

        `remote_gone` is the archived state (`_record_remote_gone`), and a send
        there used to fail with Turnstone's own 404. It now revives: a NEW row
        seeded from the archive, and the user's message delivered to THAT row.
        """
        session = self._closed_session(AUTO_GONE_WS)
        self._archive(session)
        session.sudo().write({"remote_gone": True})
        before = self._session_count()

        payload = session.action_send("carry on please")

        self.assertEqual(
            self._session_count(), before + 1,
            "a forgotten conversation was not revived: no new row was made",
        )
        landed = self.env[SESSION].sudo().browse(payload["id"])
        self.assertNotEqual(
            landed.id, session.id,
            "a revive must land on a NEW row — the original is the audit record",
        )
        self.assertEqual(landed.continued_from_id.id, session.id)
        self.assertEqual(landed.continuation_path, "revived")
        self.assertEqual(
            len(self._send_requests()), 1,
            "the user's message did not reach the revived conversation exactly "
            "once",
        )

    def test_a_conversation_that_cannot_continue_refuses_and_keeps_the_text(self):
        """`impossible` raises the chooser's own sentence; nothing is sent.

        The alternative — treating "neither rung applies" as "send anyway" —
        would post the message to a workstream Turnstone does not have, and the
        user would watch it fail after the composer had already cleared.
        """
        session = self._closed_session(AUTO_GONE_WS)
        session.sudo().write({"remote_gone": True})
        before = [(m.role, m.body) for m in session.message_ids]

        with self.assertRaises(UserError) as caught:
            session.action_send("hello?")

        self.assertIn("cannot be continued", str(caught.exception))
        self.assertEqual(
            self._send_requests(), [],
            "a conversation that cannot be continued still posted a message",
        )
        self.assertEqual(
            [(m.role, m.body) for m in session.message_ids], before,
            "a refused continuation changed the stored transcript",
        )

    def test_a_live_conversation_takes_the_unchanged_send_path(self):
        """The control: nothing extra runs for a session that needs nothing.

        Without this, "always continue before sending" would pass every case
        above and cost a probe on every message in every chat — the regression
        `test_session_resume.py` already warns about.
        """
        self.mock.seed_transcript(AUTO_LIVE_WS, AUTO_TRANSCRIPT, state="idle")
        session = self.make_session(name="Live chat", ws_id=AUTO_LIVE_WS)
        session.sync_from_server()
        session.sudo().write({"state": "idle", "remote_gone": False})
        creates_before = len(self._create_requests())

        session.action_send("one more thing")

        self.assertEqual(
            len(self._create_requests()), creates_before,
            "a live conversation was forked; a plain send created a workstream",
        )
        self.assertEqual(
            len(self._send_requests()), 1,
            "a live conversation's message did not reach Turnstone",
        )


# =====================================================================
# 2. ONE CONTINUATION: THE KEY, THE LOCK, AND ADOPTION
# =====================================================================


@tagged("post_install", "-at_install")
class TestOneContinuation(_AutoContinuationFixture):
    """AC 2 and AC 3: a second attempt adopts the first, it does not repeat it."""

    def test_the_key_is_derived_from_the_row_and_its_workstream(self):
        """The token has to SURVIVE A ROLLBACK, so it cannot be stored by it.

        Same rule as `_client_ws_id()` (OTI-5767): Odoo re-runs a handler after
        rolling back the transaction that failed, so anything written before the
        act is gone on the re-run. A derived value is stable across the re-run
        and different for every distinct continuation.
        """
        session = self._closed_session()
        key = session._continuation_key()

        self.assertEqual(
            key, session._continuation_key(),
            "the key is not stable, so a retry would derive a different value "
            "and continue the conversation a second time",
        )
        self.assertNotEqual(
            key, session.copy({"ws_id": AUTO_LIVE_WS})._continuation_key(),
            "two different conversations share a continuation key",
        )
        other = self._closed_session(AUTO_LIVE_WS)
        self.assertNotEqual(
            key, other._continuation_key(),
            "two conversations share a continuation key",
        )
        # A second, genuinely different continuation — the same row, continuing
        # from a workstream it has since moved to — is a different act.
        self.assertNotEqual(
            key, session.copy({"ws_id": "ws-some-later-fork"})._continuation_key(),
            "a later continuation of the same conversation is not distinguishable "
            "from the first, so it would be adopted instead of performed",
        )

    def test_a_second_attempt_adopts_the_first_instead_of_continuing_again(self):
        """AC 2, as the actual claim: ONE continuation, two callers.

        The second call must answer with the FIRST call's result — the same row,
        the same path — and must not probe, fork or revive again. Asserted on
        the mock's create count, because that is the remote side effect a
        duplicate makes, and on the session count, because that is the local
        one.
        """
        self.mock.seed_transcript(
            AUTO_CLOSED_WS, AUTO_TRANSCRIPT, state="closed",
        )
        session = self._closed_session()

        first = session.continue_once()
        creates_after_first = len(self._create_requests())
        sessions_after_first = self._session_count()
        second = session.continue_once()

        self.assertEqual(first["path"], "resumed", first)
        self.assertEqual(second["path"], "resumed", second)
        self.assertEqual(
            second["session_id"], first["session_id"],
            "the second attempt routed to a different conversation",
        )
        self.assertTrue(
            second.get("adopted"),
            "the second attempt continued the conversation again instead of "
            "adopting the first; it must say which one it did",
        )
        self.assertEqual(
            len(self._create_requests()), creates_after_first,
            "the second attempt made another workstream",
        )
        self.assertEqual(
            self._session_count(), sessions_after_first,
            "the second attempt made another session row",
        )

    def test_a_second_attempt_at_a_REVIVE_does_not_make_a_second_row(self):
        """AC 3 exactly: the case where a duplicate is visible and expensive.

        A revive replays the whole archive into a new workstream. Two of them
        means the archive was sent twice, two rows say "I continue the same
        conversation", and the user's message lands in one of them while the
        other sits in the rail. This is the shape the key exists to prevent, and
        it is asserted across the whole model for that reason.
        """
        session = self._closed_session(AUTO_GONE_WS)
        self._archive(session)
        session.sudo().write({"remote_gone": True})
        before = self._session_count()

        first = session.continue_once()
        creates_after_first = len(self._create_requests())
        second = session.continue_once()

        self.assertEqual(first["path"], "revived", first)
        self.assertEqual(
            second["path"], "revived",
            "the adopted answer must still say what the continuation DID",
        )
        self.assertEqual(
            second["session_id"], first["session_id"],
            "the second attempt made and routed to a second revived row",
        )
        self.assertTrue(second.get("adopted"))
        self.assertEqual(
            self._session_count(), before + 1,
            "a retried revive made a second conversation row: the archive was "
            "replayed twice and the user now has two of the same chat",
        )
        self.assertEqual(
            len(self._create_requests()), creates_after_first,
            "a retried revive created a second remote workstream",
        )

    def test_a_conversation_closed_again_continues_again(self):
        """The other direction: a REAL second continuation is not adopted.

        Idempotency must not become "continue this row once, ever". Close the
        fork, reopen it, and there is a second, legitimate continuation from a
        different workstream — the moved `ws_id` in the key is what tells it
        apart from the first. Without this case, an implementation that simply
        short-circuited on `continuation_path == 'resumed'` would pass every
        other case in this class and silently refuse to reopen a conversation
        twice.
        """
        self.mock.seed_transcript(
            AUTO_CLOSED_WS, AUTO_TRANSCRIPT, state="closed",
        )
        session = self._closed_session()
        first = session.continue_once()
        self.assertEqual(first["path"], "resumed", first)
        fork_ws = session.ws_id
        creates_after_first = len(self._create_requests())

        # The user closed the fork. The mock's own `/close` is still a reserved
        # stub, so the arrangement is made the way the state would be reached:
        # a second closed workstream, and the row pointing at it and reading
        # `closed`. What matters to the claim is the two facts a retry sees —
        # `state == 'closed'` and a `ws_id` that is NOT the one the first
        # continuation started from — and both are here.
        second_source = AUTO_CLOSED_WS + "-again"
        self.mock.seed_transcript(
            second_source, AUTO_TRANSCRIPT, state="closed",
        )
        session.sudo().write({"ws_id": second_source, "state": "closed"})
        second = session.continue_once()

        self.assertEqual(second["path"], "resumed", second)
        self.assertFalse(
            second.get("adopted"),
            "a genuinely new continuation was adopted as a repeat of the first, "
            "so a conversation can only ever be reopened once",
        )
        self.assertNotIn(
            session.ws_id, (fork_ws, second_source),
            "the second continuation did not fork the new source, so nothing "
            "was continued",
        )
        self.assertEqual(
            len(self._create_requests()), creates_after_first + 1,
            "the second continuation did not make its own fork",
        )

    def test_a_retried_send_does_not_create_a_second_session(self):
        """AC 3 from the outside: the same send, twice, makes one conversation.

        The retry is the client's own shape (#5942 sends to the row the
        continuation named), so both attempts carry the ORIGINAL session's id:
        the first continues it, the second finds the continuation already made
        and delivers into it.
        """
        session = self._closed_session(AUTO_GONE_WS)
        self._archive(session)
        session.sudo().write({"remote_gone": True})
        before = self._session_count()

        first_payload = session.action_send("first ask")
        second_payload = session.action_send("first ask")

        self.assertEqual(
            self._session_count(), before + 1,
            "a retried send created a second session",
        )
        self.assertEqual(
            second_payload["id"], first_payload["id"],
            "the retry delivered into a different conversation than the first "
            "attempt, so the same message is now in two chats",
        )
        self.assertEqual(
            len(self._create_requests()), 1,
            "the retry created a second workstream",
        )

    def test_the_lock_is_taken_before_anything_else_can_run(self):
        """The ordering claim, asserted structurally because it is one.

        A blocking per-session lock is what stops two tabs interleaving, and it
        is only worth anything if it is taken before the lookup and before the
        chooser: a lock taken after the probe would let both attempts probe,
        both fork, and then serialise the duplicate. This pins the order in
        `continue_once()`'s own BODY, which is where a later edit would move it.

        The body, not the source: the docstring names every one of these calls,
        so a search over the whole method would pass for a body that had been
        reordered into nonsense.
        """
        body = _function_body(type(self.env[SESSION]).continue_once)
        key_at = body.index("_continuation_key()")
        lock_at = body.index("_continuation_lock()")
        adopt_at = body.index("_adopted_continuation(")
        choose_at = body.index("continue_conversation()")

        self.assertLess(key_at, lock_at,
                        "the key is derived after the lock; a race can no longer "
                        "be detected by it")
        self.assertLess(lock_at, adopt_at,
                        "the adoption lookup runs before the lock, so two "
                        "attempts can both find nothing and both continue")
        self.assertLess(adopt_at, choose_at,
                        "the chooser runs before the adoption lookup, so the "
                        "second attempt forks before noticing it should not")

    def test_a_poll_cannot_interleave_with_the_continuation(self):
        """Ordering under the poll, answered by the mirror lock.

        The client polls every 2s and the poll writes `state` from a detail
        response it read BEFORE the continuation started. Applied after a resume
        it puts `state='closed'` back on a row that already points at the fork,
        and the next send continues the conversation a second time. So the
        continuation holds the MIRROR lock (`_continuation_mirror_lock()`) for
        its whole run; a poll that arrives meanwhile fails its try-lock and
        drops its write, which is the documented outcome for losing that race.

        Asserted structurally for the same reason as the case above: which lock
        is taken, and when, is the mechanism.
        """
        body = _function_body(type(self.env[SESSION]).continue_once)
        self.assertIn(
            "_continuation_mirror_lock()", body,
            "the continuation does not hold the mirror lock, so a poll in "
            "flight can write a pre-continuation state back over it",
        )

        # ...and the mirror lock the poll DOES take is still the try-lock: a
        # poll must never queue behind a continuation for the whole ladder.
        poll_body = _function_body(type(self.env[SESSION])._session_write_lock)
        self.assertIn(
            "pg_try_advisory_xact_lock", poll_body,
            "the poll's lock became blocking; a poll with nothing to write now "
            "waits for a whole continuation",
        )
        mirror_body = _function_body(
            type(self.env[SESSION])._continuation_mirror_lock
        )
        self.assertIn(
            "pg_advisory_xact_lock", mirror_body,
            "the continuation's mirror lock is a try-lock, so it can lose to a "
            "poll and continue the conversation from a stale state",
        )


# =====================================================================
# 3. DELIVERED EXACTLY ONCE, TO THE ROW THE CONTINUATION NAMED
# =====================================================================


@tagged("post_install", "-at_install")
class TestDeliveredExactlyOnce(_AutoContinuationFixture):
    """AC 4: whichever row the ladder returned is the row that gets the message."""

    def test_the_message_lands_in_the_forked_workstream(self):
        """A resume forks, so the message must go to the FORK.

        The source is closed and refuses prompts; sending there is the exact
        failure that looks like a send (HTTP 200 on a queued path) while the
        agent is never asked anything.
        """
        self.mock.seed_transcript(
            AUTO_CLOSED_WS, AUTO_TRANSCRIPT, state="closed",
        )
        session = self._closed_session()

        session.action_send("one more thing")

        sends = self._send_requests()
        self.assertEqual(len(sends), 1, "the message was not delivered once")
        self.assertIn(
            session.ws_id, sends[0]["path"],
            "the message went to %s, not to the workstream the continuation "
            "named (%s)" % (sends[0]["path"], session.ws_id),
        )
        self.assertNotEqual(
            session.ws_id, AUTO_CLOSED_WS,
            "a closed remote was not forked, so this case proves nothing about "
            "where the message went",
        )

    def test_the_message_lands_in_the_revived_session_and_not_the_original(self):
        """A revive makes a new row; the ORIGINAL must receive nothing.

        Sending to the original would be a message to a workstream Turnstone
        forgot: it would fail, after the composer had cleared. The proof is on
        both sides — one send at all, and it carries the NEW workstream's id.
        """
        session = self._closed_session(AUTO_GONE_WS)
        self._archive(session)
        session.sudo().write({"remote_gone": True})

        payload = session.action_send("carry on")

        sends = self._send_requests()
        self.assertEqual(len(sends), 1, "the message was not delivered exactly once")
        revived = self.env[SESSION].sudo().browse(payload["id"])
        self.assertTrue(revived.ws_id, "the revived row has no workstream")
        self.assertIn(
            revived.ws_id, sends[0]["path"],
            "the message went to %s, not to the revived conversation's "
            "workstream (%s)" % (sends[0]["path"], revived.ws_id),
        )
        self.assertNotIn(
            AUTO_GONE_WS, sends[0]["path"],
            "the message was sent to the workstream Turnstone has forgotten",
        )

    def test_the_seed_and_the_message_are_two_turns_not_one(self):
        """A revive's create carries the SEED; the user's message follows it.

        They must not collapse: the seed is the archive's replay, sent as
        `initial_message` at create time (§7.1), and the user's text is a
        separate turn. A route that folded them would either lose the user's
        message into the seed or truncate both at the 2,000-character queued
        limit.
        """
        session = self._closed_session(AUTO_GONE_WS)
        self._archive(session)
        session.sudo().write({"remote_gone": True})

        payload = session.action_send("the newest question")
        revived = self.env[SESSION].sudo().browse(payload["id"])

        workstream = next(
            row for row in self.mock.state()["workstreams"]
            if row["id"] == revived.ws_id
        )
        messages = [row["content"] for row in workstream["messages"]]
        self.assertEqual(
            len(self._create_requests()), 1,
            "the revive did not make exactly one workstream",
        )
        self.assertIn(
            "the newest question", messages,
            "the user's message never reached the revived conversation: %r"
            % (messages,),
        )
        self.assertTrue(
            any("two deploys and a rollback" in body for body in messages),
            "the archive's replay is missing from the revived conversation: %r"
            % (messages,),
        )

    def test_a_live_conversation_delivers_to_its_own_workstream(self):
        """The control for AC 4: no continuation, no re-routing.

        A plain send must still go to the session's own workstream. Without
        this, an implementation that always routed to "a continuation's
        session_id" would pass the revive case and break every normal chat.
        """
        self.mock.seed_transcript(AUTO_LIVE_WS, AUTO_TRANSCRIPT, state="idle")
        session = self.make_session(name="Live chat", ws_id=AUTO_LIVE_WS)
        session.sync_from_server()
        session.sudo().write({"state": "idle", "remote_gone": False})

        session.action_send("a normal message")

        sends = self._send_requests()
        self.assertEqual(len(sends), 1)
        self.assertIn(
            AUTO_LIVE_WS, sends[0]["path"],
            "a live conversation's message went to someone else's workstream",
        )


# =====================================================================
# 4. ACCESS: A CONTINUATION IS NEVER A WAY INTO SOMEBODY ELSE'S CHAT
# =====================================================================


@tagged("post_install", "-at_install")
class TestContinuationAccess(_AutoContinuationFixture):
    """The key must not become a way to route a user into a foreign session."""

    def test_continuing_somebody_elses_conversation_is_refused(self):
        other = self.env["res.users"].create({
            "name": "Other owner",
            "login": AUTO_OTHER,
            "email": "%s@example.com" % AUTO_OTHER,
        })
        self.env["turnstone.session"].sudo().create({
            "name": "Not yours",
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": other.id,
            "ws_id": AUTO_CLOSED_WS,
            "state": "closed",
        })

        foreign = self.env[SESSION].sudo().search(
            [("user_id", "=", other.id)], limit=1,
        )
        with self.assertRaises(AccessError):
            foreign.with_user(self.user).action_send("hello?")

    def test_an_adopted_key_from_another_conversation_is_refused(self):
        """The lookup validates what it found, not just that it found it.

        The key is derived from the row, so a match on a row that is neither
        this session nor a continuation of it means the caller presented a key
        it did not derive — and answering with that row would hand the user a
        session that is not theirs.
        """
        mine = self._closed_session(AUTO_CLOSED_WS)
        foreign = self._closed_session(AUTO_LIVE_WS)
        foreign.sudo().write({
            "continuation_key": "a-key-somebody-invented",
            "continuation_path": "resumed",
        })

        with self.assertRaises(UserError):
            mine._adopted_continuation("a-key-somebody-invented")
