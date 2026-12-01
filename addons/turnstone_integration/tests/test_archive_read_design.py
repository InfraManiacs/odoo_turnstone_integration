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
3. the composer is locked with a reason for an archived session, because the
   server's honest `UserError` on send arrives *after* the mistake.
"""

import os
import re

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

CHAT_JS = "static/src/js/turnstone_chat.js"
CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_SCSS = "static/src/scss/turnstone_chat.scss"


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
    raise AssertionError("unterminated getter %s" % name)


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
        self.assertIn("this.threadMessages", _getter(self.js, "threadMessages"))

    def test_the_archive_is_only_used_when_the_server_offers_it(self):
        """`available` is the server's verdict, and the client does not second-guess it.

        The server sets it only when the remote answered 404 AND the archive
        holds live turns, so a live conversation can never be rendered from the
        archive and an empty archive can never be rendered as a thread.
        """
        body = _getter(self.js, "archivedTranscript")
        self.assertIn("archive.available", body)
        self.assertIn("return null", body)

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
            xml.count("o_ts_archive_notice"), 2,
            "the archive marker is drawn exactly once (class + kind), not per row; "
            "a mark repeated on every turn is decoration, not a warning",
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

    def test_the_composer_is_locked_with_a_reason_for_an_archived_session(self):
        """Say it before the mistake, not after it.

        The server keeps its honest `UserError` on send (that is `test_durability`'s
        case and it stays), but a live-looking composer over a record of a dead
        conversation invites the person to type into it first.
        """
        body = _getter(self.js, "composerLocked")
        self.assertIn("archivedTranscript", body)
        self.assertIn(
            "no longer has this workstream",
            body,
            "the lock must say why the conversation cannot take a message",
        )
        # The template must use it for both the pill's dimmed state and the
        # textarea's disabled attribute, or a phone/desktop fork has one of them
        # still open.
        self.assertIn("this.composerLocked", self.xml)
        self.assertGreaterEqual(
            self.xml.count("this.composerLocked"), 2,
            "the composer lock is applied in only one place; the textarea and the "
            "pill must both read it",
        )
