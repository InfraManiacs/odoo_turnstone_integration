"""The archived transcript's chrome: a quiet marker, in the shipped source.

`tests/test_archive_read_path.py` proves the *server* marks the archive. This
file proves the client draws that mark, because the mark is what makes the
fallback safe at all — a transcript read from `turnstone.turn` rendered exactly
like a live thread would be the one outcome worse than showing nothing.

Static, for the same reason `tests/test_conversation_design.py` is static: the
rule ("an archived transcript is never presented as live") is true or false of
the template and the component, a rendered check needs a browser the Odoo
runner does not have, and nothing about the rule needs a database. The behaviour
was verified against the mock in a browser; these assertions keep it true
afterwards.

The three things asserted, each of which has a way of silently regressing:

1. `syncNotice` no longer claims "there is no transcript to show" while an
   archived transcript is on screen under it;
2. the thread renders from one accessor (`threadMessages`), so the two readers
   that must agree about what is on screen cannot drift;
3. the composer INVITES CONTINUATION on an archived session rather than
   refusing it (OTI-5942) — the old lock said "it cannot take a new message",
   and the whole point of an archive is that it can be continued.
"""

import os
import re

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

CHAT_JS = "static/src/js/turnstone_chat.js"
CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_SCSS = "static/src/scss/turnstone_chat.scss"
CONTROLLERS = "controllers/main.py"


def _read(relative_path):
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop `//` and `/* */` comments so prose about a thing is not the thing."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def _getter(source, name):
    """The body of one `get name() {...}` on the component.

    Brace-counted rather than one-greedy-regex, because a getter that returns an
    object literal contains braces and a naive match stops at the first one.
    """
    marker = "get %s()" % name
    return _block_body(source, marker)


def _block_body(source, marker):
    """The `{...}` body of the member whose declaration starts at `marker`.

    Same brace count as `_getter`, but for a method: `async send()` is not a
    getter and reading it with `get` would find nothing.
    """
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace + 1:index]
    raise AssertionError("unterminated member %s" % marker)


@tagged("post_install", "-at_install")
class TestArchiveReadDesign(TransactionCase):
    """The archive's marker, asserted against the shipped client source."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.raw_js = _read(CHAT_JS)
        cls.js = _strip_comments(cls.raw_js)
        cls.xml = _read(CHAT_XML)
        cls.scss = _read(CHAT_SCSS)

    # -- the one accessor the thread and the scroll effect share -----------

    def test_the_thread_renders_through_one_accessor(self):
        """`conversation` and the scroll effect must agree about what is drawn.

        Two readers deciding independently is how a thread renders archived turns
        while the scroll effect's change signature still counts the live ones —
        the transcript then stops auto-scrolling with no visible bug to chase.
        """
        self.assertIn("get threadMessages()", self.js)
        body = _getter(self.js, "conversation")
        self.assertIn(
            "this.threadMessages",
            body,
            "the conversation no longer reads the shared accessor, so the "
            "archive and the live view can disagree about what is on screen",
        )
        self.assertIn("archivedTranscript", _getter(self.js, "threadMessages"))

    def test_the_archive_is_only_used_when_the_server_offers_it(self):
        """`available` is the server's verdict, and the client does not second-guess it.

        The server sets it only when the remote answered 404 AND the archive
        holds live turns, so a live conversation can never be rendered from the
        archive and an empty archive can never be rendered as a thread.
        """
        body = _getter(self.js, "archivedTranscript")
        self.assertIn("archive.available", body)
        self.assertIn(": null", body)

    def test_the_archive_is_never_merged_into_the_live_transcript(self):
        """A half-live, half-archive thread would be a conversation that never was.

        Asserted as an absence: `threadMessages` chooses one source, and the
        concatenation that would produce a plausible-looking hybrid must not be
        there.
        """
        body = _getter(self.js, "threadMessages")
        self.assertNotIn(
            "concat", body,
            "the archived and live transcripts are being concatenated; one of "
            "them is the truth about this session and the other is not",
        )
        self.assertNotIn("[...", body, "the archived rows are being spliced in")

    # -- the marker -------------------------------------------------------

    def test_the_archive_marker_says_history_and_not_live(self):
        """The wording is the safeguard, so it is asserted rather than reviewed.

        Three claims, all of which a reader needs: that it is archived, that it is
        history rather than a live session, and why (Turnstone no longer has the
        workstream). A marker without the second one still reads as a live chat
        with a footnote.
        """
        body = _getter(self.js, "archiveNotice")
        self.assertIn("Archived copy", body)
        self.assertIn("history", body)
        self.assertIn("not a live session", body)
        self.assertIn("no longer has this workstream", body)

    def test_the_marker_states_coverage_and_any_withheld_turns(self):
        """A partial archive is disclosed where a reader sees it, not only in the DB."""
        body = _getter(self.js, "archiveNotice")
        self.assertIn("observed_from_start", body)
        self.assertIn("observed_note", body)
        self.assertIn("hidden_older", body)

    def test_the_template_draws_the_marker_above_the_thread(self):
        """It sits with the other notice, above the scroll region — and is quiet."""
        xml = self.xml
        self.assertIn("o_ts_archive_notice", xml)
        self.assertIn("fa-history", xml, "the marker has no glyph, so it reads as prose")
        self.assertEqual(
            xml.count("o_ts_archive_notice"), 1,
            "the archive marker is drawn exactly once, above the thread — not per "
            "row; a mark repeated on every turn is decoration, not a warning",
        )
        self.assertNotIn("alert alert-", xml, "the marker must not be a Bootstrap alert")

    def test_the_marker_is_styled_quietly_and_from_tokens(self):
        """A note attached to the thread, in the palette — not an alarm.

        No colour literal in the rule: the conversation's colours come from the
        `--ts-*` tokens, and that is asserted here for this rule specifically
        because it is a new one.
        """
        start = self.scss.index(".o_ts_archive_notice")
        rule = self.scss[start:start + 900]
        self.assertRegex(
            rule,
            r"--ts-rule-dash|--ts-prose-dim",
            "the marker does not use a dim token, so it cannot read as quiet",
        )
        self.assertNotRegex(
            rule,
            r"#[0-9a-fA-F]{3,8}\b|\brgba?\(",
            "a colour literal in the archive marker: use a var(--ts-*)",
        )
        self.assertNotIn("--ts-error", rule, "an archived conversation is not an error")

    # -- syncNotice must not contradict what is on screen -----------------

    def test_the_gone_notice_counts_the_archive_as_a_transcript(self):
        """"There is no transcript to show" is false when archived rows are below it.

        This is the specific regression the fallback creates: the 404 note was
        written when an empty view really was the end of the story. Now it sits
        above a readable transcript, and a notice contradicting the page is worse
        than no notice at all.
        """
        body = _getter(self.js, "syncNotice")
        self.assertIn(
            "archivedTranscript", body,
            "syncNotice does not know about the archive, so it can claim there is "
            "nothing to show while archived turns are on screen",
        )

    # -- the composer -----------------------------------------------------

    def test_the_composer_invites_continuation_on_an_archived_session(self):
        """The refusal is gone; the composer is the way back in (OTI-5942).

        The archived lock was written when a send to a forgotten workstream was
        a dead end. The server's honest `UserError` is still there and still
        right for a caller that bypasses the continuation, but the archive is
        now exactly what makes the conversation continuable — so a composer
        that refuses, is `disabled`, or keeps the refusing sentence anywhere is
        the one thing between the user and the feature this epic exists for.

        Asserted on the source because it is a rule about what the shipped
        component does, and it has a way of creeping back: one `t-att-disabled`
        on the textarea silently turns the whole feature off again.
        """
        # The signal still knows about the archive — that is the branch that
        # routes an archived session to the continuation instead of a send.
        body = _getter(self.js, "continuesOnSend")
        self.assertIn(
            "archivedTranscript", body,
            "an archived transcript no longer routes to the continuation, so the "
            "user's message goes to a workstream Turnstone does not have",
        )
        self.assertIn("closed", body, "a closed conversation must continue too")

        # The refusal itself is gone, in every spelling it had: the getter, the
        # template's dimmed pill, the disabled textarea, the note under it.
        self.assertNotIn("composerLocked", self.js)
        self.assertNotIn("composerLocked", self.xml)
        self.assertNotIn("cannot take a new message", self.js)
        self.assertNotIn("o_ts_pill_off", self.xml)
        textarea = self.xml[self.xml.index('class="o_ts_pill_input"'):]
        textarea = textarea[:textarea.index("/>" )]
        self.assertNotIn(
            "t-att-disabled", textarea,
            "the composer's textarea is gated by a component signal again; the only "
            "thing that may disable it is the send in flight",
        )

        # And the copy in the slot a person reads before typing invites it.
        placeholder = _getter(self.js, "composerPlaceholder")
        self.assertIn("Continue this conversation", placeholder)

    # -- Send on such a conversation goes to the continuation -------------

    def test_send_continues_a_closed_or_archived_conversation(self):
        """Criterion 2: Send on such a session is the continuation, not a send.

        A send posted straight to `/turnstone/session/send` for a closed session
        is refused server-side (`action_send` raises) and for an archived one it
        is refused by Turnstone's own 404 — either way the user's message comes
        back as a toast. The dispatch is one branch on one signal, and this is
        what pins it: `continuesOnSend` true → `sendContinuing`, which calls the
        continuation route and THEN delivers to the row that route named.
        """
        send = _block_body(self.js, "async send()")
        self.assertIn(
            "this.continuesOnSend", send,
            "send() no longer asks whether the conversation has to be carried on",
        )
        self.assertIn("this.sendContinuing(", send)
        self.assertIn("this.deliver(", send)
        # ...and nothing else: a `rpc("/turnstone/session/send")` in `send()`
        # itself would bypass the continuation for one of the states.
        self.assertNotIn("/turnstone/session/send", send)

        continuing = _block_body(self.js, "async sendContinuing(")
        self.assertIn(
            "/turnstone/session/continue", continuing,
            "the continuation path does not call the continuation route",
        )
        self.assertIn(
            "continuation.session_id", continuing,
            "the send is not routed to the row the continuation named, so a revive "
            "would deliver the message to the old, forgotten session",
        )
        self.assertIn(
            "this.deliver(landedId, body)", continuing,
            "the typed message is never delivered to the session it was continued "
            "into",
        )

    def test_a_live_conversation_takes_the_unchanged_send_path(self):
        """Criterion 4: guarding on state, asserted as the absence of a change.

        The live send is `deliver()` — the one `rpc("/turnstone/session/send")`,
        the draft given back on failure, the queued record. Everything this
        ticket added lives behind `continuesOnSend`, which is false for a live
        session, so a live conversation reaches the shipped code and nothing
        else.
        """
        deliver = _block_body(self.js, "async deliver(")
        self.assertIn("/turnstone/session/send", deliver)
        self.assertNotIn("/turnstone/session/continue", deliver)
        self.assertEqual(
            self.js.count('rpc("/turnstone/session/send"'), 1,
            "the ordinary send is made from more than one place, so the "
            "continuation guard can be bypassed",
        )
        self.assertEqual(
            self.js.count('rpc("/turnstone/session/continue"'), 1,
            "the continuation is called from more than one place; #5944 owns the "
            "single, idempotent trigger",
        )

    def test_the_continuation_route_calls_the_chooser(self):
        """The client's route exists, and it only choosing (OTI-5941 does the rest).

        `continue_conversation()` shipped with no route at all, so this ticket
        had to add one. It must stay a thin caller: the decision, the two paths
        and the result shape are the chooser's, and a second implementation here
        would be a second answer to the same question.
        """
        routes = _read(CONTROLLERS)
        self.assertIn('@http.route("/turnstone/session/continue"', routes)
        block = routes[routes.index('def session_continue('):]
        block = block[: block.index("@http.route")]
        self.assertIn("continue_conversation()", block)
        self.assertIn("check_access", block)
        # Answers with the row the continuation named, not the row it started on.
        self.assertIn('continuation["session_id"]', block)
