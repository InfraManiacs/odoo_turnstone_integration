"""The writer: an accepted page reaches `turnstone.turn`, and a refused one does not.

`tests/test_turn_model.py` asserts the table (#5916). This file asserts the
**sync path** OTI-5917 wires into it, which is the half that makes
`decisions/001-durable-transcript-architecture.md` true — and, more importantly,
the half that can make it LIE.

WHAT WOULD MAKE THE ARCHIVE LIE, AND HOW EACH CASE CATCHES IT

1. **Archiving a page the guards refused.** A partial or bounded response files
   turns under positions the conversation never had, and the audit record then
   asserts a turn that was never real. This is worse than no archive, so it is
   the first thing pinned: a refused page writes *nothing* (§1).

2. **Deleting on a rewind.** The whole reason the archive exists is that the view
   shrinks and the archive must not (§4). A rewind supersedes — the row stays,
   `superseded_at`/`superseded_reason` say why — and a test that only counted
   rows could not tell a (correct) supersession from a (wrong) rewrite.

3. **Recording the view's stub instead of the turn.** The view cuts every tool
   result to 280 characters. An archive that inherits that keeps a caption, not a
   transcript, so the body is asserted against a long tool result and against a
   configured cap, with `body_bytes`/`body_truncated` saying what was lost.

4. **Trusting `_event_id` blindly.** It is undocumented, so it is a per-session
   capability flag with a one-way demotion: a page that loses it must fall back
   to fingerprints *and say so*, or the next sync quietly duplicates rows.

5. **Two writes in two savepoints.** §1 asks for the archive and the view in one
   savepoint. A test that only reads rows afterwards cannot see the difference,
   so one case makes the view write fail and asserts the archive rolled back with
   it.

THE ONE CASE NO KEY CAN DECIDE

A rewind immediately followed by a resend of *identical* content produces a page
that is byte-for-byte the pre-rewind one, so nothing in the transcript
distinguishes "the same four turns" from "the same four turns, one of which was
sent twice". §3 says this is unsolvable without a source id and that inventing a
workaround would be worse than naming it. The case is written as what it is: the
archive records one turn, and the test says so in as many words rather than
asserting a certainty the data does not carry.
"""

from unittest.mock import patch

from odoo.tests import tagged

from .common import TurnstoneTransactionCase

#: The archive, and the view it sits beside.
TURN = "turnstone.turn"
MESSAGES = "turnstone.message"


def _page(rows, event_ids=None):
    """Raw Turnstone rows, the shape `_replace_transcript` takes.

    ``rows`` are ``(role, content)`` pairs. ``event_ids`` adds an ``_event_id``
    per row, which is the only way to exercise tier 1 without a mock change: the
    mock drops the field (`normalise_message` keeps role, content, timestamp and
    tool calls) and a real server sends it, so tier 1 is driven here and tier 2
    is what the HTTP-backed cases in `test_durability` reach.
    """
    page = []
    for index, (role, content) in enumerate(rows):
        row = {"role": role, "content": content}
        if event_ids is not None:
            row["_event_id"] = event_ids[index]
        page.append(row)
    return page


def _turns(count, start=0):
    """Alternating user/assistant turns with distinct text, as the view sees them."""
    return [
        ("user" if n % 2 == 0 else "assistant", "turn %d" % n)
        for n in range(start, start + count)
    ]


class _ArchiveCase(TurnstoneTransactionCase):
    """Shared reads. No network: every case here drives the transcript directly."""

    def setUp(self):
        super().setUp()
        self.session = self.make_session(name="Archive", ws_id="ws-archive")
        self.Transcript = self.env[MESSAGES]
        self.Turn = self.env[TURN]

    def _apply(self, messages, **kwargs):
        return self.Transcript._replace_transcript(self.session, messages, **kwargs)

    def _rows(self):
        return self.Turn.sudo().search(
            [("session_id", "=", self.session.id)], order="observed_seq asc",
        )

    def _live(self):
        return self._rows().filtered(lambda row: not row.superseded_at)

    def _superseded(self):
        return self._rows().filtered(lambda row: row.superseded_at)

    def _snapshot(self):
        return [
            (row.observed_seq, row.body, row.superseded_at)
            for row in self._rows()
        ]

    def _identity(self):
        self.session.invalidate_recordset(["archive_identity"])
        return self.session.archive_identity


@tagged("post_install", "-at_install")
class TestArchiveOnAccept(_ArchiveCase):
    """What an accepted page records, and in what shape."""

    def test_a_first_accepted_page_archives_every_turn_in_order(self):
        """The six-turn page, end to end: order, ordinals, roles, bodies, links."""
        self._apply(_page(_turns(6)))

        rows = self._rows()
        self.assertEqual(len(rows), 6, "every accepted turn is one archived row")
        self.assertEqual([row.body for row in rows],
                         ["turn %d" % n for n in range(6)])
        self.assertEqual([row.role for row in rows], ["user", "assistant"] * 3)
        self.assertEqual([row.observed_seq for row in rows], [1, 2, 3, 4, 5, 6],
                         "Odoo's own ordinal is dense and starts at 1")
        self.assertEqual([row.remote_seq for row in rows], list(range(6)))
        self.assertEqual(rows[0].ws_id, "ws-archive",
                         "the workstream is copied as plain text beside the link")
        self.assertEqual(rows[0].session_name, "Archive")
        self.assertTrue(rows[0].connection_id)
        self.assertFalse(rows[0].backfilled,
                         "a live observation is not a backfilled row")
        self.assertTrue(all(len(row.fingerprint) == 40 for row in rows),
                        "every row carries the §3 content fingerprint")

    def test_the_archive_keeps_the_whole_tool_result_and_the_view_keeps_the_stub(self):
        """§2 fidelity: a 280-character stub is not a reconstruction.

        The view shortens a tool result because a tool result is enormous and the
        agent's next turn already summarises it. The archive may not, or the
        record of what happened is a caption. Both halves are asserted, because
        "the archive got the full body" is only interesting if the view really
        did shorten it.
        """
        self._apply(_page([
            ("user", "run pods_list"),
            ("assistant", "calling it"),
            ("tool", "x" * 5000),
        ]))

        view_body = self.session.message_ids[-1].body
        self.assertLess(len(view_body), 300, "the view still shows a stub")
        archived = self._rows()[-1]
        self.assertEqual(len(archived.body), 5000,
                         "the archive stores the whole turn, not the stub")
        self.assertEqual(archived.body_bytes, 5000)
        self.assertFalse(archived.body_truncated)

    def test_a_body_over_the_configured_cap_is_truncated_visibly(self):
        """The cap is a visible fact: `body_truncated` and `body_bytes` say so."""
        self.env["ir.config_parameter"].sudo().set_param(
            "turnstone.archive_body_cap", "100",
        )
        self._apply(_page([("user", "y" * 400)]))

        row = self._rows()[0]
        self.assertEqual(len(row.body), 100, "the cap is applied at the column")
        self.assertEqual(row.body_bytes, 400,
                         "body_bytes is the ORIGINAL size, not the kept size")
        self.assertTrue(row.body_truncated,
                        "a truncated body must say it was truncated")

    def test_an_unchanged_page_appends_nothing_and_supersedes_nothing(self):
        """Idempotence: a poll that sees the same transcript is a no-op.

        The archive is written on every ACCEPTED page, including the ones that
        change nothing (`incoming == stored` returns before the view write). If
        that were not idempotent the archive would gain a duplicate of the
        conversation every two seconds, which is the loudest possible way to get
        durability wrong.
        """
        self._apply(_page(_turns(4)))
        before = self._snapshot()

        for _poll in range(3):
            self._apply(_page(_turns(4)))

        self.assertEqual(self._snapshot(), before,
                         "a re-observed unchanged page records nothing new")

    def test_growth_appends_only_the_new_turns(self):
        """A prefix match is growth: append the suffix, retract nothing."""
        self._apply(_page(_turns(4)))
        self._apply(_page(_turns(6)))

        rows = self._rows()
        self.assertEqual(len(rows), 6)
        self.assertEqual([row.observed_seq for row in rows], [1, 2, 3, 4, 5, 6],
                         "appended turns continue the ordinal")
        self.assertFalse(self._superseded(), "growth supersedes nothing")

    def test_the_archive_covers_a_view_that_was_populated_before_it_existed(self):
        """A page identical to the view still archives: acceptance is the trigger.

        This is the state a deployment is in the moment this writer ships with a
        conversation already mirrored. The poll that follows accepts a page
        identical to the view and returns without writing it — and if the archive
        were only written when the view changed, that conversation would stay
        unarchived until someone spoke in it, which for a dormant session could
        be never.
        """
        # The view, exactly as a pre-#5917 sync would have left it: rows, no
        # archive. Written through the view's own two steps, not through a sync.
        page = self.Transcript._render(self.session, _page(_turns(4)))
        self.Transcript.sudo().create(self.Transcript._numbered(self.session, page))
        self.assertEqual(len(self.session.message_ids), 4)
        self.assertFalse(self._rows(), "the fixture starts with no archive")

        self._apply(_page(_turns(4)))

        self.assertEqual(len(self._rows()), 4,
                         "the identical page is what archives the existing view")


@tagged("post_install", "-at_install")
class TestRefusedPagesArchiveNothing(_ArchiveCase):
    """§1: a page the OTI-5744 guards refuse must write NOTHING to the archive.

    Each case drives a page the guard rejects for a different reason, and asserts
    the same two things: the view kept what it had, and the archive is
    byte-for-byte what it was. The archive state is compared as
    `(observed_seq, body, superseded_at)` rather than by count, so a write that
    superseded a row instead of inserting one is caught too.
    """

    def setUp(self):
        super().setUp()
        self._apply(_page(_turns(6)))
        self.assertEqual(len(self._rows()), 6)

    def test_an_empty_page_where_a_transcript_is_stored_archives_nothing(self):
        """A node that has not loaded history: no view write, no archive write."""
        before = self._snapshot()

        note = self.Transcript._replace_transcript(self.session, [])

        self.assertTrue(note, "the refusal explains itself")
        self.assertEqual(len(self.session.message_ids), 6, "the view is untouched")
        self.assertEqual(self._snapshot(), before, "the archive is untouched")

    def test_a_shorter_page_that_does_not_start_at_our_first_turn_archives_nothing(self):
        """A bounded/tail-only response drops the HEAD; it is refused, not archived."""
        before = self._snapshot()

        note = self.Transcript._replace_transcript(
            self.session, _page(_turns(4, start=2)),
        )

        self.assertIn("partial", note)
        self.assertEqual(len(self.session.message_ids), 6)
        self.assertEqual(self._snapshot(), before)

    def test_a_full_page_that_does_not_continue_the_mirror_archives_nothing(self):
        """At the fetch limit and discontinuous: the limit is the likely reason."""
        before = self._snapshot()

        note = self.Transcript._replace_transcript(
            self.session,
            _page([("user", "stranger %d" % n) for n in range(8)]),
            fetch_limit=8,
        )

        self.assertTrue(note)
        self.assertEqual(len(self.session.message_ids), 6, "the view is kept")
        self.assertEqual(self._snapshot(), before, "and so is the archive")

    def test_a_refused_page_never_touches_the_identity_flag(self):
        """The capability flag is evidence about a page we ACCEPTED (§3)."""
        self.assertEqual(self._identity(), "fingerprint")

        for page in ([], _page(_turns(4, start=2))):
            self.Transcript._replace_transcript(self.session, page)
            self.assertEqual(
                self._identity(), "fingerprint",
                "a refused page is not evidence about identity",
            )


@tagged("post_install", "-at_install")
class TestRewindSupersedesAndNeverDeletes(_ArchiveCase):
    """§3's case table, one case at a time. The archive only ever grows."""

    def test_a_rewind_we_performed_supersedes_the_dropped_tail(self):
        """`action_rewind` → `authoritative=True` → reason `rewind`, asserted."""
        self._apply(_page(_turns(6)))
        self.assertEqual(len(self._rows()), 6)

        # What `action_rewind` ends with: the server has already dropped them,
        # and the shorter page is submitted as the truth.
        self._apply(_page(_turns(4)), authoritative=True)

        self.assertEqual(len(self.session.message_ids), 4, "the view shrank")
        self.assertEqual(len(self._rows()), 6,
                         "the archive did NOT shrink: that is the whole point")
        dropped = self._superseded()
        self.assertEqual([row.body for row in dropped], ["turn 4", "turn 5"])
        self.assertEqual({row.superseded_reason for row in dropped}, {"rewind"})
        self.assertTrue(all(row.superseded_at for row in dropped))
        self.assertEqual([row.body for row in self._live()],
                         ["turn %d" % n for n in range(4)],
                         "the live set is what the view now shows")

    def test_a_rewind_someone_else_caused_is_recorded_as_inferred(self):
        """Same outcome, different word: `shorter_prefix`, because we inferred it.

        §3 is explicit about the distinction — `rewind` is a fact (we called the
        endpoint), `shorter_prefix` is an inference from a page that turned out
        to be a prefix of the archive. The audit view has to be able to tell
        those apart, or it presents a guess as evidence.
        """
        self._apply(_page(_turns(6)))
        self._apply(_page(_turns(4)))  # not authoritative: a background poll

        dropped = self._superseded()
        self.assertEqual([row.body for row in dropped], ["turn 4", "turn 5"])
        self.assertEqual(
            {row.superseded_reason for row in dropped}, {"shorter_prefix"},
            "an inferred shortening must not be recorded as an observed rewind",
        )

    def test_a_retry_supersedes_the_replaced_reply_and_leaves_the_user_turn(self):
        """Divergence after the user turn: the reply is retried, the prompt is not."""
        self._apply(_page([
            ("user", "why is pod-1 broken?"),
            ("assistant", "the first answer"),
        ]))

        self._apply(_page([
            ("user", "why is pod-1 broken?"),
            ("assistant", "the second answer"),
        ]))

        self.assertEqual(
            [row.body for row in self._rows()],
            ["why is pod-1 broken?", "the first answer", "the second answer"],
            "the archive holds both answers; only the view drops one",
        )
        replaced = self._superseded()
        self.assertEqual([row.body for row in replaced], ["the first answer"])
        self.assertEqual(replaced.superseded_reason, "retry")
        self.assertEqual([row.body for row in self._live()],
                         ["why is pod-1 broken?", "the second answer"],
                         "the user turn is untouched: its content still matches")

    def test_a_rewind_to_nothing_supersedes_the_whole_live_set(self):
        """The empty authoritative page: the view is empty, the archive is whole."""
        self._apply(_page(_turns(4)))
        self._apply(_page([]), authoritative=True)

        self.assertFalse(self.session.message_ids)
        self.assertEqual(len(self._rows()), 4, "nothing was deleted")
        self.assertFalse(self._live())
        self.assertEqual({row.superseded_reason for row in self._superseded()},
                         {"rewind"})

    def test_a_re_adopted_live_workstream_changes_nothing(self):
        """§3: incoming equals stored → no appends, no supersedes."""
        self._apply(_page(_turns(4)))
        before = self._snapshot()

        self._apply(_page(_turns(4)))

        self.assertEqual(self._snapshot(), before)

    def test_a_page_after_a_404_retracts_nothing(self):
        """§3: a vanished workstream took no turn back, so nothing is superseded.

        The view is empty (the 404 cleared it, and that is correct — §4) and the
        archive is the only copy left. When the workstream answers again with a
        prefix of the archive, those turns were never retracted by anyone; they
        were simply not served for a while. Stamping them superseded would make
        the audit record claim a retraction that never happened.
        """
        self._apply(_page(_turns(6)))
        # What the 404 path does to the view, exactly: `_record_remote_gone`
        # clears `message_ids` (with sudo, as unlink is administrator-only) and
        # leaves the archive alone.
        self.session.sudo().message_ids.unlink()
        self.env.flush_all()

        self._apply(_page(_turns(4)))

        self.assertEqual(len(self._rows()), 6, "no duplicate was appended either")
        self.assertFalse(
            self._superseded(),
            "a page that merely re-serves archived turns supersedes nothing",
        )

    def test_the_unsolvable_case_is_recorded_as_the_limit_it_is(self):
        """A rewind then an identical resend is indistinguishable here, and that is
        named rather than worked around.

        §3: the incoming page is byte-for-byte the pre-rewind page, so the LCP
        consumes it all — no append, no supersession. The user sent the second
        copy and the archive holds one. Doing something clever here (guessing a
        duplicate from timing, say) would put a turn in the audit record on
        evidence that does not exist, which is the failure mode this whole file
        is written against. If exact turn accounting across a third-party rewind
        ever matters, the answer is a source id, and 1.8.3 has none.
        """
        self._apply(_page(_turns(4)))
        # Rewind one turn and resend identical content: the PAGE does not change.
        self._apply(_page(_turns(4)))

        self.assertEqual(len(self._rows()), 4,
                         "the archive records what the transcript shows")
        self.assertFalse(self._superseded())
        self.assertEqual(len(self.session.message_ids), 4)


@tagged("post_install", "-at_install")
class TestAtFetchLimitAppendsButNeverRetracts(_ArchiveCase):
    """The rolling window: the archive grows while the view rolls (OTI-5763's payoff)."""

    def _apply_limit(self, messages, limit, **kwargs):
        return self._apply(messages, fetch_limit=limit, **kwargs)

    def test_the_window_slides_and_the_archive_keeps_the_head(self):
        """A page that may be a TAIL retracts nothing: it cannot know what it missed.

        This is the shape that made the user's first message vanish on a real
        server (OTI-5763): the page is the last N rows, the length is unchanged,
        and the missing head was never lost — it simply was not in this response.
        The archive must therefore never read "absent from the page" as
        "retracted" when the page fills the limit, or every poll of a long
        conversation would supersede the whole conversation.
        """
        limit = 6
        self._apply_limit(_page(_turns(limit)), limit)
        self.assertEqual(len(self._rows()), limit)

        # The window slides by two rows: same length, newer tail.
        self._apply_limit(_page(_turns(limit, start=2)), limit)

        rows = self._rows()
        self.assertEqual([row.body for row in rows],
                         ["turn %d" % n for n in range(limit + 2)],
                         "the rows the window slid past are still archived")
        self.assertFalse(
            self._superseded(),
            "a possibly-partial page may add turns but must never retract one",
        )
        self.assertEqual(
            [row.observed_seq for row in rows], list(range(1, limit + 3)),
            "each newly seen tail row gets the next ordinal",
        )
        # And the view holds every row too: the guard stitched them (OTI-5772).
        self.assertEqual(len(self.session.message_ids), limit + 2)


@tagged("post_install", "-at_install")
class TestIdentityTiers(_ArchiveCase):
    """§3's layered identity, including the demotion that keeps it honest."""

    def test_a_session_starts_unverified(self):
        self.assertEqual(self._identity(), "unknown")

    def test_an_increasing_event_id_promotes_the_session_to_tier_one(self):
        """`_event_id` is real and undocumented: when every row has it, use it."""
        self._apply(_page(_turns(4), event_ids=[10, 11, 12, 13]))

        self.assertEqual(self._identity(), "event_id")
        self.assertEqual(
            [row.remote_event_id for row in self._rows()],
            ["10", "11", "12", "13"],
            "the id is recorded as observed, so a re-adopt can key on the name",
        )

    def test_a_page_without_event_ids_demotes_and_says_so(self):
        """One-way demotion: a vanished field must not be silently trusted.

        If the session kept claiming tier 1 after a page lost the ids, a page
        would be re-identified by fingerprint while the flag said names were
        being used — and the next poll would append duplicates of turns the
        archive already held. So the fallback is recorded, on the session and in
        the audit log, because "why did this session stop using the event ids"
        is the question an investigator will otherwise have to guess at.
        """
        self._apply(_page(_turns(4), event_ids=[10, 11, 12, 13]))
        self.assertEqual(self._identity(), "event_id")

        # The same conversation, served by a node that sends no `_event_id`.
        self._apply(_page(_turns(5)))

        self.assertEqual(self._identity(), "fingerprint")
        logs = self.env["turnstone.audit.log"].search([
            ("session_id", "=", self.session.id),
            ("action", "=", "archive_identity"),
        ])
        self.assertEqual(len(logs), 1, "the demotion is recorded once")
        self.assertIn("_event_id", logs.detail)
        self.assertEqual(
            len(self._rows()), 5,
            "the demoted page still appends exactly one new turn, not five: the "
            "rows already archived match by fingerprint",
        )

    def test_non_increasing_event_ids_are_not_trustworthy_either(self):
        """A repeated id makes two turns one name, so it cannot be tier 1."""
        self._apply(_page(_turns(4), event_ids=[10, 11, 11, 12]))

        self.assertEqual(self._identity(), "fingerprint")

    def test_a_demoted_session_stays_demoted(self):
        """Promotion is once; demotion does not flap back on the next good page."""
        self._apply(_page(_turns(4), event_ids=[10, 11, 12, 13]))
        self._apply(_page(_turns(5)))
        self.assertEqual(self._identity(), "fingerprint")

        self._apply(_page(_turns(6), event_ids=[20, 21, 22, 23, 24, 25]))

        self.assertEqual(
            self._identity(), "fingerprint",
            "a session that lost the ids must not oscillate back on one good page",
        )

    def test_a_first_page_with_no_ids_does_not_log_a_demotion(self):
        """Every session without `_event_id` must not write an audit row per sync.

        The demotion is news only when a session HAD tier 1. Most servers in this
        deployment send no ids, and logging "fell back from unknown" for each of
        their sessions would bury the case the log exists for.
        """
        self._apply(_page(_turns(4)))

        self.assertEqual(self._identity(), "fingerprint")
        self.assertFalse(self.env["turnstone.audit.log"].search([
            ("session_id", "=", self.session.id),
            ("action", "=", "archive_identity"),
        ]))


@tagged("post_install", "-at_install")
class TestOneSavepoint(TurnstoneTransactionCase):
    """§1's atomicity: the archive cannot outlive a view write that failed."""

    def setUp(self):
        super().setUp()
        self.mock.seed_transcript(
            "ws-atomic", [{"role": "user", "content": "a question"},
                          {"role": "assistant", "content": "an answer"}],
        )
        self.session = self.make_session(name="Atomic", ws_id="ws-atomic")
        self.Transcript = self.env[MESSAGES]

    def test_a_failed_view_write_rolls_the_archive_back_with_it(self):
        """The archive and the view land together or not at all.

        Without the shared savepoint the archive would have inserted its rows
        before the failing view write, and a transaction that rolled back would
        leave an archive claiming a transcript Odoo never stored — an archive
        that is a SUPERSET of reality is exactly the dishonesty §1 rules out.

        The failure is injected into the view's own `create`, i.e. after the
        archive has already written, which is the only order that can catch this.
        """

        def exploding_create(records, vals_list):
            raise ValueError("the view write failed on purpose")

        with patch.object(type(self.Transcript), "create", exploding_create):
            with self.assertRaises(ValueError):
                self.session.sync_from_server()

        self.env.invalidate_all()
        self.assertEqual(
            self.env[TURN].sudo().search_count([
                ("session_id", "=", self.session.id),
            ]),
            0,
            "the archive insert must roll back with the view it belongs beside",
        )
        self.assertFalse(self.session.message_ids)
