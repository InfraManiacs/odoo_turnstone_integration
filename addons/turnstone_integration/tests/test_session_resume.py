"""The "Turnstone still has it" path: resume a closed session's workstream.

WHY THIS FILE EXISTS

`_try_resume()` is the remote half of reopening a closed conversation, and it
makes four separate claims that each have a way of failing that looks like
success:

1. **It resumes.** A closed session comes back usable, and the workstream the
   session now uses carries the whole prior transcript. Measured against the
   mock — the transcript assertion is the one that fails an implementation that
   cleared `closed` and pointed the row at nothing.
2. **A live workstream is REUSED, not forked.** Forking a running workstream
   would split one conversation across two ids for nothing, so the case is here
   to fail an implementation that always forks.
3. **A gone workstream is reported, not raised.** 404 is a normal outcome
   (#5941 falls through to the archive path on it) and is asserted as a return
   value with `resumable: False`; an implementation that raised would break the
   caller, and one that resumed anyway would hand the user a chat whose sends
   all fail.
4. **Two calls never make two workstreams.** Asserted as the mock's workstream
   COUNT, not just "the second call returned" — a resume that forked a second
   time would pass any per-call assertion.

The idempotency test has a second half that matters more than the first: Odoo
re-runs a handler whose local write loses a retryable race, so the fork presents
a `ws_id` derived from the row rather than a fresh one, and a 409 for it is
adopted. That is tested by calling the client twice with the same derived id,
because that is what a re-run looks like from the server's side.

WHAT IS NOT HERE

* **The local half.** `_resume_closed()` and `_revive_closed()` are
  `test_session_continuation.py`'s; this file uses the first and never calls the
  second.
* **The archive path.** Seeding a new session from `turnstone.turn` is #5940's,
  and the only thing asserted about it here is that a 404 does *not* take it.
* **The choice between the two.** #5941 reads this method's result; the contract
  it returns is pinned here, and nothing more.
* **Live Turnstone.** Every request goes to the mock
  (`common.TurnstoneTransactionCase` pins the socket). The shapes asserted are
  the ones OTI-5937 measured on 1.8.3.
"""

from odoo.exceptions import AccessError
from odoo.tests import new_test_user

from ..models.turnstone_client import TurnstoneConflict, TurnstoneError
from .common import TurnstoneTransactionCase

SESSION = "turnstone.session"

#: Pinned workstream ids, so a fixture reads as the arrangement it is.
CLOSED_WS = "ws-resume-closed"
LIVE_WS = "ws-resume-live"
GONE_WS = "ws-resume-gone"

#: The transcript the closed fixture carries. Two turns, so "the whole prior
#: transcript" is a claim about more than one row — an implementation that
#: cloned only the last turn would pass a one-row assertion.
TRANSCRIPT = [
    {"role": "user", "content": "what changed this week?"},
    {"role": "assistant", "content": "two deploys and a rollback"},
]


class TestTryResume(TurnstoneTransactionCase):
    """Resuming a closed session whose workstream Turnstone still holds."""

    def setUp(self):
        super().setUp()
        # The remote is CLOSED and carries a real transcript. Seeded rather than
        # closed through `action_close`, because the mock's close is a 501 stub
        # (its README's divergence table says so) and this case is about what
        # happens to an already-closed workstream, not about closing one.
        self.mock.seed_transcript(
            CLOSED_WS, TRANSCRIPT, state="closed",
            persona="researcher", skill="ask-the-desk",
        )
        self.session = self.make_session(name="Closed chat", ws_id=CLOSED_WS)
        # Closed the way `action_close` leaves it: the state is what a resume is
        # defined against, and the remote workstream is still there.
        self.session.sudo().write({"state": "closed"})

    # -- helpers -----------------------------------------------------------

    def _workstream(self, ws_id):
        for row in self.mock.workstreams():
            if row["id"] == ws_id:
                return row
        return None

    def _fork_rows(self):
        """Every workstream on the mock except the fixture's closed source."""
        return [row for row in self.mock.workstreams() if row["id"] != CLOSED_WS]

    # -- claim 1: it resumes, and the transcript comes with it --------------

    def test_a_closed_session_comes_back_usable(self):
        """The one line the whole feature exists for: closed becomes usable."""
        result = self.session._try_resume()

        self.assertTrue(result["resumable"], result)
        self.assertTrue(result["resumed"], result)
        self.assertEqual(result["method"], "forked",
                         "a closed remote can only be carried on by forking it")
        self.assertEqual(self.session.state, "idle",
                         "the session is usable again, not merely un-flagged")
        self.assertEqual(self.session.continuation_path, "resumed",
                         "the act is recorded through #5938's machinery")

    def test_the_resumed_workstream_carries_the_full_prior_transcript(self):
        """Claim 2 of the ticket, asserted on the REMOTE side and on the mirror.

        Both halves matter and neither implies the other: the fork on the server
        is where a later send gets its history, and the mirrored rows are what
        the user reads back. An implementation that reused the closed id (and
        the real server refuses prompts on a closed workstream) or forked an
        empty workstream fails one or the other.
        """
        result = self.session._try_resume()

        fork = self._workstream(result["ws_id"])
        self.assertIsNotNone(fork, "the resume did not leave a workstream behind")
        self.assertEqual(
            [row["content"] for row in fork["messages"]],
            [row["content"] for row in TRANSCRIPT],
            "the fork does not hold the source's transcript",
        )
        # The mirror, read back from the Odoo rows rather than from `result`.
        self.assertEqual(
            [(m.role, m.body) for m in self.session.message_ids.sorted("sequence")],
            [("user", "what changed this week?"), ("assistant", "two deploys and a rollback")],
            "the session does not show the conversation it resumed",
        )

    def test_the_fork_carries_the_persona_and_skill_the_source_ran_with(self):
        """The rest of what OTI-5937 measured arriving, and it is not cosmetic.

        A fork that lost the persona would answer the rest of the conversation in
        a different voice than the transcript it is carrying. The source's
        persona here is deliberately NOT the kind default, so an implementation
        that let the create re-apply defaults fails.
        """
        result = self.session._try_resume()

        fork = self._workstream(result["ws_id"])
        self.assertEqual(fork["persona"], "researcher")
        self.assertEqual(fork["skill"], "ask-the-desk")

    def test_the_fork_is_a_new_workstream_and_the_source_is_untouched(self):
        """A fork is additive: the closed source stays exactly as it was.

        That is measured behaviour (OTI-5937) and the reason resume is safe to
        run against a workstream nobody wants disturbed. It also means the row
        must move to the fork — a resume that left `ws_id` on the closed source
        would keep sending to a workstream the server refuses.
        """
        before = self._workstream(CLOSED_WS)

        result = self.session._try_resume()

        after = self._workstream(CLOSED_WS)
        self.assertEqual(after["state"], "closed", "the source was reopened or re-stated")
        self.assertEqual(after["messages"], before["messages"],
                         "the fork wrote to the source's transcript")
        self.assertNotEqual(result["ws_id"], CLOSED_WS,
                            "the session still points at the closed workstream")
        self.assertEqual(self.session.ws_id, result["ws_id"])

    def test_the_resumed_conversation_can_take_another_message(self):
        """A resume that cannot be typed into has not resumed anything.

        This is the assertion the whole ticket is really about, and it can fail
        while every one above passes: pointing the row at a closed workstream
        leaves a session that reads as `idle` and refuses every send on the
        server. So the resume is exercised by sending.
        """
        self.session._try_resume()

        self.session.action_send("and what about next week?")

        fork = self._workstream(self.session.ws_id)
        self.assertIn("and what about next week?",
                      [row["content"] for row in fork["messages"]],
                      "the message did not reach the resumed workstream")

    # -- claim 2: a live workstream is reused, not forked ------------------

    def test_a_live_workstream_is_reused_and_nothing_is_forked(self):
        """Reusing costs no workstream, so only a CLOSED remote is worth forking.

        A closed *local* session whose remote is still live is the ordinary case
        after a soft close: the conversation never stopped existing, so nothing
        needs copying. Asserted as "the mock gained no workstream", because
        "it returned reused" alone would pass for an implementation that forked
        and then reported reuse.
        """
        self.mock.seed_transcript(
            LIVE_WS, TRANSCRIPT, state="idle", persona="researcher",
        )
        session = self.make_session(name="Soft-closed chat", ws_id=LIVE_WS)
        session.sudo().write({"state": "closed"})
        before = len(self.mock.workstreams())

        result = session._try_resume()

        self.assertTrue(result["resumable"], result)
        self.assertEqual(result["method"], "reused", result)
        self.assertEqual(result["ws_id"], LIVE_WS, "it did not keep the live workstream")
        self.assertEqual(session.ws_id, LIVE_WS)
        self.assertEqual(len(self.mock.workstreams()), before,
                         "a live workstream was forked; one conversation now has two ids")
        self.assertEqual(session.state, "idle")
        self.assertEqual(session.continuation_path, "resumed")

    # -- claim 3: gone is a result, not an exception ----------------------

    def test_a_gone_workstream_is_reported_as_not_resumable(self):
        """Claim 3: 404 is the archive path's cue, so it must be a value.

        An implementation that raised would take the caller down with it; one
        that resumed anyway would hand the user an idle session whose every send
        404s. Both are checked here: the return value, and the row that must not
        have moved.
        """
        self.mock.expire_workstream(CLOSED_WS, reason="OTI-5939 gone case")

        result = self.session._try_resume()

        self.assertFalse(result["resumable"], result)
        self.assertFalse(result["resumed"], result)
        self.assertIsNone(result["method"], result)
        self.assertEqual(result["reason"], "gone")
        self.assertTrue(result["detail"], "the caller has nothing to show a user")
        self.assertEqual(self.session.state, "closed", "a refused resume changed the state")
        self.assertFalse(self.session.continuation_path)
        self.assertEqual(self.session.ws_id, CLOSED_WS,
                         "the row was moved to a workstream that does not exist")

    def test_a_gone_workstream_is_recorded_so_the_caller_can_act_on_it(self):
        """The 404 is recorded once, and the transcript is kept.

        `remote_gone` is what #5941 and `_resume_closed()` read, and keeping the
        transcript is the point: a closed session's local copy is the only one
        left, so clearing it would delete the thing the user came back for.
        """
        self.env["turnstone.message"]._replace_transcript(
            self.session, [{"role": "user", "content": "the only copy"}],
            authoritative=True,
        )
        self.mock.expire_workstream(CLOSED_WS, reason="OTI-5939 gone recording")

        self.session._try_resume()

        self.assertTrue(self.session.remote_gone)
        self.assertEqual([m.body for m in self.session.message_ids], ["the only copy"],
                         "the local transcript was thrown away with the remote")

    def test_a_session_already_marked_gone_makes_no_request_at_all(self):
        """`remote_gone` is a recorded fact, so probing again is a wasted call.

        It is also the case a caller retries: #5941 may run this before deciding
        to revive, and a probe per retry is a request per retry.

        Counted as "no request for THIS workstream" rather than "no request at
        all", because reading the log is itself a request the mock records — the
        fixture's control plane shares the same counter as the addon's calls.
        """
        self.session.sudo().write({"remote_gone": True})

        probe_path = "/v1/api/cluster/ws/%s/detail" % CLOSED_WS
        before = len(self.mock.request_log(path_prefix=probe_path, limit=500))

        result = self.session._try_resume()

        self.assertFalse(result["resumable"], result)
        self.assertEqual(result["reason"], "gone")
        self.assertEqual(
            len(self.mock.request_log(path_prefix=probe_path, limit=500)), before,
            "a recorded 404 was probed again",
        )

    def test_a_transport_failure_still_raises(self):
        """Only a 404 is a statement about the session; the rest is the connection.

        A 500 reported as "not resumable" would send the caller to the archive
        path and re-seed a conversation Turnstone still has, because the server
        was having a bad minute. The distinction is `_fetch_detail`'s and this
        case pins that `_try_resume` keeps it.
        """
        self.connection.sudo().write({"api_token": "definitely-wrong"})

        with self.assertRaises(TurnstoneError):
            self.session._try_resume()

        self.assertFalse(self.session.remote_gone,
                         "a rejected token was recorded as 'the workstream is gone'")

    # -- claim 4: idempotent ----------------------------------------------

    def test_resuming_twice_creates_one_workstream(self):
        """Claim 4, asserted as a workstream COUNT on the mock.

        A per-session assertion ("it is idle and resumed") passes just as well
        for an implementation that forked a second workstream and pointed the row
        at it, which is exactly the duplicate this case exists to catch.
        """
        first = self.session._try_resume()
        second = self.session._try_resume()

        self.assertEqual(len(self._fork_rows()), 1,
                         "the second resume forked a second workstream")
        self.assertEqual(second["ws_id"], first["ws_id"],
                         "the session moved to a different workstream on a repeat")
        self.assertEqual(self.session.ws_id, first["ws_id"])
        self.assertEqual(second["reason"], "already_open",
                         "a repeat reported work it did not do")

    def test_a_repeated_call_is_not_a_second_act(self):
        """One act, one audit row — the same rule `_resume_closed` follows."""
        self.session._try_resume()
        self.session._try_resume()

        entries = self.env["turnstone.audit.log"].sudo().search([
            ("session_id", "=", self.session.id),
            ("action", "=", "session_resume"),
        ])
        self.assertEqual(len(entries), 1, "two resumes logged one act as two")

    def test_the_fork_id_is_derived_so_a_re_run_adopts_instead_of_forking(self):
        """The half that actually bites: Odoo re-running the handler.

        A re-run of this same logical resume is not a second call to
        `_try_resume` — it is the same call again after a rollback, so the row
        still reads `closed` and the probe still says `closed`. What makes it
        safe is that the fork presents an id DERIVED from the row and the source,
        so the server answers 409 and the id is adopted. Driven at the client
        level, because that is the shape a re-run has from the server's side.
        """
        client = self.connection._client()
        derived = self.session._resume_ws_id(CLOSED_WS)

        first = client.create_session(
            kind="interactive", resume_ws=CLOSED_WS, resume_ws_exact=True,
            ws_id=derived,
        )
        self.assertTrue(first.get("resumed"), first)
        with self.assertRaises(TurnstoneConflict):
            # The second create with the same id is refused by the server, which
            # is exactly what `_try_resume` catches and turns into an adoption.
            client.create_session(
                kind="interactive", resume_ws=CLOSED_WS, resume_ws_exact=True,
                ws_id=derived,
            )

        self.assertEqual(len(self._fork_rows()), 1, "the retry made a second workstream")

    def test_the_derived_id_depends_on_the_row_and_the_source(self):
        """Distinct resumes must not collide with each other.

        The id is the idempotency token, so two DIFFERENT resumes presenting the
        same one would make the second adopt the first's fork — a conversation
        silently replaced by another. Different source, and different session,
        both have to give a different id.
        """
        other = self.make_session(name="Another chat", ws_id="ws-resume-other")

        ids = {
            self.session._resume_ws_id(CLOSED_WS),
            self.session._resume_ws_id("ws-resume-second"),
            other._resume_ws_id(CLOSED_WS),
        }

        self.assertEqual(len(ids), 3, "two distinct resumes share an idempotency key")

    # -- the calls this must not make -------------------------------------

    def test_the_request_it_sends_is_a_resume_and_not_a_plain_create(self):
        """What Turnstone is asked for, read from the mock's own request log.

        A fork that forgot `resume_ws` would be a fresh empty workstream — the
        session would come back usable with the conversation gone, which no
        assertion about `state` would catch. `resume_ws_exact` is asserted too:
        without it an alias/prefix can resolve the id to a different row.

        The log stores the body as a TRUNCATED STRING (`_body_preview`), not as
        parsed JSON, so this reads it as text. That is deliberate: the log is a
        human debugging surface, and parsing it here would pin a shape the mock
        does not promise.
        """
        self.session._try_resume()

        creates = [
            entry for entry in self.mock.request_log(
                path_prefix="/v1/api/route/workstreams/new", method="POST", limit=500,
            )
        ]
        self.assertEqual(len(creates), 1, "the resume did not make exactly one create")
        body = creates[0].get("body") or ""
        self.assertIn(CLOSED_WS, body,
                      "the create did not ask Turnstone to resume the closed "
                      "workstream; body was %r" % (body,))
        self.assertIn('resume_ws', body,
                      "the create body carries no resume field at all: %r" % (body,))
        self.assertIn("resume_ws_exact", body,
                      "the fork did not disable alias resolution")

    def test_no_archive_row_is_written(self):
        """A resume replays nothing, so it must not touch the archive.

        `turnstone.turn` is append-only and #5940 is defined against it; a resume
        that seeded the archive would make the two paths indistinguishable in the
        one table that is supposed to record what actually happened.

        What the resume DOES do is mirror the fork it just made (that is the
        transcript assertion above), and a mirrored page is archived by
        `_replace_transcript` — which is the archive doing its normal job on a
        server response, not the resume fabricating a seed. So the assertion is
        that no row is *backfilled* and nothing is superseded: the resume adds no
        turn to the archive that the server did not serve.
        """
        self.session._try_resume()

        rows = self.env["turnstone.turn"].sudo().search([
            ("session_id", "=", self.session.id),
        ])
        self.assertFalse(rows.filtered("backfilled"),
                         "a resume wrote a fabricated archive row")
        self.assertFalse(rows.filtered("superseded_at"),
                         "a resume retracted a turn the server did not retract")
        self.assertEqual(
            [row.body for row in rows.sorted("observed_seq")],
            [row["content"] for row in TRANSCRIPT],
            "the archive gained turns the conversation never had",
        )


class TestTryResumeBoundaries(TurnstoneTransactionCase):
    """The shapes that are not a resume at all, and must not pretend to be one."""

    def test_a_session_already_open_needs_nothing_and_costs_nothing(self):
        """`resumable` and `resumed` are different facts, and #5941 reads both.

        A caller may run this on a session it is not sure about; an open one is
        usable and needs no act, so it reports that without a request (a probe
        per call is a request per call on every message, once #5944 exists).
        """
        session = self.make_session(name="Open chat", ws_id=LIVE_WS)
        probe_path = "/v1/api/cluster/ws/%s/detail" % LIVE_WS
        before = len(self.mock.request_log(path_prefix=probe_path, limit=500))

        result = session._try_resume()

        self.assertTrue(result["resumable"], result)
        self.assertFalse(result["resumed"], result)
        self.assertEqual(result["reason"], "already_open")
        self.assertEqual(
            len(self.mock.request_log(path_prefix=probe_path, limit=500)), before,
            "an open session was probed on the server",
        )

    def test_a_session_with_no_workstream_reports_rather_than_raising(self):
        """There is nothing to resume, and the caller's next step is not the archive.

        It cannot be revived either — a session that never started has no
        conversation to replay — so the reason is its own value rather than
        `gone`, which is what sends a caller to #5940.
        """
        draft = self.make_session(name="Never started")

        result = draft._try_resume()

        self.assertFalse(result["resumable"], result)
        self.assertEqual(result["reason"], "no_workstream")
        self.assertEqual(draft.state, "draft", "a draft was moved out of draft")

    def test_a_coordinator_is_reported_not_resumed(self):
        """The console's create declares no resume field, so it cannot be forked.

        Refusing to ask for something the endpoint does not accept is
        `TurnstoneClient.create_session`'s rule; what this pins is that
        `_try_resume` reports it as a fall-through for the caller instead of
        raising on a shape the archive path can still handle.
        """
        self.mock.seed_transcript(CLOSED_WS, TRANSCRIPT, kind="coordinator",
                                  state="closed")
        session = self.make_session(name="Coordinator chat", ws_id=CLOSED_WS,
                                    kind="coordinator")
        session.sudo().write({"state": "closed"})
        before = len(self.mock.workstreams())

        result = session._try_resume()

        self.assertFalse(result["resumable"], result)
        self.assertEqual(result["reason"], "unsupported_kind")
        self.assertEqual(len(self.mock.workstreams()), before,
                         "a coordinator was forked through an endpoint that cannot")
        self.assertEqual(session.state, "closed")

    def test_another_users_conversation_cannot_be_resumed(self):
        """A resume adopts a remote workstream onto a row, so it is owner-only.

        Without `_check_owner` this would be a way to pull somebody else's
        conversation into a session you own — the remote half would fork a
        workstream you are not allowed to read the transcript of.
        """
        self.mock.seed_transcript(CLOSED_WS, TRANSCRIPT, state="closed")
        session = self.make_session(name="Someone else's", ws_id=CLOSED_WS)
        session.sudo().write({"state": "closed"})
        other = new_test_user(
            self.env, login="resume-other", name="Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        before = len(self.mock.workstreams())

        with self.assertRaises(AccessError):
            session.with_user(other)._try_resume()

        self.assertEqual(len(self.mock.workstreams()), before,
                         "a refused resume still made a remote workstream")
        self.assertEqual(session.state, "closed")
        self.assertEqual(session.ws_id, CLOSED_WS,
                         "the refusal moved the row onto a workstream it forked")
