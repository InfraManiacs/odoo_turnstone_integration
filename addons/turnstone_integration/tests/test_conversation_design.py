"""The conversation view (OTI-5874) is built to the approved v4 mockup, and stays so.

Four of this ticket's acceptance criteria are statements about the *source* of
the conversation rather than about a response:

1. the transcript is one bubble-free prose column with speaker labels;
2. tool activity folds into ONE collapsed element per run, showing a count;
3. nothing is faked — no duration and no reasoning prose, because neither is in
   the mirror;
4. approval is in flow, and states the 280-character truncation.

Each is the sort of rule a later, perfectly reasonable edit breaks. A bubble
added for one message "just to make the user's turn stand out" reintroduces the
thing the redesign existed to remove. A "thought for 9 seconds" line is one
`Math.round` away, and it is a lie: `turnstone.message.sequence` is explicitly
not a timestamp. A caption that drops the truncation sentence is a nicer-looking
card that hides a real limit from someone approving a destructive command.
Nothing would fail, and the next design review would find it three tickets
later. So they are asserted here, against the files this ticket owns.

This is a static check, deliberately: it reads the shipped SCSS, OWL template
and JS, not a rendered page. A rendered check needs a browser and a database,
which the Odoo runner has neither of, and the rules above are true or false of
the source itself. The behaviour they describe was verified in a browser against
the mock Turnstone server; these tests are what keep it true afterwards.

See `design/chat-inventory.md` for the backing map, and artifact 227 v4.
"""

import os
import re

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

# The files this ticket owns (plus the markdown renderer's class names, read to
# prove the prose column still uses it).
CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_JS = "static/src/js/turnstone_chat.js"
CHAT_SCSS = "static/src/scss/turnstone_chat.scss"


def _read(relative_path):
    """Read a file from this addon, by its path inside it.

    `get_module_path` rather than a path relative to the test file: the addon
    moves with `addons_path` (a worktree today, `/mnt/extra-addons` in the
    container), and a test that only works from one checkout is not a test.
    """
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop `//` and `/* */` comments so prose about a thing is not the thing.

    Without this, the doc comment that *explains* why there is no bubble would
    itself trip the search for one.
    """
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def _conversation_scss(raw_scss):
    """The conversation's own rules: between the two split markers.

    Split on the raw text, before comments are stripped — the split markers live
    in comments. Above the first is the rail and the token block (OTI-5873's,
    and the token block is the one place a colour literal is allowed). Below the
    second is `.o_turnstone_live`, a different client action (the Live Activity
    screens) that this ticket does not own and must not police.
    """
    marker = "Everything below is the conversation pane"
    assert marker in raw_scss, "the rail/conversation split marker is gone"
    end = "-- end of the conversation --"
    assert end in raw_scss, "the conversation/live split marker is gone"
    return raw_scss.split(marker)[1].split(end)[0]


# A colour, as opposed to a length or a token name. Identical to the rail's
# rule, so the two halves of the chat cannot disagree about what counts.
COLOUR_LITERAL = re.compile(
    r"#[0-9a-fA-F]{3,8}\b"          # hex
    r"|\brgba?\("                    # rgb()/rgba()
    r"|\bhsla?\("                    # hsl()/hsla()
    r"|(?<![\w-])(?:white|black|silver|gray|grey|red|green|blue|yellow|orange|purple)\b(?!-)"
)


def _rule_body(source, selector):
    """The declarations of the ONE rule whose selector is exactly `selector`.

    Exact, not "first occurrence": `.o_ts_said` also appears inside
    `.o_ts_turn_user .o_ts_said`, and returning that rule instead would make
    "the prose column's line height" an assertion about a rule that has no line
    height at all — passing or failing for the wrong reason.

    The selector is read from the start of its line to the first `{`, so
    indentation is allowed and a descendant rule cannot match.
    """
    pattern = re.compile(r"^[ \t]*" + re.escape(selector) + r"\s*\{", re.MULTILINE)
    match = pattern.search(source)
    assert match, f"{selector} has no rule of its own"
    open_brace = source.index("{", match.start())
    depth, position = 0, open_brace
    while position < len(source):
        if source[position] == "{":
            depth += 1
        elif source[position] == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace : position + 1]
        position += 1
    raise AssertionError(f"{selector}'s rule body is not closed")


def _strip_xml_comments(source):
    """Drop `<!-- -->` blocks, so a comment *about* a thing is not the thing.

    The template explains why no reasoning prose is drawn, and that sentence
    necessarily contains the word. Without this, the test that no reasoning is
    rendered would fail on its own documentation.
    """
    return re.sub(r"<!--.*?-->", "", source, flags=re.S)


@tagged("post_install", "-at_install")
class TestConversationDesign(TransactionCase):
    """The conversation's visual contract, asserted against the files it ships in."""

    def setUp(self):
        super().setUp()
        self.raw_scss = _read(CHAT_SCSS)
        self.scss = _strip_comments(_conversation_scss(self.raw_scss))
        self.xml = _read(CHAT_XML)
        self.js = _read(CHAT_JS)

    # -- criterion 1: one bubble-free prose column -------------------------

    def test_the_thread_draws_no_bubbles(self):
        """The redesign's whole point, and the reason v1 and v2 were rejected.

        A bubble per turn is what made an agent's five-paragraph answer read as
        a text message. `o_ts_bubble` must not come back — not in the template,
        not in the stylesheet, not as a "just for the user's turns" variant.
        """
        # `o_ts_apv_tool` is not a bubble: the check is on the class token, so
        # the substring is bounded on both sides.
        self.assertIsNone(
            re.search(r"\bo_ts_bubble\b", self.xml), "a chat bubble is back in the template"
        )
        self.assertIsNone(
            re.search(r"\bo_ts_bubble\b", self.scss), "a chat bubble is back in the stylesheet"
        )
        self.assertNotIn("o_ts_bubble", self.js)

    def test_a_turn_is_a_speaker_label_and_a_body(self):
        """Speaker, then words. One shape for both sides — no alternating
        alignment, no avatar per turn, no card."""
        self.assertIn("this.conversation", self.xml, "the thread does not iterate the grouped blocks")
        self.assertIn("this.speakerFor(block.message)", self.xml)
        self.assertIn("this.renderBody(block.message)", self.xml, "the body is no longer markdown-rendered")
        # The measure and the leading are the reading experience, not decoration.
        self.assertIn(".o_ts_measure", self.scss)
        self.assertIn("max-width: 700px", self.scss)
        # `.o_ts_said` first appears as a descendant selector
        # (`.o_ts_turn_user .o_ts_said`), so the rule to read is the one whose
        # selector is exactly the class.
        self.assertRegex(
            _rule_body(self.scss, ".o_ts_said"),
            r"line-height:\s*1\.7",
            "the prose column lost its generous line height",
        )

    def test_the_speaker_names_the_agent_not_the_role(self):
        """"You" for the person, the agent's own name for the agent.

        `agent_name` is in the session payload. Falling back to "Agent" names the
        row's role rather than a particular agent, which is what an assistant row
        with no configured agent actually is.
        """
        self.assertIn('_t("You")', self.js)
        self.assertIn("this.state.session?.agent_name", self.js)

    # -- criterion 2: ONE collapsed element per run, honestly summarised ---

    def test_one_fold_per_run_collapsed_by_default(self):
        """`openRuns` starts empty, and the template reads its absence as closed.

        An element that defaulted open would put the machinery back in the
        column, which is what the fold exists to prevent.
        """
        self.assertIn("openRuns: {}", self.js, "the folded runs no longer start closed")
        self.assertIn("state.openRuns[block.key]", self.xml)
        self.assertNotIn("openRuns: { ", self.js)

    def test_the_fold_is_controlled_not_a_details_element(self):
        """The transcript re-renders on a poll every few seconds.

        An uncontrolled `<details>` would be rebuilt shut under the reader's
        cursor; the open/closed state has to live in the component so a poll
        restores what the reader chose.
        """
        self.assertNotIn("<details", self.xml, "the fold is an uncontrolled <details> again")
        self.assertIn("toggleRun", self.js)
        self.assertIn("this.toggleRun(block.key)", self.xml)

    def test_the_summary_is_the_stored_call_count(self):
        """A count of stored steps and nothing else — not an estimate, not a
        duration, not a token count."""
        self.assertIn("runSummary", self.js)
        self.assertIn("this.runSummary(block)", self.xml)
        body = _rule_body(self.js, "runSummary(block)")
        self.assertIn("block.steps.filter((step) => step.name).length", body)

    def test_the_expanded_steps_are_the_stored_names_and_bodies(self):
        """Inside the fold: the `tool_names` the mirror stored, and the `tool`
        rows' bodies. A result with no name is labelled "Result" rather than
        being given one the mirror does not have."""
        self.assertIn("this.stepLabel(step)", self.xml)
        self.assertIn('t-out="step.body"', self.xml)
        self.assertIn('_t("Ran — %s", step.name)', self.js)
        self.assertIn('_t("Result")', self.js)
        # And an empty body says so rather than rendering an empty box.
        self.assertIn("No output stored for this call.", self.xml)

    def test_a_tool_result_keeps_its_columns(self):
        """Tool output is read as a table, so it must not be re-wrapped.

        The mirror stores tool results as the tool printed them — `kubectl get
        pods` separates its columns with runs of spaces. Wrapped to fit, a value
        moves under the wrong heading and the table stops meaning anything: on a
        390px phone `STATUS` wrapped onto the next line and `CrashLoopBackOff`
        was no longer in its column. The mockup scrolls the block sideways
        instead, which is what `pre` + `overflow: auto` does and `pre-wrap` does
        not.
        """
        body = _rule_body(self.scss, ".o_ts_step_body")
        self.assertRegex(body, r"white-space:\s*pre\s*;", "the tool output re-wraps")
        self.assertNotIn("pre-wrap", body)
        # The horizontal axis has to be reachable, or `pre` just clips the table.
        self.assertRegex(body, r"overflow:\s*auto")

    # -- criterion 3: nothing is faked -------------------------------------

    def test_no_duration_is_invented(self):
        """There is no per-message timestamp.

        `turnstone.message.sequence` is "position in the transcript … Not a
        timestamp" (`models/turnstone_message.py`), and Turnstone's own
        `timestamp` is discarded by `_render()`. So any "thought for N seconds",
        any elapsed time beside a turn, any clock on the fold is fabricated.
        """
        for pattern in (r"seconds", r"elapsed", r"duration", r"\btook\b", r"secs\b"):
            self.assertIsNone(
                re.search(pattern, self.xml, re.IGNORECASE),
                f"the template claims a duration ({pattern}) — there is no per-message timestamp",
            )
        for pattern in (r"sent_at", r"duration_", r"elapsed"):
            self.assertNotIn(pattern, self.js, f"the client reads {pattern}, which does not exist")

    def test_no_reasoning_prose_is_quoted(self):
        """System rows are skipped at sync (`_render()` drops every `system` row
        that is not an output-guard notice), so reasoning text is not in the
        mirror and must not be rendered as if it were.

        The *code* is what this is about, not the comments: the template's own
        explanation of why reasoning is absent necessarily names it. Comments
        are stripped first — the same rule the colour check follows.
        """
        template = _strip_xml_comments(self.xml)
        js = _strip_comments(self.js)
        for needle in ("reasoning", "thought", "chain-of-thought"):
            self.assertNotIn(needle, template.lower(), f"the template renders {needle}")
            self.assertNotIn(needle, js.lower(), f"the client renders {needle}")

    def test_an_unbacked_affordance_is_absent_rather_than_placeholder(self):
        """The cut list, from `design/chat-inventory.md`: the mic, the
        suggestion chips, the context-panel strip, a faked "Connected" state,
        and any Today/Yesterday activity panel."""
        cut_list = {
            "mic": "fa-microphone",
            "suggestion chips": "o_ts_suggest",
            "context strip": "o_ts_context_strip",
            "activity panel": "o_ts_today_panel",
        }
        found = {name: needle for name, needle in cut_list.items() if needle in self.xml}
        self.assertEqual(found, {}, f"cut-list elements drawn in the conversation: {found}")
        self.assertNotIn("Connected", self.xml, "a connectivity claim no field backs")

    def test_tool_activity_is_only_drawn_when_the_setting_allows_it(self):
        """`show_tool_calls` is a real bootstrap flag. The fold must respect it
        rather than rendering the machinery to a deployment that turned it off."""
        self.assertIn("const showTools = this.state.showTools;", self.js)
        self.assertRegex(self.js, r"if \(!showTools\) \{\s*continue;")

    # -- criterion 4: approval in flow, truncation stated ------------------

    def test_the_approval_is_inside_the_thread(self):
        """In flow: at the point in the conversation where the request came up.

        A banner pinned to the bottom of the pane drifts away from the turn it
        is about; a modal hides the conversation it interrupts.
        """
        self.assertIn("this.pendingApproval", self.xml)
        approval_at = self.xml.find('class="o_ts_apv"')
        self.assertNotEqual(approval_at, -1, "the approval surface is gone")
        thread_open = self.xml.find('class="o_ts_thread"')
        thread_close = self.xml.find('t-ref="thread"', thread_open)
        self.assertGreater(approval_at, thread_open, "the approval surface is not inside the thread")
        # ...and before the thread's own scroll container ends. The thread div is
        # the transcript's wrapper; everything in flow lives inside it, and the
        # panels below (subagents, linked records, composer) come after.
        self.assertLess(approval_at, self.xml.find('class="o_ts_children"'))
        del thread_close
        # No dialog for a decision: the rail's row sheet is a different surface
        # (organising a conversation), so only the approval block is read here.
        approval_block = self.xml[approval_at : approval_at + 3000]
        self.assertNotIn("modal", approval_block.lower())

    def test_the_approval_shows_the_tool_and_the_stored_preview(self):
        """`pending_approvals[]{tool, preview}`, both rendered verbatim."""
        self.assertIn("approval.tool", self.xml)
        self.assertIn("approval.preview", self.xml)

    def test_the_truncation_is_stated_not_hidden(self):
        """Tool bodies are cut at 280 characters when they are mirrored
        (`turnstone_message._render`), so the preview a person approves may be
        short of its end. Saying the number is the point: someone approving a
        destructive command is entitled to know what they are not being shown.
        """
        self.assertIn("280", self.xml, "the 280-character limit is no longer stated")
        self.assertIn("truncated at 280 characters", self.js)

    def test_approve_and_deny_are_both_offered(self):
        self.assertIn("this.resolveApproval(true)", self.xml)
        self.assertIn("this.resolveApproval(false)", self.xml)
        # The label is the button's own text, on its own line under the icons.
        self.assertRegex(self.xml, r"\n\s*Approve\n")
        self.assertRegex(self.xml, r"\n\s*Deny\n")

    def test_the_surface_acts_on_the_cycle_the_server_resolves(self):
        """`POST /turnstone/session/approve` resolves the FIRST pending cycle,
        and `pending_approvals` is every cycle flattened. The surface therefore
        presents one decision and counts the rest, rather than offering buttons
        that would act on a different cycle than the one they are drawn beside.
        """
        body = _rule_body(self.js, "get pendingApproval()")
        self.assertIn("[0] || null", body)
        self.assertIn("this.approvalCount > 1", self.xml)

    # -- the composer ------------------------------------------------------

    def test_the_composer_is_the_existing_textarea_in_a_pill(self):
        """Restyled, not replaced: `send()`, `onKeydown` and the draft are the
        composer that already shipped. Shift+Enter has to be able to insert a
        newline, which is why the pill holds a `<textarea>` and not an input."""
        self.assertIn('class="o_ts_pill', self.xml)
        self.assertIn("<textarea", self.xml)
        self.assertIn("t-model=\"state.draft\"", self.xml)
        self.assertIn("this.send()", self.xml)
        self.assertIn("this.onKeydown(ev)", self.xml)
        self.assertIn("this.onFilesPicked(ev)", self.xml, "the attach control is gone")

    # -- colours -----------------------------------------------------------

    def test_the_conversation_uses_the_rails_tokens(self):
        """No colour literal below the token block: the two halves of the chat
        are one palette, and a theme that forgets a token cannot silently fall
        back to a light-mode value."""
        offenders = []
        for number, line in enumerate(self.scss.split("\n"), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("--ts-"):
                continue
            match = COLOUR_LITERAL.search(stripped)
            if match:
                offenders.append(f"{number}: {stripped}")
        self.assertEqual(
            offenders,
            [],
            "colours outside the token block (use a var(--ts-*)):\n" + "\n".join(offenders),
        )

    def test_every_token_the_conversation_reads_is_declared_in_every_palette(self):
        """A `var(--ts-…)` with no declaration renders as nothing at all, and
        only in the theme that forgot it."""
        read = set(re.findall(r"var\((--ts-[a-z0-9-]+)", self.scss))
        self.assertTrue(read, "the conversation reads no tokens at all")
        rail_and_tokens = self.raw_scss.split("Everything below is the conversation pane")[0]
        declared = set(re.findall(r"^\s*(--ts-[a-z0-9-]+)\s*:", rail_and_tokens, re.MULTILINE))
        missing = read - declared
        self.assertEqual(missing, set(), f"read but never declared: {sorted(missing)}")

        # And each of the conversation's own two tokens is in all three palettes.
        for token in ("--ts-think", "--ts-green"):
            self.assertGreaterEqual(
                rail_and_tokens.count(f"{token}:"),
                3,
                f"{token} is not defined in every palette",
            )

    def test_dark_and_light_reach_the_conversation(self):
        """The palette is an explicit attribute, and NOT the OS preference.

        Odoo 19 has no user theme setting at all, so `prefers-color-scheme` was
        the chat inventing one — the operating system's, which is a fact about
        the machine, not about the person using Odoo. It is why a dark desktop
        painted a dark chat inside Odoo's light chrome (OTI-5896 §1). The two
        attribute blocks are the switch now, and the light tokens above them
        are the unconditional default.
        """
        self.assertNotIn(
            "prefers-color-scheme",
            _strip_comments(self.raw_scss),
            "the OS preference must not decide the chat's palette again",
        )
        self.assertIn('[data-bs-theme="dark"]', self.raw_scss)
        self.assertIn('[data-bs-theme="light"]', self.raw_scss)

