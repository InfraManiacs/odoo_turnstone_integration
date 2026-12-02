"""A follow-up sent while the agent works is shown QUEUED — and told the truth.

The owner, verbatim: *"the agent is working i send a follow up message are we
queuing the message can we send now ect. i dont see that working in the UI UX"*.

OTI-5948 made `has_queued_message` real (the send response is the only thing
that announces a queue; a sync can only clear it, on positive evidence that no
turn is in flight — `architecture/queued-message-state.md`). This ticket draws
it. Four claims that are easy to break later, and would break silently:

1. **Queued is not delivered.** The waiting message is its OWN element, not a
   `.o_ts_turn_user` with a caption — a badge on a delivered turn is one CSS
   change away from being read as delivered, and that is the one lie with a
   cost (the person stops watching).
2. **Two promises, two sentences.** `queued` (an interjection, folded into the
   live turn) and `queued_deferred` (the deferred-send list, a full-fidelity
   send of its own) are different things. Collapsing them tells someone their
   message rides along with this turn when it will arrive afterwards on its own.
3. **The coalescing and the 2,000-character cut are disclosed BEFORE the send**
   — in the composer's own note while the session is `thinking` or
   `attention` — not with the receipt. OTI-5828 measured both: follow-ups merge
   into one row joined by "\\n\\n", and a queued message truncates at exactly
   2,000 characters, silently.
4. **It clears when the queue drains, and nothing keeps it alive.** Every
   queued surface is drawn from `has_queued_message`, which the server clears;
   the one-time "no longer waiting" note is on a timer so it cannot become the
   stuck badge this ticket exists to prevent.

Static, deliberately, for the same reason as `test_conversation_design.py`: the
Odoo runner has neither a browser nor a database of the queue's own, and these
are true or false of the source. The rendered behaviour was checked in a browser
against the mock's queue arm (`docker/mock-turnstone` README, "Queueing a send").
"""

import os
import re

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_JS = "static/src/js/turnstone_chat.js"
CHAT_SCSS = "static/src/scss/turnstone_chat.scss"


def _read(relative_path):
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop prose *about* a thing, so the explanation cannot satisfy the check."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    source = re.sub(r"<!--.*?-->", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def _block(source, marker):
    """The `{ ... }` body that starts at `marker`, brace-balanced.

    Used to read one getter or one method without reading the file. Counting
    braces is the only honest way to end it: the body contains its own braces
    and, once comments are stripped, none of them are distinguishible from the
    closing one by shape alone.
    """
    start = source.index(marker)
    opening = source.index("{", start)
    depth = 0
    for position in range(opening, len(source)):
        if source[position] == "{":
            depth += 1
        elif source[position] == "}":
            depth -= 1
            if depth == 0:
                return source[start : position + 1]
    raise AssertionError(f"{marker} is not closed")


@tagged("post_install", "-at_install")
class TestQueuedMessageSurface(TransactionCase):
    """What the shipped template, JS and SCSS say about a queued message."""

    def setUp(self):
        super().setUp()
        self.raw_js = _read(CHAT_JS)
        self.js = _strip_comments(self.raw_js)
        self.xml = _read(CHAT_XML)
        self.xml_code = _strip_comments(self.xml)
        self.scss = _strip_comments(_read(CHAT_SCSS))

    # -- criterion 1: queued, never delivered ------------------------------

    def test_the_waiting_message_is_its_own_element(self):
        """Not a delivered turn with a badge: its own row, its own class."""
        self.assertIn('class="o_ts_queued_turn"', self.xml_code)
        # The only class that draws a delivered person turn.
        self.assertNotIn("o_ts_queued_turn o_ts_turn", self.xml_code)
        self.assertIn(".o_ts_queued_turn", self.scss)

    def test_every_queued_surface_is_drawn_from_the_server_flag(self):
        """One switch, or a badge can outlive the queue the server drained.

        `queuedMessage` bails on `has_queued_message` before it reads anything
        else, and both the thread row and the composer strip are wrapped in
        `t-if="this.queuedMessage"`.
        """
        getter = _block(self.js, "get queuedMessage()")
        self.assertIn("if (!session || !session.has_queued_message)", getter)
        self.assertEqual(
            self.xml_code.count('t-if="this.queuedMessage"'), 2,
            "the thread row and the composer strip are the two surfaces, both flag-driven",
        )

    def test_a_locally_held_message_is_never_drawn_as_waiting(self):
        """The send this browser made is only drawn when the SERVER queued it.

        A refused send (`queue_full`, `attachments_busy`) raises server-side and
        returns an error, so the refreshed session says `has_queued_message:
        false` — the text goes back to the composer through `failedSend` and
        must never be recorded here as waiting.

        Read from `deliver()`, which is where the one `/turnstone/session/send`
        call and its outcome live since OTI-5942 split the dispatch (`send()`)
        from the delivery — a closed or archived conversation continues first
        and then delivers through the same method, so there is still exactly
        one place that records a queued send.
        """
        send = _block(self.js, "async deliver(")
        self.assertIn("if (res.error)", send)
        # The record is only written after the error branch returned.
        self.assertLess(
            send.index("if (res.error)"), send.index("this.state.lastSend = {")
        )
        self.assertIn("queued: !!res.session?.has_queued_message", send)

    # -- criterion 2: the two promises are told apart ----------------------

    def test_deferred_is_a_different_promise_not_a_flavour(self):
        getter = _block(self.js, "get queuedMessage()")
        self.assertIn("const deferred = !!session.queued_deferred;", getter)
        # Both facts are spelled out: a deferred send is full-fidelity and its
        # own send; an interjection is not either of those.
        self.assertIn("deferred-send list", getter)
        self.assertIn("full text", getter)
        self.assertIn("interjection queue", getter)
        # The pill names which one the user got.
        self.assertIn("QUEUED · DEFERRED", self.xml_code)

    # -- criterion 3: coalescing and the 2,000-char cut, before the send ---

    def test_coalescing_is_disclosed_before_sending(self):
        getter = _block(self.js, "get queueDisclosure()")
        self.assertIn("merged", getter)
        self.assertIn("2,000 characters", getter)
        # It only claims the next send queues while a turn can queue it, which
        # is the same pair the server uses to keep the flag.
        self.assertIn('state !== "thinking" && state !== "attention"', getter)
        # And it is the composer's own note, i.e. on screen before Send.
        note = _block(self.js, "get composerNote()")
        self.assertIn("const queued = this.queueDisclosure;", note)

    def test_a_queued_message_shows_where_it_is_cut(self):
        """A draft over the limit says so, with its own count."""
        getter = _block(self.js, "get queuedMessage()")
        self.assertIn("const limit = 2000;", getter)
        self.assertIn("queued.cut", self.xml_code)
        # The count in the warning is the real one, not a general disclaimer.
        self.assertIn("Array.from(this.state.draft || \"\").length", _block(
            self.js, "get queueDisclosure()"))

    def test_the_deferred_promise_does_not_claim_a_merge(self):
        """Deferred sends dispatch one by one; only interjections merge."""
        getter = _block(self.js, "get queuedMessage()")
        self.assertIn("merge: deferred\n                ? null", getter)

    def test_the_pre_send_note_does_not_promise_which_one_you_get(self):
        """Which promise a send gets is the SERVER's decision, not the browser's.

        A deferred send keeps its full text, so a composer note that says the
        message WILL be cut at 2,000 characters is wrong for one of the two
        outcomes — and a warning that is sometimes wrong is a warning people
        learn to ignore.
        """
        getter = _block(self.js, "get queueDisclosure()")
        self.assertIn("if it is folded", getter)
        self.assertNotIn("queues it: %(count)s characters, cut to 2,000 —", getter)

    # -- criterion 4: it clears, and nothing keeps it alive ----------------

    def test_the_drain_note_is_on_a_timer(self):
        """A confirmation that never expires is the stuck badge, one slot over."""
        observe = _block(self.js, "observeQueue(before, after)")
        self.assertIn("this.state.lastQueueDrain = {", observe)
        self.assertIn("setTimeout", observe)
        self.assertIn("this.state.lastQueueDrain = null;", observe)

    def test_the_drain_is_only_observed_from_the_server(self):
        """The flag going true -> false is the drain; nothing else lowers it."""
        observe = _block(self.js, "observeQueue(before, after)")
        self.assertIn("if (!before.has_queued_message || after.has_queued_message)", observe)
        # Nothing in the client writes `has_queued_message` itself.
        self.assertIsNone(
            re.search(r"has_queued_message\s*=[^=]", self.js),
            "the browser must not lower the server's flag",
        )

    def test_the_composer_strip_exists_and_names_the_place(self):
        """Near the composer, not only in the header."""
        self.assertIn('class="o_ts_queued_strip"', self.xml_code)
        strip = self.xml_code[
            self.xml_code.index('class="o_ts_queued_strip"') :
        ]
        self.assertLess(strip.index("o_ts_queued_strip"), strip.index("o_ts_composer"))

    def test_the_remove_control_belongs_to_the_row_not_the_header(self):
        """It shipped in OTI-5951, on the row — and this is what must not move.

        Retracting a queued message needs `queued_msg_id`, which the payload has
        carried since OTI-5948, so the check that used to assert its ABSENCE now
        asserts where it went: the waiting row itself (see
        `test_queued_remove.py` for the behaviour, the route and the wording).
        """
        self.assertIn("/turnstone/session/cancel_queued", self.js)
        self.assertIn("o_ts_queued_remove", self.xml_code)
        # Never in the header, where Stop is: same-looking controls that do
        # opposite things is how a turn gets killed by accident.
        self.assertNotIn("o_ts_queued_remove",
                         self.xml_code[: self.xml_code.index('class="o_ts_queued_turn"')])
        # The strip above the composer is a status line, not an action bar; the
        # one Remove is on the thing it removes.
        strip = self.xml_code[self.xml_code.index('class="o_ts_queued_strip"'):]
        self.assertNotIn("o_ts_queued_remove", strip)
