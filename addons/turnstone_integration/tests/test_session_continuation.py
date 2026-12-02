"""A conversation can carry on from another one, and the old one stays true.

WHY THIS FILE EXISTS

``resume_ws`` forks a CLOSED workstream losslessly — full transcript, persona and
skill intact (``discoveries/turnstone-resume-verification.md``, OTI-5937). That
turns "reopen an old chat" into two different acts, and Odoo has to be able to
tell them apart afterwards:

* **resume** — Turnstone still had the workstream, so the SAME row and the SAME
  workstream carry on. Nothing is duplicated;
* **revive** — Turnstone had forgotten it, so a NEW session is seeded from the
  archive and linked to the one it continues.

This file pins the schema and the two model methods (OTI-5938). The remote half
of each path — the probe, the fork, the seed — is later tickets (#5939, #5940);
what is tested here is what Odoo records, because that is what everything after
this depends on being right.

THE THREE CLAIMS, AND WHY EACH HAS A CASE THAT COULD FAIL IT

1. **Resume updates the existing row and creates none.** Asserted as a row count
   across the whole model, not just "the session has the right state": a resume
   that quietly made a second row would pass a per-session assertion.
2. **Revive creates a new row carrying `continued_from_id`.** Asserted on the
   new row's lineage fields AND on the fields it must copy (agent, connection,
   owner, kind, skill, persona, model, name), so a revive that produced an empty
   shell would fail.
3. **A revive never mutates the original.** Asserted by snapshotting every
   column that a careless implementation would touch — state, name,
   `continuation_path`, `remote_gone`, `sync_note`, `last_activity`,
   `write_date` — and comparing the whole snapshot, because "the original is
   the audit record" is a claim about ALL of it, not about the field the ticket
   happened to name.

Two further cases exist because the absence of a check is invisible otherwise:
the resume refuses a workstream Turnstone has forgotten (404) instead of
clearing `closed` on a session whose remote does not exist, and neither method
touches ``turnstone.turn`` — the archive is append-only by design and both paths
run next to it.

NOT COVERED HERE, AND WHY

* **Any remote call.** Neither method makes one, deliberately: a resume's caller
  may have forked first, and a revive's caller owns the seed. That a fork carries
  the transcript is OTI-5937's finding against a live server; #5939 asserts it
  against the mock.
* **The chat payload.** ``_as_dict()`` gains no keys here — what the client shows
  is #5942/#5943's, and adding keys now would be inventing a contract before the
  screen that reads it exists.
"""

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from .common import TurnstoneTransactionCase

SESSION = "turnstone.session"

#: Distinct logins from every other suite in this module, so sharing a database
#: with them cannot hit a unique-constraint surprise.
CONT_OWNER = "continuation-owner"
CONT_OTHER = "continuation-other"

#: Pinned workstream ids, so a fixture reads as the arrangement it is.
CLOSED_WS = "ws-continuation-closed"
GONE_WS = "ws-continuation-gone"


class TestContinuationSchema(TurnstoneTransactionCase):
    """The fields exist, say what they mean, and refuse the shapes that lie."""

    def test_a_new_session_has_no_lineage(self):
        """Empty is the honest default: this conversation continues nothing.

        Paired with the revive case below, which is what makes it non-vacuous —
        an implementation that always set `continuation_path` would fail here.
        """
        session = self.make_session(name="Standalone", ws_id=CLOSED_WS)
        self.assertFalse(session.continued_from_id)
        self.assertFalse(session.continuation_path)
        self.assertFalse(session.continued_to_ids)

    def test_the_link_is_a_set_null_pointer_not_a_cascade(self):
        """Deleting the original must not delete what came after it.

        `ondelete` is the difference between a lineage and a trap: a cascade
        would let tidying up one old row destroy every conversation that
        continued it, and the rows that survive are the ones a reader came back
        for.
        """
        field = self.env[SESSION]._fields["continued_from_id"]
        self.assertEqual(field.comodel_name, SESSION)
        self.assertEqual(field.ondelete, "set null")
        self.assertTrue(field.index, "lineage is read by id, so it needs an index")

    def test_the_path_marker_offers_exactly_the_two_paths(self):
        """`resumed` and `revived`, because there is no third way back.

        Pinned as a set rather than a length: a third value would be a new path
        somebody added without deciding what it means, and both callers select
        on these two spellings.
        """
        field = self.env[SESSION]._fields["continuation_path"]
        self.assertEqual({key for key, _label in field.selection},
                         {"resumed", "revived"})


class TestResume(TurnstoneTransactionCase):
    """The "Turnstone still has it" half: the SAME row continues."""

    def setUp(self):
        super().setUp()
        self.mock.seed_transcript(
            CLOSED_WS, [{"role": "user", "content": "what changed this week?"}],
        )
        self.session = self.make_session(name="Closed chat", ws_id=CLOSED_WS)
        # Closed the way `action_close` leaves it: the state is what a resume
        # is defined against, and the remote workstream is still there.
        self.session.sudo().write({"state": "closed"})

    def test_resuming_updates_the_same_row_and_creates_none(self):
        """Claim 2 of the ticket, asserted as a row count across the model.

        The count is the assertion that matters. A per-session check ("this
        session is idle now") passes just as well for an implementation that
        made a second row and pointed at it, which is exactly the duplicate this
        half of the feature exists to avoid.
        """
        before = self.env[SESSION].sudo().search_count([])

        resumed = self.session._resume_closed()

        self.assertEqual(resumed, self.session, "the same row continues")
        self.assertEqual(self.env[SESSION].sudo().search_count([]), before,
                         "a resume must not create a session row")
        self.assertEqual(resumed.state, "idle")
        self.assertEqual(resumed.continuation_path, "resumed")
        self.assertFalse(resumed.continued_from_id,
                         "a resume continues nothing: it IS the conversation")

    def test_resuming_keeps_the_workstream_it_resumed(self):
        """`ws_id` is untouched — a resume has nothing to point elsewhere.

        The fork case (a caller that forks first and writes the new id) is
        #5939's; what this pins is that the local half does not invent a new id
        and so cannot orphan the workstream it was asked to resume.
        """
        self.session._resume_closed()
        self.assertEqual(self.session.ws_id, CLOSED_WS)

    def test_resuming_records_the_act_once(self):
        """Idempotent: a retry is not a second act, and the trail says so.

        A caller may retry — Odoo re-runs a handler whose write loses a race —
        so the method has to be safe to repeat, and a trail with two "resumed"
        entries for one act is a trail that cannot answer "how many times was
        this picked back up".
        """
        self.session._resume_closed()
        self.session._resume_closed()

        entries = self.env["turnstone.audit.log"].sudo().search([
            ("session_id", "=", self.session.id),
            ("action", "=", "session_resume"),
        ])
        self.assertEqual(len(entries), 1, "one act, one audit row")
        self.assertIn(CLOSED_WS, entries.detail or "",
                      "the trail names the workstream that was resumed")

    def test_a_forgotten_workstream_is_refused_not_resumed(self):
        """A 404 means the archive path, so resuming must not pretend otherwise.

        `remote_gone` is what Odoo recorded when Turnstone answered 404. Clearing
        `closed` here would hand the user a chat whose every send fails, and the
        distinction between the two paths is the whole point of this ticket.
        """
        self.session.sudo().write({"remote_gone": True})

        with self.assertRaises(UserError) as caught:
            self.session._resume_closed()

        self.assertIn("saved transcript", str(caught.exception),
                      "the refusal names the way forward, not just the problem")
        self.assertEqual(self.session.state, "closed",
                         "a refused resume changes nothing")
        self.assertFalse(self.session.continuation_path)

    def test_a_session_with_no_workstream_cannot_be_resumed(self):
        """There is nothing to carry on, and its first send already works.

        Resuming a draft would set `idle` on a session with no remote
        workstream — the "ghost" state the create boundary exists to prevent —
        so it is refused and the message names the real way to start one.
        """
        draft = self.make_session(name="Never started")

        with self.assertRaises(UserError) as caught:
            draft._resume_closed()

        self.assertIn("Send a message", str(caught.exception))
        self.assertEqual(draft.state, "draft")

    def test_an_open_session_is_not_a_resume(self):
        """Only a closed conversation can be resumed; stamping an open one lies.

        Without this, `_resume_closed` on a live session would write
        `continuation_path='resumed'` and the trail would claim an act that
        never happened — and #5944, which reads that field as "already
        continued", would then skip a conversation it should have handled.
        """
        live = self.make_session(name="Still open", ws_id="ws-continuation-live")

        with self.assertRaises(UserError):
            live._resume_closed()

        self.assertFalse(live.continuation_path)


class TestRevive(TurnstoneTransactionCase):
    """The "Turnstone has forgotten it" half: a NEW row, original untouched."""

    def setUp(self):
        super().setUp()
        self.session = self.make_session(
            name="Invoice chase",
            ws_id=GONE_WS,
            state="closed",
            skill="ask-the-desk",
            persona="researcher",
            model_alias="gpt-5",
            remote_gone=True,
            sync_note="Turnstone no longer has this session's workstream.",
        )
        # Archive rows, because a revive is defined against a conversation that
        # has a transcript and the rule this class pins is that the archive is
        # not touched either.
        self.env["turnstone.message"]._replace_transcript(
            self.session,
            [
                {"role": "user", "content": "chase invoice 42"},
                {"role": "assistant", "content": "it is overdue"},
            ],
        )

    # -- helpers -----------------------------------------------------------

    def _snapshot(self, session):
        """Every column of the row, so "untouched" can mean all of it."""
        session.invalidate_recordset()
        return {
            name: session.read([name])[0][name]
            for name in session._fields
            if session._fields[name].store and not session._fields[name].relational
        }

    def _archive_rows(self):
        return self.env["turnstone.turn"].sudo().search(
            [("session_id", "=", self.session.id)], order="observed_seq asc",
        )

    # -- the lineage -------------------------------------------------------

    def test_reviving_creates_a_new_row_carrying_the_lineage(self):
        """Claim 3: a new session, linked to the one it continues."""
        before = self.env[SESSION].sudo().search_count([])

        new = self.session._revive_closed()

        self.assertEqual(self.env[SESSION].sudo().search_count([]), before + 1,
                         "a revive is exactly one new row")
        self.assertNotEqual(new, self.session, "the new row is not the old one")
        self.assertEqual(new.continued_from_id, self.session,
                         "the new row points at the conversation it continues")
        self.assertEqual(new.continuation_path, "revived")

    def test_the_new_row_carries_the_agent_connection_and_name_lineage(self):
        """The lineage the ticket names: agent, connection, name — and the rest.

        A revive that produced an empty shell would pass the link assertions
        above and be useless: the user's conversation has to look like their
        conversation. Owner, kind, skill, persona and model are here for the same
        reason — each one is something the new session cannot recover on its own
        once the old workstream is gone.
        """
        new = self.session._revive_closed()

        self.assertEqual(new.name, "Invoice chase")
        self.assertEqual(new.agent_id, self.session.agent_id)
        self.assertEqual(new.connection_id, self.session.connection_id)
        self.assertEqual(new.user_id, self.session.user_id)
        self.assertEqual(new.kind, self.session.kind)
        self.assertEqual(new.skill, "ask-the-desk")
        self.assertEqual(new.persona, "researcher")
        self.assertEqual(new.model_alias, "gpt-5")

    def test_the_new_row_does_not_inherit_the_dead_workstream(self):
        """What identifies the OLD workstream must not be copied onto the new one.

        `ws_id` copied over would make two Odoo rows mirror one workstream, and
        `remote_gone` copied over would make the new conversation start out
        believing Turnstone has forgotten it — which is the opposite of true:
        the new session has no workstream yet, and its first send creates one.
        """
        new = self.session._revive_closed()

        self.assertFalse(new.ws_id, "the new session has no workstream yet")
        self.assertFalse(new.remote_gone)
        self.assertFalse(new.sync_note)
        self.assertEqual(new.state, "draft")
        self.assertTrue(new.active, "a continued conversation belongs in the sidebar")

    def test_the_original_is_never_mutated(self):
        """Claim 4, asserted over the WHOLE row rather than one field.

        The ticket says the original is the audit record, so the check is a
        full-column snapshot: state, name, `continuation_path`, `remote_gone`,
        `sync_note`, counters, `last_activity` and `write_date` included. A
        revive that stamped "revived" on the original would fail here — and that
        is the tempting implementation, because the reverse link is free from
        `continued_to_ids` and writing it looks helpful.
        """
        before = self._snapshot(self.session)

        self.session._revive_closed()

        self.assertEqual(self._snapshot(self.session), before,
                         "a revive must not write a single column of the original")

    def test_the_reverse_link_is_derived_and_costs_no_write(self):
        """Both directions, one stored pointer — the design's own requirement.

        `design/resurrection-ux.md` §4 asks for a link each way and the backend
        note asks for it to be cheap. It is: `continued_to_ids` is an inverse of
        the pointer on the newer row, so the original can answer "was this ever
        continued, and where" without a stored column that a revive would have
        had to write on the audit record.
        """
        new = self.session._revive_closed()

        self.assertEqual(self.session.continued_to_ids, new)
        self.assertIn(new, self.session.continued_to_ids)

    def test_the_archive_is_untouched_by_a_revive(self):
        """`turnstone.turn` is append-only, and neither path runs next to it.

        The archive is what the seed is built FROM (#5940); a revive that
        reordered, re-stamped or rewrote a turn would corrupt the only durable
        copy of the conversation at the exact moment it is being relied on.
        """
        rows = self._archive_rows()
        self.assertTrue(rows, "the fixture has an archive to protect")
        before = [(row.observed_seq, row.body, row.superseded_at) for row in rows]

        self.session._revive_closed()

        self.assertEqual(
            [(row.observed_seq, row.body, row.superseded_at)
             for row in self._archive_rows()],
            before,
        )

    def test_reviving_twice_chains_instead_of_reusing(self):
        """A conversation can be forgotten twice, and the lineage says so.

        The second revive continues the FIRST revive, not the original — three
        rows for three lives of one work item, which is the honest shape
        (`design/resurrection-ux.md` §5). Reusing the first revive would instead
        put two conversations' history in one row.
        """
        first = self.session._revive_closed()
        second = first._revive_closed()

        self.assertEqual(second.continued_from_id, first)
        self.assertEqual(first.continued_from_id, self.session)
        self.assertEqual(len(self.session.continued_to_ids), 1,
                         "the original was continued once, by the first revive")

    def test_a_caller_can_supply_what_it_knows(self):
        """`#5940` needs to record the seed and the workstream it created.

        Overrides exist so the caller that owns the remote half can store what it
        did without a second write path.
        """
        new = self.session._revive_closed(
            name="Invoice chase (2)",
            ws_id="ws-continuation-new",
            state="idle",
        )

        self.assertEqual(new.name, "Invoice chase (2)")
        self.assertEqual(new.ws_id, "ws-continuation-new")
        self.assertEqual(new.state, "idle")
        self.assertEqual(new.continuation_path, "revived")
        self.assertEqual(new.continued_from_id, self.session)

    def test_a_caller_cannot_redefine_what_the_new_row_is(self):
        """Overrides stop at the fields that make the new row claim something.

        Each of these would be a real bug rather than a stylistic one:
        `continued_from_id` elsewhere makes one conversation's history look like
        another's, `user_id` plants the row in somebody else's work list,
        `remote_gone` says the NEW session is the one Turnstone forgot, and the
        archive-coverage pair describes the OLD archive. Refused, not silently
        dropped, so a caller is told its value did not take.
        """
        for field, value in (
            ("continued_from_id", False),
            ("continuation_path", "resumed"),
            ("user_id", self.admin_user.id),
            ("remote_gone", True),
            ("observed_from_start", True),
            ("observed_note", "invented"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(UserError):
                    self.session._revive_closed(**{field: value})

        self.assertFalse(self.env[SESSION].sudo().search([
            ("continued_from_id", "=", self.session.id),
        ]), "a refused revive leaves no row behind")

    def test_reviving_records_the_act_against_the_new_session(self):
        """The trail names the continuation, and names it on the new row.

        Logged against the new session because that is the record whose history
        begins here — and the entry names the old one, so "where did this come
        from" is answerable from the log alone.
        """
        new = self.session._revive_closed()

        entry = self.env["turnstone.audit.log"].sudo().search([
            ("session_id", "=", new.id),
            ("action", "=", "session_revive"),
        ])
        self.assertEqual(len(entry), 1)
        self.assertIn(str(self.session.id), entry.detail or "")
        self.assertFalse(self.env["turnstone.audit.log"].sudo().search([
            ("session_id", "=", self.session.id),
            ("action", "=", "session_revive"),
        ]), "the original's trail gains nothing: nothing happened to it")

    def test_somebody_elses_conversation_cannot_be_revived(self):
        """A revive creates a row the caller would own, so it is an access door.

        Without `_check_owner`, any Turnstone User could pass another person's
        session id and receive a copy of it — transcript lineage and all — as
        their own record. The original is not mutated either way, which is
        exactly why this has to be checked here rather than left to the write.
        """
        other = new_test_user(
            self.env, login=CONT_OTHER, name="Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )

        with self.assertRaises(AccessError):
            self.session.with_user(other)._revive_closed()

        self.assertFalse(self.env[SESSION].sudo().search([
            ("continued_from_id", "=", self.session.id),
        ]), "the refusal left no row behind")
