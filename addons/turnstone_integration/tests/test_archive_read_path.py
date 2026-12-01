"""The READ path: an archived transcript is what the chat shows when the remote is gone.

`turnstone.turn` had no reader (OTI-5917 wrote it, and `tests/test_durability.py`
proved it holds the conversation after the server forgets). This suite covers the
other half of story 721: **what a person actually sees.** Three rules, and the
third is the one that is easy to get wrong in the direction nobody notices:

1. a forgotten workstream renders the archived transcript, marked as archived;
2. a live remote still renders the live view — always, even truncated, because a
   live page is evidence and an archive is a reconstruction that may begin late;
3. no archive means today's honest error, not an empty thread dressed up as a
   conversation.

WHY THE MARKER IS ASSERTED AND NOT JUST THE ROWS

Decision 001 §4 used to say the archive is *never* read by the render path, and
the reason was sound: a rewound turn reappearing in the thread is the bug
OTI-5744 fixed. This ticket narrows that rule to the one case where there is no
alternative — the workstream is gone — and the narrowing is only safe if the
reader can tell the difference. That is what the marker is for. A durability
"fix" that rendered archive rows as ordinary live turns would satisfy the first
rule above and be the worst possible outcome, so `archived` and the marker text
are asserted here rather than left to review.

WHAT THIS FILE DELIBERATELY DOES NOT ASSERT

* That `session.messages` itself contains the archive rows. The view
  (`turnstone.message`) stays cleared on a 404 — that is OTI-5744's behaviour and
  §1 keeps it. The archive arrives under its own key so the two records stay
  distinguishable on the wire.
* Anything about the browser. The marker's visible wording is checked in the
  template source by `tests/test_archive_read_design.py`, and the behaviour was
  verified against the mock in a browser; there is no browser in the Odoo runner.
"""

from odoo.tests import tagged

from .common import MockTurnstone, TurnstoneTransactionCase

WS_ID = "ws-read-path-1"

#: Even, so the transcript ends on an assistant reply: a conversation that stops
#: mid-turn would make "every turn is there" ambiguous.
TURNS = 6


def _transcript(start, count):
    return [
        {"role": "user" if n % 2 == 0 else "assistant", "content": "turn %d" % n}
        for n in range(start, start + count)
    ]


@tagged("post_install", "-at_install")
class ArchiveReadPathCase(TurnstoneTransactionCase):
    """A mirrored conversation, ready to be forgotten — or kept alive."""

    def _sync(self):
        """A conversation Odoo has fully mirrored through the real sync path."""
        self.mock.seed_transcript(WS_ID, _transcript(0, TURNS))
        session = self.make_session(name="Read path", ws_id=WS_ID)
        session.sync_from_server()
        self.assertEqual(len(session.message_ids), TURNS, "the fixture did not mirror")
        return session

    def _forget(self):
        """Turn retention on, then expire this workstream, and prove it went.

        Both steps, for the reason `tests/test_durability.py` gives: retention is
        OFF by default, so a case that skips the policy passes against a mock
        that never forgets and proves nothing.
        """
        self.mock.set_retention(max_workstreams=1)
        self.mock.expire_workstream(WS_ID, reason="OTI-5918 read path")
        self.assertIn(
            WS_ID, [row.get("ws_id") for row in self.mock.retention()["expired"]],
            "the mock has no tombstone, so it never forgot this workstream",
        )

    def _payload(self, session):
        return session._as_dict()

    @staticmethod
    def _archive(payload):
        return payload["archive"]


@tagged("post_install", "-at_install")
class TestTheArchiveIsRendered(ArchiveReadPathCase):
    """AC 1 and AC 3: a forgotten workstream renders its archived history."""

    def test_a_forgotten_workstream_offers_the_archived_transcript(self):
        """The whole conversation comes back, in order, from `turnstone.turn`.

        The view is empty — the 404 cleared it, deliberately — and the archive is
        where the conversation is. The bodies are compared to what was mirrored,
        so a reader gets the conversation a person had, not a plausible one.
        """
        session = self._sync()
        mirrored = [row["body"] for row in self._payload(session)["messages"]]

        self._forget()
        session.sync_from_server()
        payload = self._payload(session)

        self.assertEqual(payload["messages"], [], "the 404 still clears the view")
        archive = self._archive(payload)
        self.assertTrue(
            archive["available"],
            "a workstream Turnstone has forgotten and Odoo archived must offer "
            "the archive; that is the whole point of the observed history",
        )
        self.assertEqual(
            [row["body"] for row in archive["messages"]], mirrored,
            "the archived transcript is not the conversation that was mirrored",
        )
        self.assertEqual(archive["hidden_older"], 0, "nothing should be withheld here")

    def test_the_archive_is_marked_as_archived_and_never_as_live(self):
        """AC 3: the marker is the safety of the whole fallback.

        Every archived row carries `archived: True` and every row's id is
        namespaced, so a client cannot render one as a live turn even by
        accident. The session-level marker is what the template draws; this is
        what it draws it from.
        """
        session = self._sync()
        self._forget()
        session.sync_from_server()
        archive = self._archive(self._payload(session))

        self.assertTrue(all(row["archived"] for row in archive["messages"]))
        self.assertTrue(
            all(str(row["id"]).startswith("a") for row in archive["messages"]),
            "archived ids must not collide with `turnstone.message` ids; the "
            "client keys rendered blocks on them",
        )
        self.assertFalse(
            any(row["archived"] for row in self._payload(session)["messages"]),
            "a live view row must never be labelled archived",
        )

    def test_superseded_turns_are_not_rendered(self):
        """The archive holds turns the view took back; the thread must not show them.

        A rewind leaves the rewound turns in the archive marked superseded. When
        the workstream is later forgotten, rendering them would put a reply the
        agent had withdrawn back into the conversation — the exact bug OTI-5744
        fixed, reintroduced through the one door this ticket opens.
        """
        session = self._sync()
        session.action_rewind(turns=1)
        superseded = self.env["turnstone.turn"].sudo().search([
            ("session_id", "=", session.id), ("superseded_at", "!=", False),
        ])
        self.assertTrue(
            superseded,
            "the rewind left nothing superseded, so this case would prove nothing",
        )

        self._forget()
        session.sync_from_server()
        archive = self._archive(self._payload(session))
        self.assertTrue(archive["available"], "the archive must be rendered here")

        rendered = [row["body"] for row in archive["messages"]]
        self.assertTrue(rendered, "the fixture must leave live turns to render")
        for turn in superseded:
            self.assertNotIn(
                turn.body, rendered,
                "a superseded turn is rendered in the archived transcript; the "
                "thread must show the conversation as it stood, not every turn "
                "ever observed",
            )

    def test_a_truncated_archive_says_so_rather_than_looking_complete(self):
        """`observed_from_start`/`observed_note` record coverage honestly (§7).

        A 200-row tail is the most an interactive session is ever served, so an
        archive can begin late through no fault of its own. The one thing it must
        not do is present that as the whole conversation.
        """
        # Over the clamp, so the first page is provably a tail.
        self.mock.seed_transcript(WS_ID, _transcript(0, 240))
        session = self.make_session(name="Long chat", ws_id=WS_ID)
        session.sync_from_server()

        self.assertFalse(
            session.observed_from_start,
            "the first read was a full 200-row page, so its beginning cannot be "
            "claimed as the conversation's beginning",
        )
        self.assertTrue(
            (session.observed_note or "").strip(),
            "coverage that begins late must say so; a silent partial archive is "
            "worse than no archive because it invites false confidence",
        )
        self.assertIn("200", session.observed_note)

        self._forget()
        session.sync_from_server()
        archive = self._archive(self._payload(session))
        self.assertTrue(archive["available"])
        self.assertFalse(archive["observed_from_start"])
        self.assertEqual(
            archive["observed_note"], session.observed_note,
            "the note must reach the reader, not stop at the database",
        )

    def test_a_complete_archive_claims_coverage_without_a_note(self):
        """The control: a short conversation's archive DOES begin at its head.

        Without this, "always say coverage is partial" would pass the case above
        and every archive would carry a disclaimer it does not need.
        """
        session = self._sync()
        self.assertTrue(
            session.observed_from_start,
            "six turns is under the clamp, so the first read served the whole "
            "conversation and coverage begins at its first turn",
        )
        self.assertFalse(session.observed_note)

    def test_coverage_is_recorded_once_and_never_rewritten(self):
        """Coverage describes the archive's BEGINNING, so a later page cannot move it."""
        session = self._sync()
        first = (session.observed_from_start, session.observed_note)
        self.assertTrue(first[0], "the fixture's archive must begin at the head")

        # Grow the conversation through the real send path, so the second sync
        # records a genuinely longer page rather than a rewritten one.
        session.action_send("later")
        self.assertGreater(
            self.env["turnstone.turn"].sudo().search_count([
                ("session_id", "=", session.id),
            ]), TURNS,
            "the send did not grow the archive, so this case proves nothing",
        )
        self.assertEqual(
            (session.observed_from_start, session.observed_note), first,
            "a later sync rewrote the archive's coverage, which is a fact about "
            "its first page",
        )


@tagged("post_install", "-at_install")
class TestTheLiveViewWins(ArchiveReadPathCase):
    """AC 2: a working remote renders live, always — even when the view is short."""

    def test_a_live_workstream_never_offers_the_archive(self):
        """`available` is False while the remote answers, so nothing can fall back.

        This is the guard against the tempting-but-wrong shortcut of "the view is
        short, top it up from the archive". The archive may have gaps from before
        it started observing; a live page is evidence, a reconstruction is not.
        """
        session = self._sync()
        payload = self._payload(session)

        self.assertFalse(payload["remote_gone"])
        self.assertFalse(
            self._archive(payload)["available"],
            "the remote is alive, so the archive must not be offered as the "
            "transcript",
        )
        self.assertEqual(len(payload["messages"]), TURNS, "the live view is what renders")

    def test_a_truncated_live_view_is_still_preferred_to_the_archive(self):
        """The 200-row clamp does not make the archive the better answer.

        A live page over the clamp is disclosed through `sync_note` and remains
        what the chat renders. Swapping in a complete-looking archive here would
        be presenting history as live for a conversation that is still going.
        """
        self.mock.seed_transcript(WS_ID, _transcript(0, 240))
        session = self.make_session(name="Long live chat", ws_id=WS_ID)
        session.sync_from_server()

        payload = self._payload(session)
        self.assertFalse(payload["remote_gone"])
        self.assertFalse(self._archive(payload)["available"])
        self.assertTrue(
            payload["sync_note"],
            "a possibly-truncated live view must still disclose its own limit",
        )
        self.assertTrue(payload["messages"], "the live rows are what renders")

    def test_the_archive_appears_only_after_the_remote_is_gone(self):
        """The switch is the 404, and nothing else — not a short view, not a guess."""
        session = self._sync()
        self.assertFalse(self._archive(self._payload(session))["available"])

        self._forget()
        session.sync_from_server()
        self.assertTrue(self._archive(self._payload(session))["available"])

    def test_a_closed_session_keeps_rendering_its_own_transcript(self):
        """A closed session is not an empty thread, so the archive does not replace it.

        `_record_remote_gone(keep_transcript=True)` keeps the view for a session
        already closed this side, because that copy is then the only one there
        is. The archive's job is to fill an EMPTY thread; taking over a thread
        that already renders would widen this ticket from "stop showing nothing"
        to "change what a working page shows", and the second one is not needed
        to keep a conversation.
        """
        session = self._sync()
        kept = [row["body"] for row in self._payload(session)["messages"]]

        # Close it this side first, so the 404 is expected rather than news.
        session.action_close()
        self._forget()
        session.sync_from_server()
        payload = self._payload(session)

        self.assertTrue(payload["remote_gone"])
        self.assertEqual(
            [row["body"] for row in payload["messages"]], kept,
            "a closed session's kept transcript was cleared",
        )
        self.assertFalse(
            self._archive(payload)["available"],
            "the archive took over a thread that already had a transcript to "
            "render; it exists for the EMPTY thread only",
        )
        # And the archive still holds the conversation — this is about the read
        # path, not about durability.
        self.assertEqual(
            self.env["turnstone.turn"].sudo().search_count([
                ("session_id", "=", session.id),
            ]), TURNS,
            "the archive itself must be untouched",
        )


@tagged("post_install", "-at_install")
class TestNoArchiveIsAnHonestError(ArchiveReadPathCase):
    """AC 3: no archive = today's honest error, never a fake empty thread."""

    def test_a_forgotten_workstream_with_no_archive_offers_nothing(self):
        """A session Turnstone forgot and Odoo never archived keeps the error.

        Reachable in practice: a session created, its workstream reaped before any
        sync read it back. The honest answer is the note that already exists, and
        an `available: False` archive — not an empty list presented as a thread.
        """
        # The workstream exists on the server (so there is something to forget)
        # but Odoo has never synced it, so nothing was ever observed: the row a
        # session gets when a workstream is reaped between creation and its
        # first read.
        self.mock.seed_transcript(WS_ID, _transcript(0, TURNS))
        session = self.make_session(name="Never read", ws_id=WS_ID)
        self.assertEqual(
            self.env["turnstone.turn"].sudo().search_count([
                ("session_id", "=", session.id),
            ]), 0,
            "the fixture must have nothing archived",
        )

        self._forget()
        payload = session.sync_from_server()

        self.assertTrue(payload["remote_gone"])
        self.assertTrue((payload["sync_note"] or "").strip(), "the reason must survive")
        self.assertIn(WS_ID, payload["sync_note"])
        archive = self._archive(payload)
        self.assertFalse(archive["available"])
        self.assertEqual(archive["messages"], [])
        # And the state is still the error state, so nothing about the header
        # claims a live conversation either.
        self.assertEqual(payload["state"], "error")

    def test_the_archive_key_is_always_present_so_the_client_never_guesses(self):
        """`archive` is on every payload, `available: False` when unused.

        A missing key would make "no archive" and "this client is old" the same
        thing on the wire, and the client would have to invent a default. It is
        also what the client's `archivedTranscript` getter reads unguarded.
        """
        session = self.make_session(name="Draft", ws_id=WS_ID)
        payload = self._payload(session)
        self.assertIn("archive", payload)
        self.assertFalse(payload["archive"]["available"])
        for key in ("messages", "hidden_older", "observed_from_start", "observed_note"):
            self.assertIn(key, payload["archive"])
