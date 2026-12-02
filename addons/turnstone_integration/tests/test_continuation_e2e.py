"""Continuation, end to end: every path, driven through the real code, against the mock.

WHY THIS FILE EXISTS, NEXT TO THE FIVE THAT ALREADY COVER THE PIECES

`test_session_continuation.py` pins the schema and the chooser, `test_session_resume.py`
the resume probe, `test_session_revive.py` the archive ladder, `test_auto_continuation.py`
the automatic trigger. Each of those calls ONE layer and stubs nothing, but none of them
asks the question the owner actually cares about: *a person types one message into an old
chat — what happens, from the outside?*

So this file drives the same entry point every real caller uses — `continue_once()` for the
route and `_continue_for_send()`, `action_send()` for the composer — with the real
`continue_conversation()`, the real `_try_resume()` and the real `_revive_from_archive()`
underneath, and asserts only on things OUTSIDE the code under test: the mock's request log,
the mock's workstream list, and row counts across the whole model. **Nothing here is
stubbed.** The one patch in the file wraps `TurnstoneClient.create_session` and calls it
through, to observe whether the continuation lock is held at that instant.

THE EIGHT THINGS IT PROVES

1. **Resume** — closed session, workstream alive: the SAME row, the whole transcript, no
   new session.
2. **Revive** — workstream gone, archive present: a NEW row, `continued_from_id` set, the
   original untouched, the seed visible on the new workstream.
3. **Revive, condensed** — the archive does not fit the window: a briefing, `condensed`
   true, and the tier the new row recorded is the tier that was reported.
4. **Impossible** — nothing to resume and nothing archived: an honest failure that names
   the reason, stays on the current row, sends nothing, and loses no draft.
5. **Concurrency** — the per-session continuation lock is really held, by this backend, at
   the moment the remote work is done, so a second caller waits rather than forking too.
6. **Retry** — a replayed request adopts the first attempt: no second session, no second
   workstream.
7. **Re-close after a resume** — a row closed again is a NEW continuation, not a
   duplicate. This is `_already_continued()`'s third state and the one a naive "a
   non-empty `continuation_path` means done" would get wrong.
8. **Never mutates** — the original session (every column, `write_date` included) and its
   `turnstone.turn` rows are unchanged after a revive and after an impossible path; after
   a resume, which legitimately writes on its own row, the SOURCE workstream and the
   archive are unchanged.

WHAT A `TransactionCase` CANNOT PROVE, AND WHAT IS DONE INSTEAD

Two test cursors share one connection behind a re-entrant lock (`odoo/tests/test_cursor.py`),
so a "two threads" case here would pass whatever the code did — the same reason
`scripts/check-concurrency.py` exists and `test_auto_continuation.py` says so in its own
header. Case 5 therefore proves the MECHANISM that makes two simultaneous callers safe:
`pg_locks` on this backend shows the continuation's advisory lock held while the fork or
the seed is being created, and not before. Removing the lock turns that red — see the
mutation evidence below — which a "call it twice in one transaction" case would not.

MUTATION EVIDENCE (each mutation applied, this file run, then reverted)

* `_continuation_lock()` body replaced with `pass` — `test_the_continuation_holds_the_
  session_lock_while_it_works` fails ("the continuation lock was not held while the remote
  work ran"), and both retry cases fail (a second fork / a second row).
* `_try_resume()`'s `self._resume_closed()` call removed — `test_a_closed_conversation_
  continues_on_the_same_row_with_its_whole_transcript` fails ("the conversation is still
  closed").
* `_revive_from_archive()`'s `_ensure_started()` call removed — both revive cases fail
  (the new row has no workstream and nothing reached the mock).
* `_already_continued()`'s `if self.state == "closed": return None` removed — `test_a_row_
  closed_again_is_a_new_continuation_not_a_duplicate` fails (the second act is adopted).

Each of those is a real behaviour change, not a stub: the file records what was mutated in
the commit message as well, so the evidence survives the run.
"""

from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from ..models.turnstone_client import TurnstoneClient
from ..models.turnstone_session import (
    CONTINUATION_LOCK_NAMESPACE,
    SESSION_LOCK_NAMESPACE,
)
from .common import TurnstoneTransactionCase

SESSION = "turnstone.session"
TURN = "turnstone.turn"

#: Pinned workstream ids. Distinct from every other suite's, so a shared
#: database and one mock process cannot make one file's fixture another's.
E2E_CLOSED_WS = "ws-e2e-closed"
E2E_GONE_WS = "ws-e2e-gone"
E2E_LOST_WS = "ws-e2e-lost"

#: A two-turn transcript: "the whole conversation came with it" is a claim about
#: more than one row, and an implementation that cloned only the last turn would
#: pass a one-row assertion.
E2E_TRANSCRIPT = [
    {"role": "user", "content": "what changed this week?"},
    {"role": "assistant", "content": "two deploys and a rollback"},
]


def _turn(role, body, seq, **extra):
    """One archived turn, in the shape `_read_transcript` returns."""
    return dict(
        {"seq": seq, "role": role, "body": body, "tool_names": "",
         "truncated": False},
        **extra
    )


def _chat(count, size=40):
    """`count` alternating turns with distinct text.

    Distinct on purpose: a fixture where every turn reads "ok" cannot tell a
    faithful replay from a repeated one, and a replay's whole claim is that the
    transcript's own words survived.
    """
    return [
        _turn("user" if n % 2 == 0 else "assistant",
              ("turn %d " % n) + ("x" * size), n + 1)
        for n in range(count)
    ]


def _tool_heavy(tool_rows, size=4000):
    """Alternating user/tool turns — the profile a replay cannot serve.

    Costed at 2.5 characters per token, so 60 tool rows of 4,000 characters are
    ~96,000 tokens against the 80,000-token budget of a 200k window. That is the
    size `decisions/002` §3.2 demonstrates the ladder on, and the fixture guard
    in the condensed case asserts the ladder agrees before the case runs.
    """
    turns = []
    for n in range(tool_rows):
        turns.append(_turn("user", "please run step %d" % n, 2 * n + 1))
        turns.append(_turn(
            "tool", '{"rows": [%s]}' % ("x" * size), 2 * n + 2,
            tool_names="pods_list",
        ))
    return turns


class _ContinuationE2EFixture(TurnstoneTransactionCase):
    """One closed conversation, and the arrangements every path needs."""

    # -- fixtures ---------------------------------------------------------

    def _closed_session(self, ws_id, **vals):
        """A session in the state a continuation is defined against.

        `state` is a mirror field a user may not set directly, so the fixture
        writes it with `sudo()`; everything else goes through the user's own
        environment, as `make_session` intends.
        """
        session = self.make_session(name="Old chat", ws_id=ws_id, **vals)
        session.sudo().write({"state": "closed"})
        return session

    def _archive(self, session, turns):
        """Plant archived turns through the one path there is.

        `turnstone.turn` refuses `write()` and `unlink()` for everyone, so the
        archive is append-only by construction and `create()` with `sudo()` is
        what the sync itself does.
        """
        Turn = self.env[TURN].sudo()
        for turn in turns:
            Turn.create({
                "session_id": session.id,
                "ws_id": session.ws_id or False,
                "session_name": session.name,
                "connection_id": self.connection.id,
                "observed_seq": turn["seq"],
                "role": turn["role"],
                "body": turn["body"],
                "tool_names": turn.get("tool_names") or False,
                "body_bytes": len(turn["body"].encode()),
                "body_truncated": turn.get("truncated") or False,
            })
        return turns

    def _forget(self, ws_id, session):
        """Make the mock really forget one workstream, retention mode and all.

        Two things, and both matter. The policy is switched ON, so the server is
        operating as a retaining server rather than the test reaching behind a
        default that never forgets anything; the single `expire_workstream` call
        is the on-demand half of the same feature and is what makes the TARGET
        deterministic — a count limit forgets whichever row is least recently
        active, which would make a fixture silently aim at another workstream.
        The cap is set high for the same reason: the policy is the mode the
        server is in, not the mechanism that picks this case's victim.

        Then the session is synced, so `remote_gone` is DISCOVERED from the
        mock's own 404 rather than written by the test — the state the product
        actually puts a user in.
        """
        self.mock.seed_transcript(ws_id, E2E_TRANSCRIPT, state="closed")
        self.mock.set_retention(max_workstreams=100)
        self.assertTrue(
            self.mock.retention()["current"]["enabled"],
            "retention did not turn on, so this case cannot prove the server "
            "forgot the conversation",
        )
        self.mock.expire_workstream(ws_id, reason="OTI-5945 continue e2e")
        self.assertNotIn(ws_id, self.mock.workstream_ids(),
                         "the workstream this case needs forgotten is still there")
        session.sync_from_server()
        self.assertTrue(
            session.remote_gone,
            "the 404 from the mock did not leave the session marked gone, so "
            "the revive below would be arranging its own preconditions",
        )
        self.assertEqual(
            session.state, "closed",
            "a closed session's 404 keeps its transcript and its state; only "
            "an open one becomes `error`",
        )

    # -- what the mock saw -------------------------------------------------

    def _create_requests(self):
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/workstreams/new")
        ]

    def _send_requests(self):
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/send")
        ]

    def _detail_requests(self):
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/detail")
        ]

    def _workstream(self, ws_id):
        for row in self.mock.workstreams():
            if row["id"] == ws_id:
                return row
        return None

    def _session_count(self):
        """Rows across the WHOLE model.

        The assertion that matters for "no duplicate": a per-session check
        passes just as well for two conversation rows, each individually
        correct — which is the exact shape of the bug.
        """
        return self.env[SESSION].sudo().search_count([])

    # -- what Odoo holds ---------------------------------------------------

    def _snapshot(self, session):
        """Every column a careless continuation could touch, as one tuple."""
        session.invalidate_recordset()
        return (
            session.state, session.name, session.ws_id, session.kind,
            session.connection_id.id, session.agent_id.id, session.user_id.id,
            session.continuation_path, session.continued_from_id.id,
            session.remote_gone, session.sync_note or "",
            session.revive_seed or "", session.revive_tier or "",
            session.revive_provenance or "",
            session.token_count, session.context_ratio,
            str(session.last_activity), str(session.write_date),
        )

    def _archive_snapshot(self, session, ws_id=None):
        """The original's archived turns: the conversation as it happened.

        `turnstone.turn` is append-only by construction, so "unchanged" here
        means the same rows, in the same order, with the same bodies — not
        merely "the same number of them".

        `ws_id` narrows it to the rows observed FROM one workstream, which is
        what a resume's check needs: the row legitimately gains a second page
        when it mirrors the fork it just moved to, and that page is a different
        workstream's observations rather than a rewrite of the source's.
        """
        domain = [("session_id", "=", session.id)]
        if ws_id:
            domain.append(("ws_id", "=", ws_id))
        rows = self.env[TURN].sudo().search(domain, order="observed_seq asc")
        return [
            (row.observed_seq, row.role, row.body, row.tool_names,
             row.body_truncated, row.superseded_at, row.fingerprint)
            for row in rows
        ]

    # -- the lock, as Postgres sees it ------------------------------------

    def _holds_continuation_lock(self, session):
        """Does THIS transaction hold the session's continuation lock now?

        Asked of `pg_locks` rather than of the code: re-taking a
        transaction-scoped advisory lock succeeds whether or not it was already
        held, so a second `pg_advisory_xact_lock` call cannot tell the two
        apart, and a boolean returned by the code would only prove the code
        agreed with itself. The classid is the continuation namespace — the
        mirror lock has its own and must not answer this question.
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
            (CONTINUATION_LOCK_NAMESPACE, session.id),
        )
        return self.env.cr.fetchone()[0] > 0

    def _holds_mirror_lock(self, session):
        self.env.cr.execute(
            """
            SELECT count(*) FROM pg_locks
             WHERE locktype = 'advisory'
               AND pid = pg_backend_pid()
               AND granted
               AND classid = %s
               AND objid = %s
            """,
            (SESSION_LOCK_NAMESPACE, session.id),
        )
        return self.env.cr.fetchone()[0] > 0

    def _watch_creates(self, session, call):
        """Run `call()`, recording the lock state at each remote create.

        Wraps the REAL `TurnstoneClient.create_session` and calls it through, so
        what is observed is the real round trip and not a stand-in for it. A
        create is the one remote act both rungs perform, which makes it the
        moment "was the conversation locked while it happened?" is answerable.
        """
        original = TurnstoneClient.create_session
        held = []

        def watching(client_self, *args, **kwargs):
            held.append(self._holds_continuation_lock(session))
            return original(client_self, *args, **kwargs)

        with patch.object(TurnstoneClient, "create_session", watching):
            result = call()
        return result, held


# =====================================================================
# 1. RESUME — Turnstone still has it, and the SAME row carries on
# =====================================================================


@tagged("post_install", "-at_install")
class TestContinuationE2EResume(_ContinuationE2EFixture):
    """The perfect path: no duplication, and the transcript comes with it."""

    def setUp(self):
        super().setUp()
        self.mock.seed_transcript(
            E2E_CLOSED_WS, E2E_TRANSCRIPT, state="closed",
            persona="researcher", skill="ask-the-desk",
        )
        self.session = self._closed_session(E2E_CLOSED_WS)
        # Mirror the closed conversation BEFORE the continuation, so the archive
        # exists to be protected and the case is not asserting that nothing
        # happened to a set of zero rows.
        self.session.sync_from_server()
        self.source_before = self._workstream(E2E_CLOSED_WS)
        self.source_archive_before = self._archive_snapshot(
            self.session, ws_id=E2E_CLOSED_WS,
        )

    def test_a_closed_conversation_continues_on_the_same_row_with_its_whole_transcript(self):
        """Cases 1 and 8, in the one call a user's message makes.

        Asserted on four independent surfaces because each can pass while a
        different one is wrong: the RESULT (what the UI acts on), the ROW COUNT
        (a resume that quietly made a second identity), the FORK on the mock
        (a resume that pointed the row at an empty workstream), and the MIRROR
        (a resume the user cannot read their own history in).
        """
        sessions_before = self._session_count()
        workstreams_before = len(self.mock.workstream_ids())

        result = self.session.continue_once()

        self.assertEqual(result["path"], "resumed", result)
        self.assertEqual(result["session_id"], self.session.id,
                         "a resume continues the SAME conversation")
        self.assertFalse(result["condensed"],
                         "a resume replays nothing, so nothing was condensed")
        self.assertEqual(result["reason"], "",
                         "`reason` is for a person when the path is impossible")

        # The row: the same identity, now usable, pointing at the fork.
        self.assertNotEqual(self.session.state, "closed",
                            "the conversation is still closed, so nothing "
                            "carried it on")
        self.assertEqual(self.session.continuation_path, "resumed")
        self.assertNotEqual(self.session.ws_id, E2E_CLOSED_WS,
                            "the row still points at the closed workstream; "
                            "every send to it would be refused")
        self.assertEqual(result["ws_id"], self.session.ws_id)

        # Nothing was duplicated — locally or on the server.
        self.assertEqual(self._session_count(), sessions_before,
                         "a resume created a session row; one conversation now "
                         "has two identities")
        self.assertEqual(len(self.mock.workstream_ids()), workstreams_before + 1,
                         "a resume must fork exactly one workstream, no more")

        # The fork carries the whole prior conversation.
        fork = self._workstream(self.session.ws_id)
        self.assertEqual(
            [row["content"] for row in fork["messages"]],
            [row["content"] for row in E2E_TRANSCRIPT],
            "the fork does not hold the source's transcript, so the agent "
            "cannot answer 'what did I tell you earlier'",
        )
        self.assertEqual(fork["persona"], "researcher",
                         "the fork lost the persona the conversation ran with")
        self.assertEqual(
            [(m.role, m.body) for m in self.session.message_ids.sorted("sequence")],
            [("user", "what changed this week?"),
             ("assistant", "two deploys and a rollback")],
            "the session does not SHOW the conversation it just continued",
        )

        # Exactly one remote act: a fork, and no message (a continuation sends
        # nothing — the caller's message does, afterwards).
        creates = self._create_requests()
        self.assertEqual(len(creates), 1, "a resume made %d creates" % len(creates))
        self.assertEqual(self._send_requests(), [],
                         "a continuation must not deliver anything itself")

    def test_the_source_workstream_is_left_exactly_as_it_was(self):
        """Case 8 for the resume path.

        The row legitimately changes — it IS the conversation, and its `ws_id`
        moves to the fork. What must not change is the SOURCE on the server: a
        fork is additive (measured on 1.8.3, OTI-5937), and a resume that
        reopened or rewrote the closed workstream would be mutating a record
        somebody may still be reading.
        """
        self.assertTrue(self.source_archive_before,
                        "the fixture archived nothing to protect")

        self.session.continue_once()

        source_after = self._workstream(E2E_CLOSED_WS)
        self.assertEqual(source_after["state"], "closed",
                         "the resume reopened the closed source")
        self.assertEqual(source_after["messages"], self.source_before["messages"],
                         "the resume wrote to the source's transcript")
        self.assertEqual(
            self._archive_snapshot(self.session, ws_id=E2E_CLOSED_WS),
            self.source_archive_before,
            "the resume rewrote the archive of the conversation it continued",
        )


# =====================================================================
# 2 and 3. REVIVE — Turnstone forgot it, the archive gives it back
# =====================================================================


@tagged("post_install", "-at_install")
class TestContinuationE2ERevive(_ContinuationE2EFixture):
    """The archive path, at both tiers the ladder can land on."""

    def _forgotten_session(self, turns):
        """A closed conversation the mock has really forgotten, with an archive."""
        session = self._closed_session(E2E_GONE_WS)
        self._forget(E2E_GONE_WS, session)
        self._archive(session, turns)
        return session

    def test_a_forgotten_conversation_is_revived_onto_a_new_row_and_the_original_is_untouched(self):
        """Case 2: a new row, the lineage, and the seed actually delivered."""
        session = self._forgotten_session(_chat(6))
        sessions_before = self._session_count()
        snapshot_before = self._snapshot(session)
        archive_before = self._archive_snapshot(session)

        result = session.continue_once()

        self.assertEqual(result["path"], "revived", result)
        self.assertNotEqual(result["session_id"], session.id,
                            "a revive must not reuse the original row")
        self.assertFalse(result["condensed"],
                         "six short turns fit any window, so nothing was "
                         "summarised")
        self.assertEqual(result["tier"], "replay")

        new = self.env[SESSION].sudo().browse(result["session_id"])
        self.assertEqual(self._session_count(), sessions_before + 1,
                         "a revive is exactly one new row")
        self.assertEqual(new.continued_from_id, session,
                         "the new row does not point at the conversation it "
                         "continues, so the lineage is lost")
        self.assertEqual(new.continuation_path, "revived")
        self.assertTrue(new.ws_id, "the revived row has no workstream behind it")

        # The transcript the agent was given is the archived conversation, and
        # it is ONE user turn at create time (`decisions/002` §1.2, §7.1).
        revived = self._workstream(new.ws_id)
        self.assertIsNotNone(revived, "the revive created no workstream")
        self.assertEqual(
            [row["role"] for row in revived["messages"]],
            ["user", "assistant"],
            "a create with the seed is one user turn plus the server's reply: "
            "anything longer means the archive was replayed as a message list "
            "the real API cannot take",
        )
        self.assertEqual(revived["messages"][0]["content"], new.revive_seed,
                         "the seed stored on the row is not the seed Turnstone "
                         "was given — the audit record and the act disagree")
        self.assertIn("turn 0", new.revive_seed,
                      "the revived conversation was not told what was said")
        self.assertIn("turn 5", new.revive_seed,
                      "the revive dropped the end of the transcript")
        self.assertEqual(len(self._create_requests()), 1)
        self.assertEqual(self._send_requests(), [],
                         "the seed must go in at create; a `/send` while busy is "
                         "silently truncated at 2,000 characters")

        # Case 8, both halves: the original row and the archive it was rebuilt
        # FROM are exactly as they were.
        self.assertEqual(self._snapshot(session), snapshot_before,
                         "a revive wrote on the original, which is the audit "
                         "record of a conversation that happened")
        self.assertEqual(self._archive_snapshot(session), archive_before,
                         "a revive changed the archive it read")

    def test_a_transcript_too_large_to_replay_is_condensed_and_says_so(self):
        """Case 3: the briefing tier, and the disclosure that goes with it.

        The failure this exists to catch is a hard-coded `condensed: False`: the
        user would be told the agent has their whole conversation while the
        agent has a summary. The fixture guard asserts the ladder really did
        choose a compressing tier BEFORE the case runs, so a window change that
        made this transcript fit would fail here rather than pass silently.
        """
        session = self._forgotten_session(_tool_heavy(60))
        # A 200k window: `tokens / ratio`. Written AFTER `_forget()`, because a
        # 404 clears the counters it would otherwise be measuring.
        session.write({"token_count": 20_000, "context_ratio": 0.1})
        planned = session._plan_revive_seed()
        self.assertIn(
            planned["tier"], self.env[SESSION].CONDENSED_TIERS,
            "the fixture must genuinely not fit, or this case asserts nothing "
            "about the condensed tier",
        )

        result = session.continue_once()

        self.assertEqual(result["path"], "revived", result)
        self.assertTrue(result["condensed"],
                        "the seed was a briefing, so the caller MUST be able to "
                        "say the conversation was summarised")
        self.assertIn(result["tier"], self.env[SESSION].CONDENSED_TIERS)
        new = self.env[SESSION].sudo().browse(result["session_id"])
        self.assertEqual(new.revive_tier, result["tier"],
                         "the reported tier is not the tier the row recorded, so "
                         "the UI and the audit trail disagree")
        self.assertEqual(self._workstream(new.ws_id)["messages"][0]["content"],
                         new.revive_seed,
                         "the seed the row records is not the one that was sent")
        self.assertNotEqual(result["condensed"], False,
                            "a condensed revive reported a full replay")


# =====================================================================
# 4. IMPOSSIBLE — neither rung applies, and saying so honestly
# =====================================================================


@tagged("post_install", "-at_install")
class TestContinuationE2EImpossible(_ContinuationE2EFixture):
    """The path that has to be a sentence rather than a chat that always fails."""

    def test_a_forgotten_conversation_with_no_archive_fails_honestly_and_stays_put(self):
        """Case 4: `impossible`, on the CURRENT row, with nothing sent."""
        session = self._closed_session(E2E_GONE_WS)
        self._forget(E2E_GONE_WS, session)
        sessions_before = self._session_count()
        snapshot_before = self._snapshot(session)

        result = session.continue_once()

        self.assertEqual(result["path"], "impossible", result)
        self.assertEqual(
            result["session_id"], session.id,
            "an impossible path must name the row the user is already in: a "
            "caller routes to `session_id` without a null check",
        )
        self.assertIn("cannot be continued", result["reason"],
                      "the refusal does not say the conversation cannot be "
                      "continued: %r" % result["reason"])
        self.assertIn("no saved transcript", result["reason"],
                      "the refusal does not say WHY — the reader is left "
                      "guessing whether their history is gone")
        self.assertEqual(self._session_count(), sessions_before,
                         "an impossible path created a row")
        self.assertEqual(self._create_requests(), [],
                         "an impossible path created a workstream")
        self.assertEqual(self._snapshot(session), snapshot_before,
                         "an impossible path rewrote the session it could not "
                         "continue")

    def test_a_conversation_that_never_started_says_so_instead(self):
        """The other impossible shape, and it needs a DIFFERENT sentence.

        "Turnstone has forgotten it" and "Turnstone never had it" are different
        facts to a person: the first means the history is at risk, the second
        means there is nothing to lose. A single catch-all message would be a
        small lie on one of the two.
        """
        session = self.make_session(name="Never started", ws_id=False)

        result = session.continue_once()

        self.assertEqual(result["path"], "impossible", result)
        self.assertEqual(result["session_id"], session.id)
        self.assertIn("never started", result["reason"],
                      "the refusal does not name the actual cause: %r"
                      % result["reason"])
        self.assertEqual(self._create_requests(), [])

    def test_a_send_that_cannot_continue_refuses_and_preserves_the_draft(self):
        """The composer's half of the impossible path.

        The send must not post the message to a workstream Turnstone does not
        have — the user would watch it fail after the composer had cleared — and
        it must leave the stored transcript alone so `failedSend` has the text
        to put back.
        """
        session = self._closed_session(E2E_GONE_WS)
        self._forget(E2E_GONE_WS, session)
        before = [(m.role, m.body) for m in session.message_ids]

        with self.assertRaises(UserError) as caught:
            session.action_send("is anyone there?")

        self.assertIn("cannot be continued", str(caught.exception))
        self.assertEqual(self._send_requests(), [],
                         "a refused continuation still posted the message")
        self.assertEqual(
            [(m.role, m.body) for m in session.message_ids], before,
            "a refused send changed the stored transcript, so the draft the "
            "composer restores is not the conversation it was",
        )
        self.assertEqual(self._create_requests(), [])


# =====================================================================
# 5, 6 and 7. ONCE — the lock, the replay, and the deliberate second act
# =====================================================================


@tagged("post_install", "-at_install")
class TestContinuationE2EOnce(_ContinuationE2EFixture):
    """One conversation continues once per (row, source workstream)."""

    def test_the_continuation_holds_the_session_lock_while_it_works(self):
        """Case 5: the mechanism that makes two simultaneous callers safe.

        Asserted on `pg_locks` at the instant of the REAL remote create, because
        that is the only moment "held" and "not yet taken" differ. Without the
        lock, two tabs calling `continue_once()` at once could both probe, both
        decide to fork, and (before the derived id) both fork. The same check is
        made for the revive path: the two rungs share the entry point, so a lock
        taken only on one of them is not the property being claimed.
        """
        self.mock.seed_transcript(E2E_CLOSED_WS, E2E_TRANSCRIPT, state="closed")
        session = self._closed_session(E2E_CLOSED_WS)
        self.assertFalse(self._holds_continuation_lock(session),
                         "something is holding the continuation lock before the "
                         "act, so this case cannot attribute it")

        result, held = self._watch_creates(session, session.continue_once)

        self.assertEqual(result["path"], "resumed", result)
        self.assertEqual(
            held, [True],
            "the continuation lock was NOT held while the fork was made: two "
            "simultaneous callers can both continue the conversation",
        )
        self.assertTrue(
            self._holds_mirror_lock(session),
            "the continuation did not take the poll's own lock, so a poll that "
            "read the closed workstream can write `closed` back over the row "
            "that already points at the fork",
        )

    def test_the_revive_rung_is_locked_the_same_way(self):
        """The lock belongs to the ENTRY POINT, not to one rung.

        A revive makes a row as well as a workstream, so two of them at once is
        the duplicate the ticket exists to prevent — and it would be a plausible
        thing for a later change to guard only the resume branch.
        """
        session = self._closed_session(E2E_GONE_WS)
        self._forget(E2E_GONE_WS, session)
        self._archive(session, _chat(6))

        result, held = self._watch_creates(session, session.continue_once)

        self.assertEqual(result["path"], "revived", result)
        self.assertEqual(
            held, [True],
            "the revive created its workstream without holding the "
            "continuation lock",
        )

    def test_a_replayed_resume_request_does_not_continue_twice(self):
        """Case 6, the half the key cannot see.

        A resume moves this row's `ws_id` to the fork, so a replayed request
        derives a key from the FORK and finds nothing. `_already_continued()` is
        what closes that hole. Asserted on the mock as well as on the row
        count: an implementation that adopted correctly and forked anyway would
        pass a row-count-only check.
        """
        self.mock.seed_transcript(E2E_CLOSED_WS, E2E_TRANSCRIPT, state="closed")
        session = self._closed_session(E2E_CLOSED_WS)

        first = session.continue_once()
        workstreams_after_first = len(self.mock.workstream_ids())
        creates_after_first = len(self._create_requests())

        second = session.continue_once()

        self.assertEqual(second["path"], "resumed", second)
        self.assertEqual(second["session_id"], first["session_id"],
                         "a replayed request landed in a different conversation")
        self.assertTrue(second.get("adopted"),
                        "the second attempt did not adopt the first's answer")
        self.assertEqual(len(self.mock.workstream_ids()), workstreams_after_first,
                         "the replayed request forked a SECOND workstream")
        self.assertEqual(len(self._create_requests()), creates_after_first,
                         "the replayed request made a second remote create")
        self.assertEqual(session.ws_id, first["ws_id"],
                         "the replayed request moved the row to another fork")

    def test_a_replayed_revive_request_does_not_make_a_second_session(self):
        """Case 6 for the archive path, where the key alone carries the answer.

        A revive leaves the original's `ws_id` where it was, so a replay derives
        the SAME key and finds the row the first attempt created. Asserted as a
        row count across the model plus one create, because two revived rows
        would each be individually correct and the user would see both in the
        rail — the duplicate this rule exists to prevent.
        """
        session = self._closed_session(E2E_GONE_WS)
        self._forget(E2E_GONE_WS, session)
        self._archive(session, _chat(6))

        first = session.continue_once()
        sessions_after_first = self._session_count()
        creates_after_first = len(self._create_requests())

        second = session.continue_once()

        self.assertEqual(second["path"], "revived", second)
        self.assertEqual(second["session_id"], first["session_id"],
                         "the replayed request revived into a different row")
        self.assertTrue(second.get("adopted"))
        self.assertEqual(self._session_count(), sessions_after_first,
                         "the replayed request created a second conversation row")
        self.assertEqual(len(self._create_requests()), creates_after_first,
                         "the replayed request replayed the archive into a "
                         "second workstream")

    def test_a_row_closed_again_is_a_new_continuation_not_a_duplicate(self):
        """Case 7 — the subtlety that must not be tested wrongly.

        `continuation_path == 'resumed'` is a latest-act marker, not a history:
        after a resume the row reads `resumed` forever. So "it has a path" is
        NOT "it is done". The user closing the fork on purpose and typing again
        is a NEW continuation of a DIFFERENT workstream — the moved `ws_id` names
        it, so the derived key differs and nothing adopts it. An
        `_already_continued()` that only looked at `continuation_path` would
        hand that message back to the closed conversation and never send it.
        """
        self.mock.seed_transcript(E2E_CLOSED_WS, E2E_TRANSCRIPT, state="closed")
        session = self._closed_session(E2E_CLOSED_WS)
        # The key the FIRST act will derive, read while the row still names the
        # source workstream — which is the whole identity of that act. Read
        # afterwards it would already name the fork, and comparing it with
        # itself would assert nothing.
        first_key = session._continuation_key()
        first = session.continue_once()
        fork_ws = session.ws_id
        self.assertEqual(session.continuation_key, first_key,
                         "the row does not record the key the first act "
                         "derived, so a replay of it could not be adopted")
        details_after_first = len(self._detail_requests())

        # The user closes the fork. The mock's `/close` is a 501 stub (its own
        # divergence table says so), so the local half is written the way
        # `action_close()` writes it — and the remote half is arranged by the
        # fact that a closed LOCAL row is what the continuation is defined
        # against; `_try_resume()` then asks the server what state the
        # workstream is really in.
        session.sudo().write({"state": "closed"})

        self.assertIsNone(
            session._already_continued(),
            "a row closed again was reported as already continued: the next "
            "message would be swallowed by the closed conversation",
        )
        self.assertNotEqual(
            session._continuation_key(), first_key,
            "the second continuation derives the first one's key, so a replay "
            "of it would adopt a different act: the key names the SOURCE "
            "workstream, and the fork moved it",
        )

        second = session.continue_once()

        self.assertFalse(second.get("adopted"),
                         "the second, genuinely new continuation was adopted as "
                         "a repeat of the first")
        self.assertEqual(second["path"], "resumed", second)
        self.assertTrue(second["resumed"],
                        "the second continuation did not actually carry the "
                        "conversation on")
        self.assertGreater(
            len(self._detail_requests()), details_after_first,
            "the second continuation never probed the server, so it decided "
            "from local state alone",
        )
        self.assertEqual(session.ws_id, fork_ws,
                         "the second continuation moved the row off the fork "
                         "the first one made")
        self.assertNotEqual(session.state, "closed")


# =====================================================================
# 8. NEVER MUTATES — the audit record, across every path at once
# =====================================================================


@tagged("post_install", "-at_install")
class TestContinuationE2ENeverMutates(_ContinuationE2EFixture):
    """The original is the record of a conversation that really happened."""

    def test_a_revive_and_an_impossible_path_write_nothing_on_the_original(self):
        """Case 8, swept across the two paths that must not touch it.

        Written as ONE case over both because the invariant is one sentence, and
        a per-path case that drifted apart is how one of them ends up exempt.
        The snapshot includes `write_date` on purpose: an "I only stamped which
        path ran" write is exactly the change a reader a month later would
        mistake for part of the conversation.
        """
        session = self._closed_session(E2E_GONE_WS)
        self._forget(E2E_GONE_WS, session)
        self._archive(session, _chat(6))
        session.write({"token_count": 20_000, "context_ratio": 0.1})
        snapshot_before = self._snapshot(session)
        archive_before = self._archive_snapshot(session)

        revived = session.continue_once()

        self.assertEqual(revived["path"], "revived", revived)
        self.assertEqual(self._snapshot(session), snapshot_before,
                         "the revive wrote on the original")
        self.assertEqual(self._archive_snapshot(session), archive_before,
                         "the revive changed the archive")

        # The impossible path, on its own original: an archive cannot be taken
        # away (`turnstone.turn` refuses unlink for everyone), so "forgotten and
        # nothing archived" is a second fixture rather than a mutation of the
        # first one.
        lost = self._closed_session(E2E_LOST_WS)
        self._forget(E2E_LOST_WS, lost)
        lost_before = self._snapshot(lost)

        impossible = lost.continue_once()

        self.assertEqual(impossible["path"], "impossible", impossible)
        self.assertEqual(self._snapshot(lost), lost_before,
                         "the impossible path wrote on the session it left the "
                         "user in")

    def test_no_path_adds_or_supersedes_an_original_archive_row(self):
        """The archive is append-only, and a continuation must not rewrite it.

        The archive is what a revive is rebuilt FROM, so a path that "tidied" it
        — superseding a turn it replayed, or re-stamping an ordinal — would
        corrupt the only copy of a conversation Turnstone no longer has. Asserted
        as the exact row set, not a count: a supersession keeps the count and
        loses the conversation.
        """
        session = self._closed_session(E2E_GONE_WS)
        self._forget(E2E_GONE_WS, session)
        self._archive(session, _chat(6))
        before = self._archive_snapshot(session)
        self.assertTrue(before, "the fixture archived nothing to protect")

        session.continue_once()

        self.assertEqual(self._archive_snapshot(session), before,
                         "the revive rewrote the archive it replayed from")
