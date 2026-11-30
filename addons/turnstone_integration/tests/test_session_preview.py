"""The row preview line: the last thing the person said, and it survives a bad sync.

`design/chat-inventory.md` item 2, and the mockup's ``You: What should a timing
belt job run on a '86 300ZX…`` line (artifact 226 v4). Two chats of the same
configured agent are otherwise indistinguishable in the rail — same agent name,
same state, same "N messages" — so a returning user has no way to tell which one
they meant. A bounded line of the user's own words is the honest minimum that
fixes it.

WHY THE USER'S WORDS AND NOT THE AGENT'S

The rail already draws ``agent_name`` beside the preview, so a preview of the
agent's reply repeats the label next to it. What a person recognises a
conversation by is what they asked it. Every case here therefore plants a
*deliberately different* last agent turn: an implementation that took "the last
message" instead of "the last user message" fails by reading the agent's text,
not by reading nothing.

WHY THE GUARD CASES ARE THE IMPORTANT HALF

``sync_from_server`` replaces the transcript wholesale on every poll (every two
seconds, from every open tab), and the guards in
``turnstone.message._replace_transcript`` exist because a response can be a
partial view: ``messages: []`` from a node that has not loaded the history, a
bounded tail that drops the head, a 500. OTI-5744 made those shapes keep the
stored transcript. A preview written from the *response* rather than from the
mirror would undo that work one field over: the transcript would survive and the
row would still go blank, and a blank row is unrecognisable exactly when
something else has already gone wrong.

So the preview is derived from what the mirror actually accepted. These cases
pin the consequence: a refused page, a failed read and a remote 404 all leave the
stored preview exactly as it was. The only thing that may clear it is a
transcript that is genuinely empty, which is asserted too, so "never clear" is
not mistaken for the rule.

WHAT IS NOT RE-TESTED HERE

The transcript guards themselves are OTI-5744/OTI-5772's tests
(``test_session_persistence``, ``test_transcript_fetch_limit``); this file only
asserts what the *preview* does across them. The sidebar's query budget is
``test_session_organisation``'s, and the one case here re-asserts it with
previews populated, because "ride along with the row" is the whole reason the
field is stored rather than computed.
"""

import json
import urllib.error
import urllib.request
from contextlib import contextmanager
from io import BytesIO
from urllib.parse import urlsplit
from urllib.request import Request

from odoo.addons.turnstone_integration.models.turnstone_session import (
    PREVIEW_LENGTH,
)
from odoo.tests import tagged

from .common import TurnstoneTransactionCase

WS_ID = "ws-preview-1"

#: Distinct enough that a fixture which accidentally read the agent's turn, or
#: an earlier user turn, could not pass by coincidence.
FIRST_ASK = "What should a timing belt job run on an '86 300ZX in this area?"
LATER_ASK = "Does that price include the water pump and the tensioner?"
AGENT_REPLY = "Typically 900 to 1400 US dollars depending on what else is worn."


def _transcript(last_user=FIRST_ASK, last_agent=AGENT_REPLY):
    """A short conversation ending with the agent's reply to `last_user`."""
    return [
        {"role": "user", "content": "Morning — I have a 300ZX question."},
        {"role": "assistant", "content": "Go ahead."},
        {"role": "user", "content": last_user},
        {"role": "assistant", "content": last_agent},
    ]


@tagged("post_install", "-at_install")
class TestSessionPreview(TurnstoneTransactionCase):
    """OTI-5868: a bounded preview of the user's last words, written on sync."""

    def setUp(self):
        super().setUp()
        self.session = self.make_session(
            name="Timing belt quote", ws_id=WS_ID, kind="interactive",
        )

    # -- helpers ------------------------------------------------------------

    def _seed(self, messages=None):
        return self.mock.seed_transcript(WS_ID, messages or _transcript())

    def _sync(self):
        return self.session.sync_from_server()

    def _preview(self):
        """The stored column, read fresh from the database."""
        self.env.invalidate_all()
        return self.env["turnstone.session"].browse(self.session.id).preview

    @contextmanager
    def _detail_body(self, rewrite):
        """Answer every call normally, but rewrite a detail response's body.

        The same seam ``test_session_persistence`` uses, kept local rather than
        imported: the shapes under test here are two (a withdrawn transcript and
        a bounded tail), and a shared helper between two suites couples them for
        no gain. `urllib.request.urlopen` is already the mock-only opener this
        fixture installed, so anything the case does not rewrite is still pinned
        to the mock server.
        """
        honest = urllib.request.urlopen

        def opener(request, *args, **kwargs):
            target = request.full_url if isinstance(request, Request) else str(request)
            response = honest(request, *args, **kwargs)
            if not urlsplit(target).path.endswith("/detail"):
                return response
            with response:
                payload = rewrite(json.loads(response.read().decode() or "{}"))
            return BytesIO(json.dumps(payload).encode())

        with _patched(opener):
            yield

    @contextmanager
    def _detail_raises(self, error):
        """Make the detail call raise `error`; every other call is untouched."""
        honest = urllib.request.urlopen

        def opener(request, *args, **kwargs):
            target = request.full_url if isinstance(request, Request) else str(request)
            if urlsplit(target).path.endswith("/detail"):
                raise error
            return honest(request, *args, **kwargs)

        with _patched(opener):
            yield

    # -- acceptance criterion 1 and 3: the user's words, after a sync --------

    def test_the_preview_is_the_users_last_words_after_a_sync(self):
        """AC 1 and 3: populated from the transcript, and it is the USER's turn.

        The conversation's final row is the agent's reply, so "the last message"
        and "the last user message" give different answers here; only the second
        is the preview the design asks for.
        """
        self._seed()
        self.assertFalse(self._preview(), "nothing has been read yet")

        self._sync()

        preview = self._preview()
        self.assertEqual(preview, FIRST_ASK)
        self.assertNotEqual(preview, AGENT_REPLY,
                            "the agent's reply is already the label beside it")

    def test_a_later_turn_moves_the_preview_forward(self):
        """A second sync follows the conversation instead of freezing on turn 1."""
        self._seed()
        self._sync()
        self.assertEqual(self._preview(), FIRST_ASK)

        self.mock.seed(ws_id=WS_ID, append=True, kind="interactive", messages=[
            {"role": "user", "content": LATER_ASK},
            {"role": "assistant", "content": "It does not; that is extra."},
        ])
        self._sync()

        self.assertEqual(self._preview(), LATER_ASK,
                         "the newest user turn is what the row should show")

    def test_the_preview_is_one_line_whatever_the_body_looked_like(self):
        """A markdown body written over three lines becomes one line.

        Turnstone's bodies are markdown, so a stored newline would put the
        sidebar's second line outside the row. Collapsed, not truncated: the
        words are all still there.
        """
        self._seed(_transcript(last_user="First line\n\nsecond line\n  third line"))
        self._sync()

        self.assertEqual(self._preview(), "First line second line third line")

    def test_an_attachment_only_turn_previews_the_marker_the_transcript_shows(self):
        """A user turn with no words still names the conversation.

        OTI-5834 keeps a textless user turn in the mirror with a marker
        ("(1 attachment)") rather than dropping it. The preview reads the
        mirror, so it says the same thing the bubble says — which beats both a
        blank preview and an invented caption.
        """
        self._seed([
            {"role": "user", "content": [{"type": "image_url", "image_url": {}}]},
            {"role": "assistant", "content": AGENT_REPLY},
        ])
        self._sync()

        self.assertIn("attachment", self._preview())

    # -- acceptance criterion 2: bounded -----------------------------------

    def test_a_long_message_is_bounded_and_elided(self):
        """AC 2: the stored value never exceeds PREVIEW_LENGTH, and says so.

        The bound belongs to the column, not to a caller: the rail draws one
        clamped line and the field must already fit it, or a second reader gets
        a different string. The ellipsis is inside the budget, so `<=` is the
        assertion rather than `<`.
        """
        long_ask = "Please summarise the whole invoicing backlog: " + ("detail " * 60)
        self.assertTrue(len(long_ask) > PREVIEW_LENGTH * 2, "fixture must be long")

        self._seed(_transcript(last_user=long_ask.strip()))
        self._sync()

        preview = self._preview()
        self.assertLessEqual(len(preview), PREVIEW_LENGTH)
        self.assertTrue(preview.endswith("…"), "a cut line must show that it was cut")
        self.assertTrue(long_ask.strip().startswith(preview[:-1]),
                        "the preview must be the beginning of what was said, "
                        "not a fragment from the middle")

    def test_a_short_message_is_not_elided(self):
        """The control for the case above: no ellipsis is added to a fit."""
        self._seed()
        self._sync()

        self.assertFalse(self._preview().endswith("…"))
        self.assertLess(len(FIRST_ASK), PREVIEW_LENGTH)

    def test_the_bound_is_a_real_constant(self):
        """One line in a 260px rail; 140 is the design's number, not a default."""
        self.assertEqual(PREVIEW_LENGTH, 140)

    # -- the safety rule: a bad sync never blanks it -----------------------

    def test_a_withdrawn_transcript_keeps_the_stored_preview(self):
        """The OTI-5729 shape 2: `messages: []` from a node that has not loaded.

        The guard keeps the stored turns; the preview must survive with them.
        Asserting both is the point — a preview cleared here would be invisible
        in a transcript test and would blank the row on a transient answer. The
        `sync_note` assertion keeps the case honest: it proves the response was
        actually refused, so a preview that survived because the sync never ran
        cannot be mistaken for this one.
        """
        self._seed()
        self._sync()
        before_rows = self.session.message_ids.ids

        with self._detail_body(lambda payload: dict(payload, messages=[])):
            result = self._sync()

        self.assertTrue(result["sync_note"],
                        "the fixture must actually be refused, or this case "
                        "would pass against a sync that did nothing at all")
        self.assertEqual(self._preview(), FIRST_ASK,
                         "a refused page must not blank the preview")
        self.assertEqual(self.session.message_ids.ids, before_rows,
                         "and the transcript it describes is still there")

    def test_a_refused_tail_keeps_the_stored_preview(self):
        """A shorter page that is not a prefix drops the head: refused.

        The page's own last user turn is different text, so an implementation
        that read the response instead of the mirror would overwrite the preview
        with words whose transcript was thrown away.
        """
        self._seed()
        self._sync()

        with self._detail_body(lambda payload: dict(
            payload, messages=[{"role": "user", "content": "unrelated tail"}],
        )):
            result = self._sync()

        self.assertTrue(result["sync_note"], "the page must really have been refused")
        self.assertEqual(self._preview(), FIRST_ASK,
                         "the preview must describe the mirrored transcript, "
                         "not the page that was refused")

    def test_a_failed_read_keeps_the_stored_preview(self):
        """A 500 raises before anything is written, preview included.

        `TurnstoneClient` raises before the session is touched, so this is
        really an assertion that the preview write sits on the applied path
        rather than somewhere earlier in the sync.
        """
        self._seed()
        self._sync()

        error = urllib.error.HTTPError(
            "/v1/api/cluster/ws/%s/detail" % WS_ID, 500, "Internal Server Error",
            {}, BytesIO(b'{"error": "node is unavailable"}'),
        )
        with self._detail_raises(error):
            with self.assertRaises(Exception) as caught:
                self._sync()
        self.assertIn("500", str(caught.exception))

        self.assertEqual(self._preview(), FIRST_ASK)

    def test_an_error_body_at_200_keeps_the_stored_preview(self):
        """The console's `{"error": …}` with HTTP 200 is an error, not an empty chat."""
        self._seed()
        self._sync()

        with self._detail_body(lambda payload: {"error": "workstream not routable"}):
            with self.assertRaises(Exception):
                self._sync()

        self.assertEqual(self._preview(), FIRST_ASK)

    def test_a_remote_gone_session_keeps_its_preview(self):
        """A 404 clears the transcript; the label stays.

        Decided deliberately: 404 is a definitive answer, not a partial one, so
        this is the one shape where "the transcript is gone" is true — and the
        row is kept precisely so the user can still find the conversation and
        read why (OTI-5744). Its preview is the last thing that names it, and
        the mockup's archived rows keep their preview line for the same reason.
        """
        self._seed()
        self._sync()
        self.session.write({"state": "idle"})

        self.mock.reset()  # the workstream is gone from the server
        self._sync()

        self.env.invalidate_all()
        record = self.env["turnstone.session"].browse(self.session.id)
        self.assertTrue(record.remote_gone, "the fixture must have hit the 404 path")
        self.assertFalse(record.message_ids, "a 404 does clear the transcript")
        self.assertEqual(record.preview, FIRST_ASK,
                         "the label that finds the row must outlive the transcript")

    def test_a_rewind_to_nothing_clears_the_preview(self):
        """The control: a genuinely empty transcript clears it.

        Without this, "never clear" would pass every case above and the preview
        would be a fact about a conversation that no longer exists. A rewind —
        the user's own act, driven through `action_rewind`, which passes
        `authoritative=True` — can legitimately empty the transcript, and it is
        the only shape that may clear the column.
        """
        self._seed()
        self._sync()
        self.assertEqual(self._preview(), FIRST_ASK)

        # Two user turns in the fixture; asking to drop five clamps to what is
        # there, so the conversation genuinely ends up empty.
        self.session.action_rewind(turns=5)

        self.assertFalse(self.session.message_ids, "the rewind emptied the mirror")
        self.assertFalse(self._preview(),
                         "an empty transcript has nothing to preview")

    # -- the row payload, and what it costs --------------------------------

    def test_the_row_payload_carries_the_preview(self):
        """AC 2: the rail reads it from `_as_list_item()`."""
        self._seed()
        self._sync()

        row = self.session._as_list_item(4, {})
        self.assertIn("preview", row)
        self.assertEqual(row["preview"], FIRST_ASK)

    def test_a_draft_row_has_no_preview(self):
        """A row for a conversation with nothing in it says nothing.

        `None` rather than `""` so the client's `previewFor()` skips the line
        instead of drawing an empty one — the rail's rule is absent, never a
        placeholder.
        """
        draft = self.make_session(name="Draft")
        row = draft._as_list_item(0, {})
        self.assertIsNone(row["preview"])

    def test_the_sidebar_page_does_not_cost_a_query_per_row(self):
        """The preview rides along with the row instead of being looked up.

        `_list_payload()` already gathers the message counts in one `_read_group`
        (OTI-5742). A preview computed per row — "this session's latest user
        turn" — would be one query per row on a poll that runs every two
        seconds, which is the N+1 this whole method is shaped to avoid. The
        column is stored by sync, so a 16-row page must cost what a 4-row page
        costs.
        """
        small = self._sessions(4, "Small preview")
        large = self._sessions(16, "Large preview")
        # Warm both pages: the first read of a model/field set in this
        # environment pays for schema and group loads that have nothing to do
        # with row count (the reason the OTI-5872 case was red on its first run).
        self._cost(small)
        self._cost(large)

        small_cost, small_rows = self._cost(small)
        large_cost, large_rows = self._cost(large)

        self.assertEqual(small_cost, large_cost,
                         "a per-row preview lookup would show up as exactly 12")
        self.assertTrue(all(row["preview"] for row in small_rows + large_rows),
                        "the fixture must actually carry previews, or the cost "
                        "measured is the cost of nothing")

    def _sessions(self, count, prefix):
        """`count` sessions with a synced transcript, i.e. with a preview."""
        out = self.env["turnstone.session"]
        for n in range(count):
            ws_id = "ws-%s-%d" % (prefix.split()[0].lower(), n)
            self.mock.seed_transcript(ws_id, [
                {"role": "user", "content": "%s %d: what is the status?" % (prefix, n)},
                {"role": "assistant", "content": "Working on it."},
            ], kind="interactive")
            session = self.make_session(name="%s %d" % (prefix, n), ws_id=ws_id)
            session.sync_from_server()
            out |= session
        return out

    def _cost(self, sessions):
        """Queries `_list_payload()` issues for this page, and the rows it made."""
        self.env.invalidate_all()
        before = self.cr.sql_log_count
        rows = sessions._list_payload()
        return self.cr.sql_log_count - before, rows


def _patched(opener):
    """Patch the opener for the duration of a `with` block.

    A module-level import of `unittest.mock.patch` inside the helper keeps the
    two context managers above readable; `patch` is used as a context manager in
    both, so nothing leaks if an assertion inside fails.
    """
    from unittest.mock import patch

    return patch("urllib.request.urlopen", opener)
