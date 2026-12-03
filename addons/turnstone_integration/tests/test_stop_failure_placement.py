"""The stop-failure notice does not cover the controls it asks you to use (OTI-5960).

WHY THIS FILE EXISTS

`failedStop` raises a sticky notice through Odoo's notification service, and
Odoo anchors that toast in the web client's top-right corner. So does the chat
header: `Stop`, `Retry`, `Rewind` and `Close` are `.o_ts_head_acts`, the last
flex child of `.o_ts_header`. Measured on `release/automation` at 8c8de40
(#5952), the toast sat at x 1024..1424, y 52..113 while the header Stop's
centre was (1326, 77) — inside it. `elementFromPoint` returned the toast, so a
click on the header retry the notice had just asked for never reached the
button. Below Bootstrap's `sm` breakpoint it is worse: the manager keeps
`width: auto` and covers the whole header strip.

Nothing failed. The sentence was right, the toast was styled, the button
existed. The two just occupied the same rectangle, and only a browser pointed at
the corner says so. So what is asserted here is the RULE that keeps them apart,
read off the shipped sources:

1. the notice is re-anchored away from the header and away from the composer;
2. the re-anchor is scoped to this notice, so no other notification moves;
3. the notice still says what it said and still offers the retry — `sticky`,
   `type: danger`, the sentence from `stopFailureMessage`, and the raw detail
   still going to `console.warn`;
4. only one stop-failure notice is ever on screen, which is what makes a single
   centred box sufficient at every width.

Static, deliberately, like the rest of this directory: a rendered hit-test needs
a browser and a database, and the Odoo runner has neither. The behaviour was
verified in a browser against the dev stack; #5952's browser review re-checks
it. These assertions are what keep it true afterwards — the failure mode here
is silent, which is exactly why it needs a guard.

Numbers quoted below come from the shipped Odoo 19 sources, not from memory:

* `web/static/src/webclient/navbar/navbar.variables.scss` — navbar is 46px;
* `web/static/src/core/notifications/notification.scss` — the manager is
  `position: fixed`, `inset: ($o-navbar-height * 1.15) 1rem auto 1rem`,
  `z-index: 1055`, and `width: 400px` from `sm` up;
* `web/static/lib/bootstrap/scss/_variables.scss` —
  `$enable-important-utilities: true`, which is why the toast's own
  `position-relative` utility is `!important` and the anchor has to be set on
  the manager;
* `web/static/src/core/notifications/notification.xml` — the toast element
  carries `className` from the service's options and is not
  `pointer-events: none`.
"""

import re

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from .test_stop_availability import CHAT_JS, CHAT_SCSS, _block_at, _read, _strip_comments

#: The class `failedStop` passes as `className`, and the only thing the
#: stylesheet keys the re-anchor on.
TOAST_CLASS = "o_ts_stop_failure"


@tagged("post_install", "-at_install")
class StopFailurePlacement(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.js = _read(CHAT_JS)
        cls.scss = _read(CHAT_SCSS)

    def setUp(self):
        super().setUp()
        self.css = _strip_comments(self.scss)

    def _rule(self, selector):
        """The declarations of the LAST rule whose selector is exactly `selector`.

        Exact-match on the whole selector, not a substring: a rule for
        `.o_notification_manager .o_notification` must not satisfy an assertion
        about `.o_notification_manager`, and vice versa.
        """
        pattern = re.compile(
            r"(?:^|\})([^{}]*?)\{([^{}]*\})", re.S
        )
        found = None
        for match in pattern.finditer(self.css):
            if " ".join(match.group(1).split()) == selector:
                found = match.group(2)
        self.assertIsNotNone(found, f"no rule with selector {selector!r} in {CHAT_SCSS}")
        return found

    # -- 1. the notice is re-anchored off both bands ------------------------

    def test_the_notice_is_anchored_to_the_viewport_midline(self):
        """Not "below the header" — a `top` in px is a guess at the header's height.

        The header's height is not a constant: the conversation name wraps to
        two lines below 760px, a subagent's `o_ts_back` row adds a line at any
        width, and the meta line is hidden on a phone. A `top: 96px` would clear
        the header in one of those and sit on it in another, and nothing would
        fail. The midline is halfway between two edges the notice clears however
        the header grows.
        """
        rule = self._rule(f".o_notification_manager:has(.{TOAST_CLASS})")
        declarations = self._declarations(rule)
        self.assertEqual(
            declarations.get("top"),
            "50%",
            "the notice's vertical anchor must be the midline, not a pixel height "
            "that guesses the header's",
        )
        # `inset` on Odoo's manager sets all four sides; `bottom` has to be
        # released or `top: 50%` alone leaves a box stretched from the midline
        # to the viewport's bottom — i.e. over the composer's Stop.
        self.assertEqual(
            declarations.get("bottom"),
            "auto",
            "bottom: auto is what releases the other end of Odoo's `inset`",
        )
        # And the box is centred ON the midline rather than hung beneath it.
        self.assertIn("translateY(-50%)", declarations.get("transform", ""))

    def test_the_reanchor_does_not_touch_the_horizontal_anchor(self):
        """Odoo's right alignment, its 400px width and its full width below `sm`.

        Restating a breakpoint here is how this notice stops matching Odoo's own
        corner the day Odoo moves it, and it is also how the rule ends up wrong
        at one of 390 or 1440 while looking right at the other.
        """
        rule = self._rule(f".o_notification_manager:has(.{TOAST_CLASS})")
        declarations = self._declarations(rule)
        for prop in ("left", "right", "width"):
            self.assertNotIn(
                prop,
                declarations,
                f"{prop!r} is Odoo's to set; overriding it here restates a breakpoint "
                "that can drift from the one the toast is drawn with",
            )

    # -- 2. the re-anchor is scoped to this notice -------------------------

    def test_the_reanchor_cannot_move_another_notification(self):
        """A stock Odoo notification keeps the corner Odoo gave it.

        The anchor lives on the manager because it has to (the toast's own
        `position-relative` utility is `!important`), so the `:has()` guard is
        the whole of the scoping. Without it, every toast in the product — a
        save failed elsewhere, an upload rejected — would jump to the middle of
        the screen because a chat had shown a stop failure once.
        """
        anchors = [
            match.group(1)
            for match in re.finditer(
                r"\.o_notification_manager([^{}]*?)\{[^{}]*?(?:top|bottom)\s*:",
                self.css,
            )
        ]
        self.assertTrue(
            anchors,
            "no .o_notification_manager anchor rule at all — the notice is back "
            "in the header's corner",
        )
        for suffix in anchors:
            self.assertIn(
                TOAST_CLASS,
                suffix,
                f"a .o_notification_manager{'{'}…{'}'} rule moves every notification in "
                "the product; scope it with `:has(.o_ts_stop_failure)`",
            )

    def test_only_this_notice_is_drawn_with_that_class(self):
        """`failedStop` is the class's only caller, and it asks for it by name.

        A second caller would mean a second notice re-anchored to the same
        point, which is the stacking the centred box cannot absorb.
        """
        occurrences = self.js.count(f'"{TOAST_CLASS}"') + self.js.count(f"'{TOAST_CLASS}'")
        self.assertEqual(
            occurrences,
            1,
            f"{TOAST_CLASS} is passed as `className` {occurrences} times; one notice, "
            "one anchor",
        )
        failed_stop = _block_at(self.js, "failedStop(message, detail)")
        self.assertIn(TOAST_CLASS, failed_stop)

    # -- 3. it still says what it said, and still offers the retry --------

    def test_the_notice_keeps_its_sentence_status_and_priority(self):
        """Everything except the placement is untouched.

        The placement fix is worth nothing if it costs the notice its reason for
        being sticky. The sentence and the HTTP status come from
        `stopFailureMessage` (asserted in test_stop_availability), and this
        notice must keep asking the reader to try again from a place where
        trying again works.
        """
        failed_stop = _block_at(self.js, "failedStop(message, detail)")
        # Sticky, and it is the reason the toast is still on screen at all.
        self.assertIn("sticky: true", failed_stop)
        self.assertIn("notification.add", failed_stop)
        # The danger styling, which is what makes it read as a failure.
        self.assertIn('type: "danger"', failed_stop)
        # The raw detail still goes to the console, never into the message.
        self.assertIn("console.warn", failed_stop)
        # And the message it is given is the human sentence, not the raw text.
        cancel = _block_at(self.js, "async cancelGeneration()")
        self.assertIn("this.failedStop(stopFailureMessage(", cancel)

    def test_the_message_still_offers_the_retry_it_asks_for(self):
        """The sentence is not rewritten into a report of the placement change.

        AC 2 is "still readable and still offers retry". Asserting the shipped
        wording here is deliberate: it is the copy the ticket says must stay,
        and a later edit that trims it to "Stop failed" would leave nothing on
        screen saying what to do next.
        """
        source = _block_at(self.js, "function stopFailureMessage(raw)")
        self.assertIn("It may still be working", source)
        self.assertIn("try again", source)

    def test_the_composer_stop_is_not_touched(self):
        """The second Stop is the other half of the guarantee, and it must stay.

        It was never covered — which is why this defect was Significant and not
        a Blocker — so a "fix" that deleted it, or moved it into the toast,
        would be a regression dressed as a tidy-up.
        """
        self.assertIn("o_ts_working_stop", _read("static/src/xml/turnstone_chat.xml"))
        self.assertIn(".o_ts_working_stop", self.css)
        # The header's Stop, Retry, Rewind and Close row is still what the class
        # is avoiding; if it were renamed the stylesheet's reasoning above would
        # be a lie and, more importantly, the corner could move again.
        self.assertIn("o_ts_head_acts", _read("static/src/xml/turnstone_chat.xml"))

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _declarations(body):
        """`{"prop": "value"}` from a rule body, last declaration winning."""
        declarations = {}
        for chunk in body.split(";"):
            if ":" not in chunk:
                continue
            prop, _, value = chunk.partition(":")
            declarations[prop.strip()] = " ".join(value.split())
        return declarations
