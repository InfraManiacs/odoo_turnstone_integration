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

This file pins the schema, the two model methods (OTI-5938) and the CHOOSER
that decides between them (OTI-5941). The remote half of each path — the probe,
the fork, the seed — is later tickets (#5939, #5940); what is tested here is
what Odoo records, because that is what everything after this depends on being
right.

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

THE CHOOSER (OTI-5941), AND ITS FOUR CLAIMS

`continue_conversation()` runs the ladder `decisions/002` fixes — resume, else
revive, else an honest failure — and reports which rung answered. Its claims
are in `TestChooserResumes` / `TestChooserRevives` / `TestChooserImpossible` /
`TestChooserDoesNotSwallowFailures` / `TestChooserAccess`, below the schema and
primitive classes. The one that is a rule rather than a behaviour: **a failure
is never a fall-through.** A 500 or a 401 from the resume probe must reach the
user as the failure it is, because reading it as "not resumable" would re-seed
a conversation Turnstone still holds.

NOT COVERED HERE, AND WHY

* **Any remote call from the two local primitives.** Neither makes one,
  deliberately: a resume's caller may have forked first, and a revive's caller
  owns the seed. That a fork carries the transcript is OTI-5937's finding
  against a live server; #5939 asserts it against the mock.
* **The two remote halves' own contracts.** `_try_resume()` is
  `test_session_resume.py`'s and `_revive_from_archive()`'s tiers are
  `test_session_revive.py`'s; the chooser's cases use them and assert what it
  reports about them.
* **The chat payload.** ``_as_dict()`` gains no keys here — what the client shows
  is #5942/#5943's, and adding keys now would be inventing a contract before the
  screen that reads it exists.
"""

import io
import urllib.error
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from ..models.turnstone_client import TurnstoneError
from .common import TurnstoneTransactionCase

SESSION = "turnstone.session"

#: Distinct logins from every other suite in this module, so sharing a database
#: with them cannot hit a unique-constraint surprise.
CONT_OWNER = "continuation-owner"
CONT_OTHER = "continuation-other"

#: Pinned workstream ids, so a fixture reads as the arrangement it is.
CLOSED_WS = "ws-continuation-closed"
GONE_WS = "ws-continuation-gone"

#: The chooser's own fixtures, distinct from the two above so a class-level
#: seed in one part of this file cannot collide with another's.
CHOOSER_CLOSED_WS = "ws-chooser-closed"
CHOOSER_LIVE_WS = "ws-chooser-live"
CHOOSER_GONE_WS = "ws-chooser-gone"

#: The transcript a resumable fixture carries. Two turns, so "the whole prior
#: transcript" is a claim about more than one row.
CHOOSER_TRANSCRIPT = [
    {"role": "user", "content": "what changed this week?"},
    {"role": "assistant", "content": "two deploys and a rollback"},
]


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


# =========================================================================
# THE CHOOSER (OTI-5941) — which way does this conversation carry on?
# =========================================================================
#
# Everything below tests `continue_conversation()`: the ladder, what it reports,
# and — the rule that matters most — that a FAILURE from the resume probe is
# never converted into a revive. The two primitive classes above test what Odoo
# records for each path; these test which path is chosen, and they do it against
# the mock rather than against stubs of the two path methods. A stub of
# `_try_resume` would only prove the stub agreed with itself; the fixtures here
# are the mock's real control plane (a seeded closed workstream, the retention
# switch, a 500 injected at the socket) so a case can fail for a reason a real
# server would produce.


def _archived_turn(role, body, seq, **extra):
    """One archived turn, in `_read_transcript`'s shape."""
    return dict(
        {"seq": seq, "role": role, "body": body, "tool_names": "", "truncated": False},
        **extra
    )


def _archived_chat(count, size=40):
    """`count` alternating turns of roughly `size` characters each.

    Distinct text per row on purpose: a fixture where every turn reads "ok"
    could not tell a faithful replay from a repeated one, and the replay tier's
    whole claim is that the transcript's own words survive.
    """
    turns = []
    for n in range(count):
        body = ("turn %d " % n) + ("x" * size)
        turns.append(_archived_turn("user" if n % 2 == 0 else "assistant", body, n + 1))
    return turns


def _archived_tool_heavy(tool_rows, size=4000):
    """Alternating user/tool turns: the profile a replay cannot serve (§3.2).

    Each tool result is costed at 2.5 characters per token, so `n` rows of
    `size` characters are roughly ``n * size / 2.5`` tokens — the number the
    ladder has to get right, and the one a flat chars/4 under-counts by 70%.
    """
    turns = []
    for n in range(tool_rows):
        turns.append(_archived_turn("user", "please run step %d" % n, 2 * n + 1))
        turns.append(_archived_turn(
            "tool", '{"rows": [%s]}' % ("x" * size), 2 * n + 2,
            tool_names="pods_list",
        ))
    return turns


class _ServerError:
    """`urlopen` replaced by one that raises the way a broken server does.

    A stand-in for the SOCKET, not for `TurnstoneClient` or for `_try_resume`:
    the real client classifies the status, the real resume turns it into the
    message it raises, and the chooser either propagates it or does not. Only
    the failure is injected, so a case proves the chain rather than proving a
    stub agreed with itself.

    A 500 rather than an unreachable host on purpose: the fixture pins every
    allowed authority (`common._mock_only_urlopen` refuses anything but the
    mock), so pointing the connection at a dead port would make the assertion be
    about the fixture's own `AssertionError`. A 500 is also the more realistic
    transient failure, and the one whose misreading as "gone" would re-seed a
    conversation Turnstone still holds.
    """

    def __init__(self, code=500, body='{"error": "upstream is unwell"}'):
        self.code = code
        self.body = body

    def __call__(self, request, timeout=None):
        raise urllib.error.HTTPError(
            getattr(request, "full_url", str(request)), self.code,
            "Internal Server Error", {}, io.BytesIO(self.body.encode()),
        )


@tagged("post_install", "-at_install")
class _ChooserFixture(TurnstoneTransactionCase):
    """A closed conversation, plus the arranging helpers every branch needs."""

    def _archive(self, turns, session):
        """Plant archived turns. `sudo()` because nobody may write there.

        The same path the sync uses and the only path there is: `turnstone.turn`
        refuses `write()` and `unlink()` for everyone, so the archive is
        append-only by construction. `session` is required rather than defaulted
        to `self.session`: not every chooser class builds its fixture in `setUp`,
        and a default here would turn a forgotten fixture into an
        `AttributeError` instead of a case that reads as the arrangement it is.
        """
        Turn = self.env["turnstone.turn"].sudo()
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

    def _closed_session(self, ws_id, **vals):
        """A session in the state a resume is defined against.

        The remote is arranged separately and left as it is: `state='closed'`
        locally is the question the chooser answers, and each branch's fixture
        controls what the server holds. Written with `sudo()` because `state` is
        a mirror field a user may not set directly.
        """
        session = self.make_session(name="Closed chat", ws_id=ws_id, **vals)
        session.sudo().write({"state": "closed"})
        return session

    def _session_count(self):
        return self.env[SESSION].sudo().search_count([])

    def _workstream_ids(self):
        return self.mock.workstream_ids()


@tagged("post_install", "-at_install")
class TestChooserResumes(_ChooserFixture):
    """Rung 1: Turnstone still has it, and the SAME row carries on."""

    def setUp(self):
        super().setUp()
        self.mock.seed_transcript(
            CHOOSER_CLOSED_WS, CHOOSER_TRANSCRIPT, state="closed",
            persona="researcher", skill="ask-the-desk",
        )
        self.session = self._closed_session(CHOOSER_CLOSED_WS)

    def test_a_closed_workstream_is_resumed_on_the_same_row(self):
        """AC 1: path `resumed`, and `session_id` is THIS row.

        The row count is the assertion that matters. A per-field check ("it says
        resumed") passes just as well for an implementation that revives and then
        mislabels itself, which is exactly the duplicate the first rung exists to
        avoid.
        """
        before = self._session_count()

        result = self.session.continue_conversation()

        self.assertEqual(result["path"], "resumed", result)
        self.assertEqual(result["session_id"], self.session.id,
                         "a resume continues the SAME conversation")
        self.assertEqual(self._session_count(), before,
                         "a resume created a session row; one conversation now "
                         "has two identities")
        self.assertEqual(self.session.state, "idle",
                         "the conversation is usable again, not merely labelled")

    def test_a_resume_is_never_condensed(self):
        """AC 3, in the direction that would otherwise be silently wrong.

        A resume replays NOTHING — the transcript is on the workstream already —
        so there is no summary for the UI to disclose. Reporting `True` here
        would tell the user their conversation had been condensed when the agent
        has every word of it.
        """
        result = self.session.continue_conversation()

        self.assertFalse(result["condensed"],
                         "a resume replays nothing, so nothing was condensed")
        self.assertFalse(self.session.revive_seed,
                         "a resume seeded the archive into the row")

    def test_the_result_carries_what_the_caller_needs_to_act(self):
        """AC 3 of the ticket: which path, where to go, and what it cost.

        Read as a contract rather than a bag of keys: the UI routes to
        `session_id`, decides the disclosure from `condensed`, and shows nothing
        from `reason` when the path is not `impossible`. The extras are named
        here so a caller may rely on them.
        """
        result = self.session.continue_conversation()

        for key in ("path", "session_id", "condensed", "reason",
                    "ws_id", "resumed", "method", "tier"):
            self.assertIn(key, result, "%s is missing from the contract" % key)
        self.assertEqual(result["ws_id"], self.session.ws_id,
                         "a resume keeps the workstream it now uses")
        self.assertTrue(result["resumed"],
                        "a CLOSED session needed carrying on, so this call did it")
        self.assertEqual(result["method"], "forked",
                         "a closed remote is carried on by forking it")
        self.assertEqual(result["reason"], "",
                         "reason is for an impossible path, and this is not one")
        self.assertFalse(result["condensed"])

    def test_a_live_workstream_resumes_without_forking_anything(self):
        """The cheaper half of the rung: it is already usable, so nothing runs.

        `resumed` and `resumable` are different facts (#5939's contract), and a
        caller that treats "resumed" as "an act happened" would log one that did
        not. The mock's workstream COUNT is what proves no fork was made.
        """
        self.mock.seed_transcript(CHOOSER_LIVE_WS, CHOOSER_TRANSCRIPT, state="idle")
        session = self._closed_session(CHOOSER_LIVE_WS)
        before = self._workstream_ids()

        result = session.continue_conversation()

        self.assertEqual(result["path"], "resumed", result)
        self.assertEqual(result["session_id"], session.id)
        self.assertEqual(result["ws_id"], CHOOSER_LIVE_WS)
        self.assertEqual(sorted(self._workstream_ids()), sorted(before),
                         "a live workstream was forked; one conversation now has "
                         "two remote ids")
        self.assertEqual(session.state, "idle")
        self.assertFalse(result["condensed"])


@tagged("post_install", "-at_install")
class TestChooserRevives(_ChooserFixture):
    """Rung 2: Turnstone forgot it, the archive gives it back."""

    def setUp(self):
        super().setUp()
        # Gone on the server AND recorded as gone locally, which is the state
        # #5939 leaves behind after a probe answered 404. The retention policy is
        # switched on so the 404 is one the mock really produced rather than a
        # mock that never forgets — the same arrangement the durability suite
        # uses, for the same reason.
        self.mock.seed_transcript(CHOOSER_GONE_WS, CHOOSER_TRANSCRIPT, state="closed")
        self.mock.set_retention(max_workstreams=1)
        self.assertTrue(
            self.mock.retention()["current"]["enabled"],
            "retention did not turn on, so this class cannot prove the server "
            "forgot the conversation",
        )
        self.mock.expire_workstream(CHOOSER_GONE_WS, reason="OTI-5941 revive branch")
        self.assertNotIn(CHOOSER_GONE_WS, self._workstream_ids(),
                         "the workstream this class needs forgotten is still there")
        self.session = self._closed_session(CHOOSER_GONE_WS)
        self.session.sudo().write({"remote_gone": True})

    def test_a_forgotten_conversation_is_revived_onto_a_new_row(self):
        """AC 1: path `revived`, and `session_id` is the NEW row.

        Both halves are asserted together because either alone is satisfiable
        falsely: an implementation that returned the OLD id would still have
        created the right workstream, and one that created no row would still
        report a plausible id if it made one up.
        """
        self._archive(_archived_chat(6), self.session)
        before = self._session_count()

        result = self.session.continue_conversation()

        self.assertEqual(result["path"], "revived", result)
        self.assertNotEqual(result["session_id"], self.session.id,
                            "a revive must not reuse the original row")
        self.assertEqual(self._session_count(), before + 1,
                         "a revive is exactly one new row")
        new = self.env[SESSION].browse(result["session_id"])
        self.assertEqual(new.continued_from_id, self.session,
                         "the new row points at the conversation it continues")
        self.assertEqual(new.continuation_path, "revived")

    def test_a_conversation_the_server_forgot_is_revived_from_its_archive(self):
        """The archived conversation, which is `state='error'` AND `remote_gone`.

        This is the state the chat is in when Turnstone has answered 404 and Odoo
        kept (or rebuilt) the transcript: `_record_remote_gone(
        keep_transcript=False)` writes `state='error'`, so the row is neither
        `closed` nor live. `_try_resume()` used to test the state before
        `remote_gone`, which made that combination answer `already_open` — the
        caller would then send a message to a workstream the server has deleted,
        and the archive path (the only thing that can carry the conversation on)
        was unreachable from exactly the state the UI puts the user in.

        Asserted on the RESULT and on the new row, because either alone is
        satisfiable falsely: `path` is what the UI acts on, and the new row's
        lineage is what makes the revived conversation findable.
        """
        self._archive(_archived_chat(6), self.session)
        self.session.sudo().write({"state": "error", "remote_gone": True})

        result = self.session.continue_conversation()

        self.assertEqual(result["path"], "revived", result)
        self.assertNotEqual(result["session_id"], self.session.id)
        new = self.env[SESSION].browse(result["session_id"])
        self.assertEqual(new.continued_from_id, self.session)
        self.assertEqual(self.session.state, "error",
                         "the original is the audit record; a revive writes "
                         "nothing on it")

    def test_a_full_replay_is_not_condensed(self):
        """AC 3: a transcript that fits is replayed, so nothing was summarised.

        The window is measured from the mirrored counters (never assumed), so the
        fixture sets them to a size where the honest answer is `replay`. If the
        ladder had quietly fallen to a briefing, `condensed` would be True and
        the UI would disclose a summary the user never got.
        """
        self._archive(_archived_chat(6), self.session)
        self.session.write({"token_count": 20_000, "context_ratio": 0.1})
        self.assertEqual(
            self.session._plan_revive_seed()["tier"], "replay",
            "the fixture must genuinely fit, or this case asserts nothing about "
            "the replay tier",
        )

        result = self.session.continue_conversation()

        self.assertEqual(result["path"], "revived", result)
        self.assertEqual(result["tier"], "replay")
        self.assertFalse(result["condensed"],
                         "a replayed transcript is the whole conversation, so "
                         "nothing was condensed")

    def test_a_condensed_seed_says_so(self):
        """AC 3, the other direction — the one a hard-coded `False` fails.

        A tool-heavy transcript cannot be replayed on any realistic window
        (§3.2's finding), so the revive composes a briefing instead. The user is
        owed that fact before they type: the agent may not remember something,
        and the notice (#5943) is the only place they can learn it.
        """
        self._archive(_archived_tool_heavy(60, size=4000), self.session)
        # A 200k window: `tokens / ratio` = 200,000, which is the size `decisions/
        # 002` §3.2 demonstrates the ladder on — and 60 tool rows of 4,000
        # characters cost ~96,000 tokens against an 80,000-token budget, so this
        # fixture genuinely does not fit. Setting it to 2M instead (ratio 0.05)
        # would make the same transcript replay, and the case would silently
        # assert nothing about the briefing tier.
        self.session.write({"token_count": 20_000, "context_ratio": 0.1})
        self.assertIn(
            self.session._plan_revive_seed()["tier"],
            self.env[SESSION].CONDENSED_TIERS,
            "the fixture must genuinely not fit, or this case asserts nothing "
            "about the briefing tier",
        )

        result = self.session.continue_conversation()

        self.assertEqual(result["path"], "revived", result)
        self.assertTrue(result["condensed"],
                        "the seed was a briefing, so the caller MUST be able to "
                        "say the conversation was summarised")
        self.assertIn(result["tier"], self.env[SESSION].CONDENSED_TIERS)
        new = self.env[SESSION].browse(result["session_id"])
        self.assertEqual(new.revive_tier, result["tier"],
                         "the reported tier is not the tier the new row recorded")

    def test_condensed_follows_the_tier_and_not_a_constant(self):
        """AC 3, asserted as the mapping itself.

        `replay` is the only tier that is not a summary. Pinned against the tuple
        the chooser reads, so a future tier cannot be added without a decision
        about whether it is a compression — which is the question the UI's
        disclosure is answering.
        """
        self.assertEqual(set(self.env[SESSION].CONDENSED_TIERS),
                         {"briefing_tail", "briefing"})
        self.assertNotIn("replay", self.env[SESSION].CONDENSED_TIERS,
                         "a replayed transcript is not condensed, by definition")

    def test_the_original_is_untouched_by_the_choice(self):
        """The audit rule: the row a reader trusts a month later does not move.

        `_revive_closed()` writes nothing on the original, and the chooser must
        not add a write of its own "to record which path ran" — the trail is the
        row graph plus the audit log, and a `continuation_path` stamped on the
        original would be a false act.
        """
        self._archive(_archived_chat(6), self.session)
        self.session.invalidate_recordset()
        before = (
            self.session.state, self.session.continuation_path,
            self.session.continued_from_id.id, self.session.ws_id,
            str(self.session.write_date),
        )

        result = self.session.continue_conversation()

        self.session.invalidate_recordset()
        after = (
            self.session.state, self.session.continuation_path,
            self.session.continued_from_id.id, self.session.ws_id,
            str(self.session.write_date),
        )
        self.assertEqual(after, before,
                         "the chooser rewrote the conversation it continued")
        self.assertEqual(result["path"], "revived")


@tagged("post_install", "-at_install")
class TestChooserImpossible(_ChooserFixture):
    """Rung 3: neither applies, and saying so plainly IS the answer."""

    def test_a_forgotten_conversation_with_no_archive_cannot_be_continued(self):
        """AC 1's third path, and the one that used to be silent.

        Turnstone has forgotten it and Odoo never archived it, so there is
        genuinely nothing to rebuild it from. The revive must not run (it would
        raise — the wrong shape for "we know the answer"), no row may be created,
        and the reason has to be something a person can read and act on.
        """
        self.mock.seed_transcript(CHOOSER_GONE_WS, CHOOSER_TRANSCRIPT, state="closed")
        self.mock.expire_workstream(CHOOSER_GONE_WS, reason="OTI-5941 impossible")
        session = self._closed_session(CHOOSER_GONE_WS)
        session.sudo().write({"remote_gone": True})
        before = self._session_count()

        result = session.continue_conversation()

        self.assertEqual(result["path"], "impossible", result)
        self.assertEqual(result["session_id"], session.id,
                         "an impossible path leaves the user in the conversation "
                         "they are reading, not nowhere")
        self.assertEqual(self._session_count(), before,
                         "an impossible path created a conversation anyway")
        self.assertFalse(result["condensed"])
        self.assertTrue(result["reason"],
                        "AC 1: an honest failure the UI can show a person")
        self.assertIn("no saved transcript", result["reason"],
                      "the reason must name the thing that is missing")

    def test_a_conversation_that_never_started_is_impossible_and_says_why(self):
        """A draft has no workstream to resume and no archive to replay.

        Two different blockers (nothing remote, nothing local) happen to produce
        the same answer here. The reason still names the remote half, because
        "never started" is what the user will recognise — and the advice must be
        to send a message, not to begin a new conversation as if this one were
        lost.
        """
        session = self.make_session(name="Never started")
        before = self._session_count()

        result = session.continue_conversation()

        self.assertEqual(result["path"], "impossible", result)
        self.assertEqual(result["session_id"], session.id)
        self.assertEqual(self._session_count(), before)
        self.assertIn("never started", result["reason"])
        self.assertIn("Send a message", result["reason"],
                      "a draft is not lost — the reason must not send the user to "
                      "start a second conversation")

    def test_a_coordinator_with_an_archive_is_revived_rather_than_refused(self):
        """`unsupported_kind` is a fall-through, not a dead end.

        The console declares no `resume_ws`, so a coordinator cannot be resumed
        on its workstream (#5939). It CAN still be made again from the archive,
        and refusing would be telling the user their conversation is gone when
        Odoo has every turn of it.
        """
        self.mock.seed_transcript(
            CHOOSER_CLOSED_WS, CHOOSER_TRANSCRIPT, kind="coordinator", state="closed",
        )
        session = self.make_session(
            name="Coordinator chat", ws_id=CHOOSER_CLOSED_WS, kind="coordinator",
        )
        session.sudo().write({"state": "closed"})
        self._archive(_archived_chat(4), session)

        result = session.continue_conversation()

        self.assertEqual(result["path"], "revived", result)
        self.assertNotEqual(result["session_id"], session.id)
        new = self.env[SESSION].browse(result["session_id"])
        self.assertEqual(new.kind, "coordinator",
                         "the new conversation must be the kind the old one was")


@tagged("post_install", "-at_install")
class TestChooserDoesNotSwallowFailures(_ChooserFixture):
    """A bad minute at Turnstone must not re-seed what Turnstone still holds.

    `_try_resume()` reports only a 404 as a value, because a 404 is a statement
    about the conversation. A 401, a 500 or an unreachable server is evidence
    about the CONNECTION, and reading it as "not resumable" sends the user to the
    archive path — a NEW row for a conversation that still exists, on a
    transcript that would then diverge from the original. This class is the
    reason #5939's contract splits `resumable` from an exception, and the reason
    the chooser calls `_try_resume()` unwrapped.
    """

    def setUp(self):
        super().setUp()
        self.mock.seed_transcript(CHOOSER_CLOSED_WS, CHOOSER_TRANSCRIPT, state="closed")
        self.session = self._closed_session(CHOOSER_CLOSED_WS)
        # The archive is deliberately NOT empty: if the chooser swallowed the
        # failure, the revive WOULD succeed and make a row. An empty archive would
        # let a broken chooser pass by failing to revive for the wrong reason.
        self._archive(_archived_chat(6), self.session)

    def _assert_nothing_happened(self, before_sessions, before_ws):
        """Every side effect a fall-through would have left, asserted absent."""
        self.assertEqual(self._session_count(), before_sessions,
                         "a failed resume was answered by reviving: the "
                         "conversation Turnstone still has now has a second row")
        self.assertEqual(sorted(self._workstream_ids()), sorted(before_ws),
                         "a failed resume still created a workstream")
        self.session.invalidate_recordset()
        self.assertEqual(self.session.state, "closed",
                         "a failed resume changed the conversation's state")
        self.assertFalse(self.session.continuation_path,
                         "a failed resume stamped a path on the row")

    def test_a_server_error_raises_instead_of_reviving(self):
        """AC 4, the case the ticket names: a 500 is not "gone".

        Asserted on the raise AND on the side effects, because a raise alone
        would pass for an implementation that revived first and then raised —
        the worst of both worlds: the user gets an error and a duplicate
        conversation.
        """
        before_sessions = self._session_count()
        before_ws = self._workstream_ids()

        with patch("urllib.request.urlopen", _ServerError()):
            with self.assertRaises(TurnstoneError):
                self.session.continue_conversation()

        self._assert_nothing_happened(before_sessions, before_ws)
        self.assertFalse(self.session.remote_gone,
                         "a 500 was recorded as 'the conversation is gone'")

    def test_a_rejected_token_raises_instead_of_reviving(self):
        """A 401 is about the credential, not about the conversation.

        The same rule, and the case most likely to happen in practice: an expired
        token would otherwise quietly convert every closed conversation a user
        opened into a re-seeded duplicate, and the damage would be invisible
        until somebody noticed the history had forked.
        """
        before_sessions = self._session_count()
        before_ws = self._workstream_ids()
        self.connection.sudo().write({"api_token": "definitely-wrong"})

        with self.assertRaises(TurnstoneError):
            self.session.continue_conversation()

        self._assert_nothing_happened(before_sessions, before_ws)
        self.assertFalse(self.session.remote_gone,
                         "a rejected token was recorded as 'the conversation is "
                         "gone', which is the misreading this class exists to "
                         "prevent")

    def test_a_gone_conversation_is_the_only_failure_that_falls_through(self):
        """The other side of the same coin, asserted positively.

        `gone` is the ONE reason `_try_resume` returns rather than raises, and it
        must reach the revive. Without this case, an implementation that raised
        on everything (including a 404) would pass every case above while making
        the archive path unreachable — the feature would be dead and the tests
        green.
        """
        self.mock.expire_workstream(CHOOSER_CLOSED_WS, reason="OTI-5941 fall-through")

        result = self.session.continue_conversation()

        self.assertEqual(result["path"], "revived", result)
        self.assertTrue(self.session.remote_gone,
                        "a 404 must be recorded, so a second call does not probe "
                        "again")

    def test_a_failed_create_during_revive_raises_rather_than_claiming_impossible(self):
        """A revive that cannot start is a failure, not an `impossible`.

        `_ensure_started` refuses a create with no usable workstream id, and that
        raise is the honest answer: nothing was lost, try again. Reporting
        `impossible` instead would tell the user their conversation is
        unrecoverable because of a transient server fault — and #5943 restores
        the draft on an impossible path, so the user would read it as the end of
        their history.
        """
        self.mock.expire_workstream(CHOOSER_CLOSED_WS, reason="OTI-5941 revive create")
        before_sessions = self._session_count()

        def no_workstream(session, first_message=None):
            """A create with no usable id — the shape `_ensure_started` traps."""
            raise TurnstoneError("Turnstone did not start this session.")

        with patch.object(type(self.session), "_ensure_started", no_workstream):
            with self.assertRaises(TurnstoneError):
                self.session.continue_conversation()

        # The chooser does not catch it, so whether the new row survives is the
        # CALLER's transaction to decide — a controller's rollback removes it,
        # and this test's savepoint does not have to. What must NOT happen is a
        # tidy `impossible` returned instead of the failure, which #5943 would
        # render as "this conversation is gone for good".
        self.assertGreaterEqual(self._session_count(), before_sessions)


@tagged("post_install", "-at_install")
class TestChooserAccess(_ChooserFixture):
    """Both rungs create something, so neither may run on somebody else's row."""

    def test_another_users_conversation_cannot_be_continued(self):
        """The check happens ONCE, before either path, and it is the same rule.

        A resume forks a workstream onto the row and a revive copies the
        conversation into a row the caller would own. Either one without
        `_check_owner` is a way to read somebody else's history.
        """
        self.mock.seed_transcript(CHOOSER_CLOSED_WS, CHOOSER_TRANSCRIPT, state="closed")
        session = self._closed_session(CHOOSER_CLOSED_WS)
        self._archive(_archived_chat(4), session)
        other = new_test_user(
            self.env, login="chooser-other", name="Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        before_ws = self._workstream_ids()

        with self.assertRaises(AccessError):
            session.with_user(other).continue_conversation()

        self.assertEqual(sorted(self._workstream_ids()), sorted(before_ws),
                         "a refused continuation still reached the server")
        self.assertFalse(self.env[SESSION].sudo().search([
            ("continued_from_id", "=", session.id),
        ]), "the refusal left a revived row behind")
