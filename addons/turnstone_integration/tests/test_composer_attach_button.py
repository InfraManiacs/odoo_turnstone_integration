"""The composer's attach button is a fixed 34px control, and stays one (OTI-5927).

The reported defect, verbatim: *"the attach files text button is like wraping
past its space it needs to be a button that scales properly"*. The cause was a
class that existed in the markup and nowhere in the stylesheet:
`static/src/xml/turnstone_chat.xml` renders `<span class="o_ts_sr">Attach a
file</span>`, and the only visually-hidden rule the SCSS had was
`.o_ts_visually_hidden`. With no rule of its own the span laid out as ordinary
text, wrapped to two lines inside a 34x34 circle and spilled out of the pill —
at every width, in both themes.

Three things are asserted here, and each is one a later reasonable edit undoes:

1. every class the templates use to hide text has a rule that hides it, and
   `o_ts_sr` is one of them — the actual root cause, stated as a rule rather
   than as "line 617 happens to exist";
2. the rule hides visually WITHOUT removing the text from the accessibility
   tree: no `display: none`, no `visibility: hidden`, no `aria-hidden`;
3. the control's own box is stated rather than inferred, so no child — text,
   svg or file input — can size it.

Static, deliberately: a rendered check needs a browser and a database, which
the Odoo runner has neither of, and all three statements are true or false of
the source itself. The rendered behaviour was measured in Chromium
(`getBoundingClientRect()` on the control at 390 and 1440 in both themes, and
the absent layout box of the label); this file is what keeps it true afterwards.
"""

import os
import re

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_SCSS = "static/src/scss/turnstone_chat.scss"

# The control the owner reported, and the utility that was missing a rule.
ATTACH_CONTROL = "o_ts_pill_plus"
ATTACH_LABEL_UTILITY = "o_ts_sr"
# The utility that already existed, and that `o_ts_sr` must not diverge from.
EXISTING_UTILITY = "o_ts_visually_hidden"

# How a rule may hide text without taking it out of the accessibility tree.
# Each is a declaration, not a value: the technique is what is pinned.
VISUALLY_HIDDEN = (
    ("position", "absolute"),
    ("width", "1px"),
    ("height", "1px"),
    ("overflow", "hidden"),
    ("clip", "rect(0 0 0 0)"),
    ("white-space", "nowrap"),
)

# The opposite: they hide the text from assistive technology too, which would
# leave the attach control with no accessible name at all.
FORBIDDEN_IN_UTILITY = (
    ("display", "none"),
    ("visibility", "hidden"),
    ("font-size", "0"),
)


def _read(relative_path):
    """Read a file from this addon by its path inside it (see test_phone_layout)."""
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


def _declarations(body):
    """The declarations of one rule body as `(property, value)` pairs.

    The OUTER braces are removed first and only then are nested blocks cut:
    `re.sub(r"\\{[^{}]*\\}", "", body)` on the body as it arrives matches the
    rule's own braces and deletes everything, which reads as "this rule
    declares nothing" — a test that passes by measuring an empty dict is worse
    than no test. Nested blocks (a `&:hover`, a child selector) are dropped
    deliberately: they are rules inside a rule, and a colour on hover says
    nothing about how the box is sized.
    """
    inner = body.strip()
    if inner.startswith("{"):
        inner = inner[1:]
    if inner.endswith("}"):
        inner = inner[:-1]
    flat = re.sub(r"\{[^{}]*\}", "", inner)
    pairs = []
    for declaration in flat.split(";"):
        if ":" in declaration:
            prop, _, value = declaration.partition(":")
            pairs.append((prop.strip(), " ".join(value.split())))
    return pairs


def _rule_body_for_class(source, css_class):
    """The body of the rule whose SELECTOR LIST contains `css_class` exactly.

    Matched on a selector, never on a substring: `o_ts_sr` must not be found
    inside `o_ts_sr_something`, and a class NAMED in a comment is not a rule.
    `css_class` may share its rule with others (`.o_ts_visually_hidden,
    .o_ts_sr {` is the shape this ticket shipped) — the body is the same
    either way, which is the point of grouping them.
    """
    pattern = re.compile(r"^[ \t]*([^{}@;]*?)\{", re.MULTILINE)
    for match in pattern.finditer(source):
        selector = match.group(1).strip()
        if css_class in re.findall(r"\.([A-Za-z0-9_-]+)", selector):
            open_brace = source.index("{", match.start())
            depth, position = 0, open_brace
            while position < len(source):
                if source[position] == "{":
                    depth += 1
                elif source[position] == "}":
                    depth -= 1
                    if depth == 0:
                        return selector, source[open_brace : position + 1]
                position += 1
            raise AssertionError(f"the rule for .{css_class} is not closed")
    raise AssertionError(f".{css_class} has no rule of its own")


def _attach_markup(xml):
    """The `<label class="o_ts_pill_plus">…</label>` block, verbatim.

    Counted from the opening tag to its matching `</label>`, so an assertion
    about "the control" is about that element and not about whatever the next
    thousand lines happen to contain.
    """
    start = xml.index(f'class="{ATTACH_CONTROL}"')
    open_tag = xml.rindex("<label", 0, start)
    depth, position = 0, open_tag
    while position < len(xml):
        if xml.startswith("<label", position):
            depth += 1
            position += len("<label")
            continue
        if xml.startswith("</label>", position):
            depth -= 1
            if depth == 0:
                return xml[open_tag : position + len("</label>")]
            position += len("</label>")
            continue
        position += 1
    raise AssertionError("the attach control's <label> is not closed")


@tagged("post_install", "-at_install")
class TestComposerAttachButton(TransactionCase):
    """The attach control's box, and the label hidden inside it (OTI-5927)."""

    def setUp(self):
        super().setUp()
        self.scss = _strip_comments(_read(CHAT_SCSS))
        self.xml = _strip_xml_comments(_read(CHAT_XML))

    # -- criterion 2: the accessible name is still there -------------------

    def test_the_label_is_hidden_visually_not_deleted(self):
        """The text IS the control's accessible name.

        It is a `<label>` wrapping the file input, so the label's text is how a
        screen reader announces the picker. Deleting the span is the tempting
        "fix" for a label that overflows, and it leaves an unlabelled file
        input — which is why this is asserted rather than assumed.
        """
        control = _attach_markup(self.xml)
        self.assertIn(
            f'class="{ATTACH_LABEL_UTILITY}">Attach a file</span>',
            control,
            "the attach control has lost its screen-reader label",
        )
        # And nothing hides it from assistive technology instead. Matched on the
        # LABEL SPAN, not on the whole control: the `<svg>` beside it carries
        # `aria-hidden="true"` on purpose, because the icon is decorative and the
        # text is the name. A control-wide search would fail on that correct
        # attribute, or — worse — be "fixed" by removing it and making a
        # screen reader announce the icon and the text twice.
        label_span = f'<span class="{ATTACH_LABEL_UTILITY}"'
        start = control.index(label_span)
        span = control[start : control.index("</span>", start)]
        self.assertNotIn("aria-hidden", span, "the label text is hidden from screen readers")
        # The control itself must not be hidden either.
        opening_tag = control[: control.index(">") + 1]
        self.assertNotIn("aria-hidden", opening_tag, "the attach control is hidden from screen readers")
        self.assertIn("<input type=\"file\"", control, "the file input is gone")

    def test_the_missing_utility_is_a_utility_the_stylesheet_actually_defines(self):
        """The root cause, stated as a rule.

        `o_ts_sr` was in the markup and in no rule at all, so the browser laid
        the text out as ordinary inline content inside a 34px circle. Anything a
        template hides with a class has to be a class the stylesheet defines —
        including this one, and including the rail's, which already was.
        """
        _, body = _rule_body_for_class(self.scss, ATTACH_LABEL_UTILITY)
        declarations = dict(_declarations(body))
        for prop, value in VISUALLY_HIDDEN:
            self.assertEqual(
                declarations.get(prop),
                value,
                f".{ATTACH_LABEL_UTILITY} does not hide its text ({prop}: {value} is missing)",
            )

    def test_the_utility_cannot_diverge_from_the_one_that_already_worked(self):
        """Two names for one technique, or the same declarations twice.

        A second, slightly different copy of a visually-hidden rule is how the
        next label ends up half-hidden again. Either shape passes; a body that
        has drifted from `.o_ts_visually_hidden`'s does not.
        """
        selector, body = _rule_body_for_class(self.scss, ATTACH_LABEL_UTILITY)
        other_selector, other_body = _rule_body_for_class(self.scss, EXISTING_UTILITY)
        if EXISTING_UTILITY in re.findall(r"\.([A-Za-z0-9_-]+)", selector):
            self.assertIn(ATTACH_LABEL_UTILITY, other_selector)
            return
        self.assertEqual(
            dict(_declarations(body)),
            dict(_declarations(other_body)),
            f".{ATTACH_LABEL_UTILITY} has drifted from .{EXISTING_UTILITY}",
        )

    def test_the_utility_does_not_use_a_technique_that_hides_it_from_screen_readers(self):
        """`display: none` and `visibility: hidden` remove the text from the
        accessibility tree as well as the screen — the label would be gone and
        the defect would look fixed in every screenshot."""
        _, body = _rule_body_for_class(self.scss, ATTACH_LABEL_UTILITY)
        declarations = dict(_declarations(body))
        for prop, value in FORBIDDEN_IN_UTILITY:
            self.assertNotEqual(
                declarations.get(prop),
                value,
                f".{ATTACH_LABEL_UTILITY} hides its text from screen readers ({prop}: {value})",
            )

    # -- criterion 1: the control's own box is stated, not inferred --------

    def test_the_control_is_a_fixed_size_box(self):
        """The reported symptom — text wrapping past the pill — is only
        possible while the box is sized BY its content. So the size is stated:
        an explicit width and height, `box-sizing: border-box` so a future
        padding cannot add to them, `flex: none` so the pill's flex row cannot
        stretch the control, and `overflow: hidden` so anything still mis-styled
        is clipped inside the circle rather than spilling out of it.
        """
        _, body = _rule_body_for_class(self.scss, ATTACH_CONTROL)
        declarations = dict(_declarations(body))
        self.assertEqual(declarations.get("width"), "34px", "the control's width is not fixed")
        self.assertEqual(declarations.get("height"), "34px", "the control's height is not fixed")
        self.assertEqual(
            declarations.get("box-sizing"), "border-box", "a future padding would grow the control"
        )
        self.assertEqual(declarations.get("flex"), "none", "the pill's flex row can resize the control")
        self.assertEqual(declarations.get("overflow"), "hidden", "the control's content can spill out")
        self.assertEqual(declarations.get("padding"), "0", "padding is one more way to overflow the box")
        self.assertEqual(
            declarations.get("line-height"), "1", "the line box can raise the control's height"
        )

    def test_the_hidden_label_is_contained_by_the_control(self):
        """The `1px` span is absolutely positioned, so it is placed against its
        nearest positioned ancestor. Without `position: relative` here, that
        ancestor is somewhere up the tree and the span is clipped by — or
        scrolls — the wrong box."""
        _, body = _rule_body_for_class(self.scss, ATTACH_CONTROL)
        declarations = dict(_declarations(body))
        self.assertEqual(
            declarations.get("position"),
            "relative",
            "the hidden label is positioned against an ancestor other than the control",
        )