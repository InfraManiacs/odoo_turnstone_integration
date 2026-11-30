"""The chat is usable on a phone (OTI-5875), and stays so.

Before this ticket the chat had no phone layout at all: the only `@media
(max-width: 760px)` rule in the stylesheet made the rail `width: 100%` and left
the conversation beside it at width 0. On a 390px screen the thread was
unreachable and nothing in the client action could reach it — a shell-level gap
`design/conversation-view-v4.md` recorded and this ticket closed.

Four of the ticket's acceptance criteria are statements about the *source*
rather than about a rendered page:

1. at 390 the list is the whole screen, a row opens the conversation, and a back
   control returns to the list;
2. the composer is thumb-reachable and safe-area aware;
3. the row sheet is a sheet on a phone, and no dialog is used;
4. both widths and both themes were verified visually (that one is the browser
   run and its screenshots, not this file).

Each is the sort of rule a later, reasonable edit breaks silently — a `d-flex`
utility added back to the pane, the pane state moved into a checkbox that the 2s
poll resets, safe-area padding dropped as "not visible on my desktop". Nothing
would fail, and the next person on a phone would find a list with no way in.
So they are asserted here, against the files this ticket owns.

Static, deliberately: a rendered check needs a browser and a database and the
Odoo runner has neither. The behaviour was verified in Chrome at 390 and 1440 in
both themes; this file is what keeps it true afterwards.

See `design/conversation-view-v4.md` for the gap this closed, and artifacts 226
and 227 v4 for the two panes it swaps between.
"""

import os
import re

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_JS = "static/src/js/turnstone_chat.js"
CHAT_SCSS = "static/src/scss/turnstone_chat.scss"

# The phone breakpoint, in the one place a test names it.
PHONE = 760


def _read(relative_path):
    """Read a file from this addon, by its path inside it (see test_session_rail_design)."""
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop `//` and `/* */` so the prose explaining a rule is not the rule."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def _strip_xml_comments(source):
    return re.sub(r"<!--.*?-->", "", source, flags=re.S)


def _phone_blocks(scss):
    """The body of every `@media (max-width: 760px)` block, concatenated.

    A phone rule is only a phone rule inside the query; the same declaration at
    the top level would apply on a 1440 monitor too, which is the regression
    this helper exists to catch.
    """
    blocks, position = [], 0
    opener = re.compile(r"@media\s*\(\s*max-width:\s*%dpx\s*\)\s*\{" % PHONE)
    while True:
        match = opener.search(scss, position)
        if not match:
            return "\n".join(blocks)
        depth, cursor = 0, match.end() - 1
        while cursor < len(scss):
            if scss[cursor] == "{":
                depth += 1
            elif scss[cursor] == "}":
                depth -= 1
                if depth == 0:
                    break
            cursor += 1
        blocks.append(scss[match.end() : cursor])
        position = cursor + 1


def _rule(source, selector):
    """One rule's body by exact selector, anchored to line start (see test_conversation_design)."""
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


def _js_body(source, signature):
    """The body of one JS function or getter, from its `{` to its matching `}`.

    `signature` is the text BEFORE the brace ("get phonePaneClass() "), not
    including it: searching for "{" from the end of a signature that already
    contains one starts the scan inside the body and returns the wrong
    function's braces entirely.
    """
    start = source.find(signature)
    assert start != -1, f"{signature} is gone"
    open_brace = source.index("{", start + len(signature))
    depth, position = 0, open_brace
    while position < len(source):
        if source[position] == "{":
            depth += 1
        elif source[position] == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace : position + 1]
        position += 1
    raise AssertionError(f"{signature} is not closed")


@tagged("post_install", "-at_install")
class TestPhoneLayout(TransactionCase):
    """The phone's two panes, asserted against the files that ship them."""

    def setUp(self):
        super().setUp()
        self.raw_scss = _read(CHAT_SCSS)
        self.scss = _strip_comments(self.raw_scss)
        # Comments stripped: the template and the stylesheet both EXPLAIN the
        # mechanisms they avoid (`:target`, a checkbox, `d-flex`), and a test
        # that reads prose as code fails on its own documentation.
        self.xml = _strip_xml_comments(_read(CHAT_XML))
        self.js = _strip_comments(_read(CHAT_JS))

    # -- criterion 1: list, conversation, back -----------------------------

    def test_the_pane_is_component_state_not_a_browser_owned_element(self):
        """The reason `state.openRuns` is state applies here twice over: the
        session is polled every ~2s and both panes re-render from the server's
        copy, so a checkbox, `:target` or `<details>` would snap the reader back
        to the list mid-read. The pane must be `useState`."""
        self.assertIn("phonePane:", self.js, "the phone pane is not component state")
        self.assertIn('phonePane: "list"', self.js, "a phone must land on the list")
        for forbidden in ("<details", "type=\"checkbox\"", ":target"):
            self.assertNotIn(forbidden, self.xml, f"the pane is browser-owned ({forbidden})")
        # Read from state in one named getter, so the class and the state cannot
        # drift apart in two places.
        self.assertIn("get phonePaneClass()", self.js)
        self.assertIn("this.phonePaneClass", self.xml)

    def test_one_pane_is_the_screen_under_the_breakpoint(self):
        """The whole fix. `.o_ts_rail` at 100% with the conversation beside it at
        width 0 is what shipped before this ticket."""
        phone = _phone_blocks(self.scss)
        self.assertRegex(
            phone,
            r"\.o_turnstone_chat\.o_ts_conv_open\s+\.o_ts_rail\s*\{[^}]*display:\s*none",
            "the rail is not hidden once a conversation is open",
        )
        self.assertRegex(
            phone,
            r"\.o_turnstone_chat\.o_ts_conv_list\s+\.o_ts_main\s*\{[^}]*display:\s*none",
            "the conversation pane is still laid out while the list is up",
        )

    def test_the_pane_classes_do_nothing_above_the_breakpoint(self):
        """At 1440 both panes are side by side and must stay that way. A
        `display: none` on `o_ts_conv_list` at the top level would blank the
        conversation on every desktop load — and every screenshot would agree
        with it, because the list is what loads first.

        Checked structurally rather than by neutralising the query: every
        mention of either class in the stylesheet must fall inside a phone
        block, so there is nowhere else for a rule about them to hide.
        """
        mentioned = self.scss.count("o_ts_conv_open") + self.scss.count("o_ts_conv_list")
        self.assertEqual(mentioned, 2, "a pane class is used more than once in the stylesheet")
        inside = sum(_phone_blocks(self.scss).count(name) for name in ("o_ts_conv_open", "o_ts_conv_list"))
        self.assertEqual(
            inside,
            mentioned,
            "a pane rule lives outside the phone query, where it would apply at 1440",
        )

    def test_the_conversation_pane_is_not_a_bootstrap_flex_utility(self):
        """`.d-flex` is `display: flex !important`, and an `!important` on the
        element out-ranks the phone block's `display: none`. With it back, the
        thread renders at width 0 beside a 100%-wide rail — the exact bug."""
        section = re.search(r"<section class=\"o_ts_main[^\"]*\"", self.xml)
        self.assertTrue(section, "the conversation pane is gone")
        self.assertNotIn(
            "d-flex",
            section.group(0),
            "a Bootstrap display utility on .o_ts_main out-ranks the phone rules",
        )
        # The stylesheet's own rule must still make it a column, since the
        # utility is no longer what does it.
        body = _rule(self.scss, ".o_ts_main")
        self.assertRegex(body, r"display:\s*flex\s*;")
        self.assertRegex(body, r"flex-direction:\s*column\s*;")

    def test_a_back_control_returns_to_the_list(self):
        """A phone that can open a conversation and not get back to the list is
        worse than the old single pane: it is a trap. The control must call the
        pane switch, and it must not be `goBack()` (the subagent stack) or
        `closeSession()` (a real server-side close)."""
        self.assertIn("o_ts_phone_back", self.xml)
        self.assertIn("this.showList()", self.xml, "the back control does not return to the list")
        body = _rule(self.scss, ".o_ts_phone_back")
        self.assertLessEqual(
            body.replace("display: none", "").count("display"),
            1,
            "the back control must be `display: none` outside the phone query",
        )
        # And it is drawn only on a phone, by the phone block.
        self.assertRegex(
            _phone_blocks(self.scss),
            r"\.o_ts_phone_back\s*\{[^}]*display:\s*inline-flex",
            "the back control is never shown on a phone",
        )

    def test_back_does_not_close_the_session(self):
        """`showList()` moves the pane and nothing else. If it ever grew a
        `closeSession()` or an `openSession()` call, "back" would end the chat
        or reload it — both read as data loss to whoever tapped it."""
        body = _js_body(self.js, "showList() ")
        self.assertIn('this.state.phonePane = "list"', body)
        for not_this in ("closeSession", "openSession", "rpc(", "forgetSession"):
            self.assertNotIn(not_this, body, f"back also {not_this}")

    def test_a_restore_nobody_asked_for_leaves_the_list_up(self):
        """A phone that opens on last week's conversation hides the list the
        person came to look at, and a fresh visit has no back button in muscle
        memory yet. An explicit request (the Sessions list, an agent form) does
        show the conversation — that is a jump, not a restore."""
        restore = _js_body(self.js, "async restoreSession() ")
        # EVERY open this path makes must say `show: false`. Half of them is the
        # interesting failure: the stored session is silent-restored correctly
        # and the FALLBACK (the newer session of the same agent) is not, so a
        # phone takes over the screen only when the stored pointer went stale.
        opens = re.findall(r"openSession\([^)]*\)", restore)
        self.assertGreaterEqual(len(opens), 2, "restoreSession stopped having two paths")
        for call in opens:
            self.assertIn("show: false", call, f"a restore would take over the phone's screen: {call}")

    def test_the_conversation_is_only_open_when_there_is_one(self):
        """The dead end this guards: `phonePane` says "conversation" but there
        is no session, so the empty pane renders — and it has no header and
        therefore no back control. `phonePaneClass` must require a session."""
        body = _js_body(self.js, "get phonePaneClass() ")
        self.assertIn("this.state.session", body, "the pane can hide the list behind nothing")
        close = _js_body(self.js, "async closeSession() ")
        self.assertIn("this.state.phonePane = \"list\"", close.replace("'", '"'))

    # -- criterion 2: a thumb-reachable, safe-area composer ---------------

    def test_the_composer_is_full_bleed_on_a_phone(self):
        """The mockup draws the composer edge to edge at 390 — a card floating
        in a gutter there is desktop chrome that got squeezed."""
        phone = _phone_blocks(self.scss)
        composer = re.search(r"\.o_ts_composer\s*\{([^}]*)\}", phone)
        self.assertTrue(composer, "the composer has no phone rule")
        self.assertRegex(composer.group(1), r"padding:\s*8px\s+0\s", "the composer keeps a side gutter")
        pill = re.search(r"\.o_ts_pill\s*\{([^}]*)\}", phone)
        self.assertTrue(pill, "the composer pill has no phone rule")
        self.assertRegex(pill.group(1), r"max-width:\s*100%")
        self.assertRegex(pill.group(1), r"border-radius:\s*0", "a full-bleed bar is not a pill")

    def test_the_composer_respects_the_safe_area(self):
        """Both composer rules — the desktop one and the phone one — must add
        `env(safe-area-inset-bottom)` to their bottom padding. Without it the
        pill sits under the home bar on exactly the phones that have one, and a
        desktop screenshot cannot see it."""
        rules = re.findall(r"\.o_ts_composer\s*\{([^}]*)\}", self.scss)
        self.assertGreaterEqual(len(rules), 2, "the phone composer rule is gone")
        for body in rules:
            self.assertIn("safe-area-inset-bottom", body)
        self.assertIn("env(safe-area-inset-bottom)", _phone_blocks(self.scss))

    def test_the_composer_stays_a_textarea(self):
        """A phone's on-screen keyboard has no Shift, so `Enter` sends and a
        multi-line thought becomes three messages. It stays a textarea, and the
        note under it says the Shift+Enter convention in words rather than
        leaving it to be discovered."""
        self.assertIn("<textarea", self.xml)
        self.assertIn("Shift+Enter for a new line", self.js)

    # -- criterion 3: sheets, never a dialog -------------------------------

    def test_the_row_sheet_stays_a_sheet_on_a_phone(self):
        """The mockup draws it as a bottom sheet at both widths, and a sheet
        keeps the row it is about on screen behind it. A dialog would not."""
        phone = _phone_blocks(self.scss)
        sheet = re.search(r"\.o_ts_sheet\s*\{([^}]*)\}", phone)
        self.assertTrue(sheet, "the sheet has no phone rule")
        self.assertRegex(sheet.group(1), r"width:\s*100%", "the sheet is not full width on a phone")
        self.assertIn("safe-area-inset-bottom", sheet.group(1))
        base = _rule(self.scss, ".o_ts_sheet")
        self.assertRegex(base, r"position:\s*fixed")
        self.assertRegex(base, r"bottom:\s*0")

    def test_no_dialog_service_is_used_anywhere_in_the_chat(self):
        """`useService("dialog")` is the one call that would put a modal over the
        whole viewport on a phone, with Bootstrap's `.modal` behind it. Both are
        absent, so a later "just confirm this in a dialog" has to delete this
        test to get in.

        `role="dialog"` on the sheet is deliberately NOT caught here: that is
        the ARIA role a bottom sheet is supposed to carry, and it comes with no
        modal machinery, no focus trap and no backdrop that eats the row the
        sheet is about. The row sheet is what the mockup draws at both widths.
        """
        for needle in ('useService("dialog")', "useService('dialog')", "@web/core/dialog"):
            self.assertNotIn(needle, self.js, f"the chat opens a dialog: {needle}")
        for needle in ("modal-dialog", "o_dialog", "class=\"modal"):
            self.assertNotIn(needle, self.xml, f"Bootstrap modal markup in the chat: {needle}")
        self.assertNotIn("useService(\"dialog\")", self.js)
        # The sheet is a sheet: it names itself by aria, not by modal machinery.
        self.assertIn('role="dialog" aria-modal="true"', self.xml)

    # -- the breakpoint is one number -------------------------------------

    def test_the_phone_breakpoint_is_one_number(self):
        """760 everywhere. Two breakpoints (one for the rail, one for the
        conversation) is how a layout ends up with a band where neither rule
        applies and both panes are half-drawn."""
        widths = set(re.findall(r"@media\s*\(\s*max-width:\s*(\d+)px", self.scss))
        self.assertIn(str(PHONE), widths)
        # `max-width: 700px` on the measure is a reading width, not a breakpoint.
        self.assertEqual(widths, {str(PHONE)}, f"more than one phone breakpoint: {sorted(widths)}")
