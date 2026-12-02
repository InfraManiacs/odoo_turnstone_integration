"""Stop is reachable whenever the agent is working (OTI-5949).

WHY THIS FILE EXISTS

The defect this ticket closed was not a missing button. Stop was built, styled,
wired and worked — it rendered under `t-if="state.session.state === 'thinking'"`
and nowhere else (OTI-5947 §3.6, measured). So it was absent on a session parked
on an approval, absent for any state `_map_state` had not learned, and absent
from the one place a person's hand already is while reading. Nothing failed when
that was true, which is exactly why it survived to be reported by the owner as
"no stop button".

Four things are asserted here, and each is the sort a later reasonable edit
breaks silently:

1. **One predicate.** `agentIsWorking` is the ONLY decision, both Stop buttons
   and the transcript's live line read it, and no template compares `state`
   against a string to decide whether to draw Stop. The function is extracted
   from the shipped file and RUN (node, like `test_chat_local_state.py`) over the
   real session shapes — including the two that made this a ticket.
2. **Placement.** A Stop sits in the composer footer, in the same block as the
   pill, and not only in the header's row of glyphs.
3. **Acknowledgement, no double-fire.** The click names the action while it is in
   flight, and the request is taken under `withBusy('stop', …)` — the lock is
   what makes a second click a no-op, which a `disabled` attribute alone does
   not guarantee for a double-click inside one render frame.
4. **A human failure sentence.** Stop's failure used to print
   `HTTP 501 … {"owner":"unclaimed",…}` verbatim in a toast. The raw text must
   not reach the notification.

Static + `node`-driven, deliberately: the behaviour was verified in a browser on
the dev stack (screenshots attached to the ticket), and this file is what keeps
the rules true afterwards.
"""

import json
import os
import re
import shutil
import subprocess

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

CHAT_XML = "static/src/xml/turnstone_chat.xml"
CHAT_JS = "static/src/js/turnstone_chat.js"
CHAT_SCSS = "static/src/scss/turnstone_chat.scss"


def _read(relative_path):
    """Read a file from this addon by its path inside it (see test_phone_layout)."""
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop `//` and `/* */` so prose about a rule is not read as the rule."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def _strip_xml_comments(source):
    return re.sub(r"<!--.*?-->", "", source, flags=re.S)


def _block_at(source, signature):
    """The whole `{…}` block of the function whose header is `signature`.

    Brace-counted rather than regexed: the body contains object literals and
    nested blocks, and a non-greedy match to the first `}` would hand the test a
    truncated function — which would then throw, look like a code bug, and teach
    the next reader to distrust the test rather than the code.
    """
    start = source.find(signature)
    assert start != -1, f"{signature} is gone from {CHAT_JS}"
    brace = source.index("{", start + len(signature) - 1)
    depth, position = 0, brace
    while position < len(source):
        if source[position] == "{":
            depth += 1
        elif source[position] == "}":
            depth -= 1
            if depth == 0:
                return source[start : position + 1]
        position += 1
    raise AssertionError(f"{signature}'s body is not closed")


#: The predicate, in isolation: the two state sets and the function, extracted
#: from the shipped module. Copied out rather than re-implemented — a copy of the
#: *rule* in the test would keep passing after the real one changed, which is the
#: failure mode this whole file exists to avoid.
def _predicate_source(js):
    start = js.find("const WORKING_STATES")
    assert start != -1, "the working-state list is gone"
    end = js.find("function agentIsWorking(session)")
    assert end != -1, "agentIsWorking is gone"
    return js[start : end] + _block_at(js, "function agentIsWorking(session)")


def _failure_message_source(js):
    return _block_at(js, "function stopFailureMessage(raw)")


#: Every case is `[name, session, expected]`. The first two are the shapes that
#: made this a ticket: a session parked on an approval, and a state the client
#: has never seen carrying the server's own activity text.
PREDICATE_CASES = [
    # -- working: Stop must be drawn -------------------------------------
    ["thinking", {"state": "thinking"}, True],
    ["running (once #5947's map lands)", {"state": "running"}, True],
    ["attention: parked on an approval", {"state": "attention"}, True],
    ["a mixed-case label from a future server", {"state": "Thinking"}, True],
    ["a working state with whitespace", {"state": " attention "}, True],
    ["an unknown state with activity text", {"state": "paused", "activity": "Reading invoice lines"}, True],
    ["an empty state with activity text", {"state": "", "activity": "Reading invoice lines"}, True],
    ["a null state with activity text", {"state": None, "activity": "Bash"}, True],
    ["an unknown state whose hint says working", {"state": "spawning", "activity_state": "thinking"}, True],
    # -- settled: nothing is in flight, so nothing to stop ---------------
    ["idle", {"state": "idle"}, False],
    ["idle holding a stale activity string", {"state": "idle", "activity": "Reading invoice lines"}, False],
    ["idle with a working activity_state", {"state": "idle", "activity_state": "thinking"}, False],
    ["draft: no workstream yet", {"state": "draft"}, False],
    ["error: the last turn has ended", {"state": "error"}, False],
    ["closed is terminal", {"state": "closed"}, False],
    ["an unknown state with no evidence at all", {"state": "paused"}, False],
    ["an unknown state with an unknown hint", {"state": "paused", "activity_state": "paused"}, False],
    ["no session at all", None, False],
]

NODE_HARNESS = r"""
import assert from "node:assert/strict";

// The two pieces of the shipped module this file drives, in source form.
const predicateSource = process.env.OTI_PREDICATE_SOURCE;
const failureSource = process.env.OTI_FAILURE_SOURCE;
const cases = JSON.parse(process.env.OTI_PREDICATE_CASES);

// `_t` as the small part of Odoo's translator these functions use: a term and
// `%(name)s` substitutions. Anything richer here would be testing Odoo.
const moduleSource = [
    "const _t = (term, subs) => (subs",
    "  ? term.replace(/%\\(([a-z_]+)\\)s/g, (m, k) => String(subs[k]))",
    "  : term);",
    predicateSource,
    failureSource,
    "export { agentIsWorking, stopFailureMessage };",
].join("\n");

const mod = await import(
    "data:text/javascript;base64," + Buffer.from(moduleSource, "utf8").toString("base64")
);

const failures = [];
for (const [name, session, expected] of cases) {
    const actual = mod.agentIsWorking(session);
    if (actual !== expected) {
        failures.push(`agentIsWorking(${JSON.stringify(session)}) [${name}] -> ${actual}, expected ${expected}`);
    }
}

// The failure sentence. The raw payloads are the ones measured in OTI-5947 §3.7
// and the shape `turnstone_client._request` produces on a real server.
const realServer = "Turnstone returned HTTP 501 for /v1/api/route/workstreams/ws-dev-3-child/cancel:\n" +
    '{"owner":"unclaimed","detail":"Route is declared so the path shape is fixed; unclaimed implements it."}';
const cases2 = [
    // A code survives, the payload does not.
    [realServer, (text) => {
        if (!/\b501\b/.test(text)) throw new Error("the HTTP status is gone: " + text);
        if (/unclaimed|Route is declared|owner/.test(text)) throw new Error("the server body leaks: " + text);
        if (/HTTP 501 for|\\n|\{/.test(text)) throw new Error("machine text leaks: " + text);
    }],
    // No status at all still gets a sentence, and one that does not claim success.
    ["", (text) => {
        if (!text) throw new Error("an empty message");
        if (!/could not be stopped/i.test(text)) throw new Error("does not say it failed: " + text);
        if (/\bStopped\./.test(text)) throw new Error("claims the agent stopped: " + text);
    }],
    [null, (text) => {
        if (!text) throw new Error("an empty message for a null error");
    }],
    // A 409 says 409, and never the JSON that came with it.
    ['HTTP 409 on /v1/api/workstreams/x/cancel: {"error":"conflict"}', (text) => {
        if (!/\b409\b/.test(text)) throw new Error("the status is gone: " + text);
        if (/conflict|\{/.test(text)) throw new Error("the body leaks: " + text);
    }],
];
for (const [raw, check] of cases2) {
    const text = mod.stopFailureMessage(raw);
    try {
        check(text);
    } catch (error) {
        failures.push(`stopFailureMessage(${JSON.stringify(raw)}): ${error.message}`);
    }
}

if (failures.length) {
    console.error(failures.join("\n"));
    process.exit(1);
}
console.log(`ran ${cases.length + cases2.length} cases`);
"""


@tagged("post_install", "-at_install")
class TestStopAvailability(TransactionCase):
    """Stop's availability, placement and failure text, against the shipped files."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = shutil.which("node")
        cls.raw_js = _read(CHAT_JS)
        cls.js = _strip_comments(cls.raw_js)
        cls.raw_xml = _read(CHAT_XML)
        cls.xml = _strip_xml_comments(cls.raw_xml)
        cls.scss = _strip_comments(_read(CHAT_SCSS))

    # -- criterion 1: one predicate, every reader --------------------------

    def test_the_predicate_answers_every_real_session_shape(self):
        """`agentIsWorking` is RUN, not read, over the shapes that matter.

        Node, like `test_chat_local_state.py`: the shipped function is imported
        as a real module and called. The table above includes both directions of
        the failure this ticket is about — `attention` (working, used to have no
        Stop) and an `idle` session still carrying an `activity` string (not
        working, and a Stop there would be a lie in the other direction).
        """
        self.assertTrue(
            self.node,
            "no `node` on PATH: this test runs the shipped predicate as a real ES "
            "module. It is part of the odoo:19 test image; without it, criterion 1 "
            "is untested.",
        )
        result = subprocess.run(
            [self.node, "--input-type=module", "-"],
            input=NODE_HARNESS,
            capture_output=True,
            text=True,
            timeout=120,
            env={
                "OTI_PREDICATE_SOURCE": _predicate_source(self.raw_js),
                "OTI_FAILURE_SOURCE": _failure_message_source(self.raw_js),
                "OTI_PREDICATE_CASES": json.dumps(PREDICATE_CASES),
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            },
        )
        self.assertEqual(
            result.returncode,
            0,
            "the predicate no longer answers what it promises:\n"
            + (result.stderr or "") + (result.stdout or ""),
        )
        self.assertIn("ran %d cases" % (len(PREDICATE_CASES) + 4), result.stdout)

    def test_the_component_getter_delegates_rather_than_reimplementing(self):
        """One predicate means one body.

        The getter is what the template calls; if it grew its own comparison the
        test above would still pass while the button read a different rule — the
        exact split this ticket exists to remove.
        """
        getter = _block_at(self.js, "get agentIsWorking()")
        self.assertIn("agentIsWorking(this.state.session)", getter)
        self.assertNotIn("thinking", getter)

    def test_no_template_decides_stop_from_a_state_string(self):
        """The defect, asserted absent.

        `state.session.state === 'thinking'` is what hid Stop in every other
        working state, so no Stop — and no working line — may be conditioned on a
        state string again. Retry and Rewind stay on `state.session.state ===
        'idle'` (that is their own rule, and this ticket does not touch them), so
        the assertion is the narrower true one: `thinking` must not be a
        condition anywhere, and every element that draws Stop must be
        conditioned on the predicate.
        """
        self.assertIsNone(
            re.search(r"['\"]thinking['\"]\s*===?|===?\s*['\"]thinking['\"]", self.xml),
            "the template is comparing the state string against 'thinking' again",
        )
        self.assertNotIn("state === 'thinking'", self.js)
        # Two Stops, two placements, one condition. The header's button carries it
        # itself; the composer's sits inside the bar that carries it (the bar IS
        # the working state — the text and the control leave together).
        self.assertGreaterEqual(self.xml.count('t-if="this.agentIsWorking"'), 2)
        header_stop = self._button_with_class("o_ts_head_act_text")
        self.assertIn("this.agentIsWorking", header_stop)
        bar_open = self.xml.find('<div t-if="this.agentIsWorking" class="o_ts_working"')
        self.assertNotEqual(bar_open, -1, "the working bar is not the predicate's")
        bar = self.xml[bar_open : self.xml.find("</footer>", bar_open)]
        self.assertIn("o_ts_working_stop", bar)
        self.assertIn("this.cancelGeneration()", bar)

    def _button_with_class(self, class_name):
        """The whole `<button …>…</button>` element that carries `class_name`.

        From its opening tag to its matching close: the header's Stop, so an
        assertion about its `t-if` is about that button and not about whichever
        `.o_ts_head_act_text` came first in the file.
        """
        opened = self.xml.find(class_name)
        self.assertNotEqual(opened, -1, f"{class_name} is gone")
        start = self.xml.rfind("<button", 0, opened)
        end = self.xml.find("</button>", opened)
        self.assertNotEqual(start, -1, f"{class_name} is not on a button")
        return self.xml[start : end + len("</button>")]

    # -- criterion 2: findable while reading -------------------------------

    def test_stop_is_in_the_composer_and_not_only_the_header(self):
        """Placement is the requirement, so it is asserted.

        The header's actions are 34px glyph buttons at the top of the pane
        competing with Retry, Rewind and Close. The composer footer is
        `flex: 0 0 auto` — it never scrolls with the thread — and it is where the
        hand is while reading and typing. Both Stops read `this.agentIsWorking`.
        """
        composer = self.xml.find('class="o_ts_composer"')
        self.assertNotEqual(composer, -1, "the composer footer is gone")
        working = self.xml.find('t-if="this.agentIsWorking" class="o_ts_working"', composer)
        self.assertNotEqual(working, -1, "there is no working bar above the composer")
        # ...before the pill, so it sits between the thread and the input.
        pill = self.xml.find('class="o_ts_pill"', composer)
        self.assertLess(working, pill, "the working bar is drawn below the input")
        # ...and inside that block there is the control.
        block = self.xml[working : working + 2600]
        self.assertIn("this.cancelGeneration()", block)
        self.assertIn("o_ts_working_stop", block)
        self.assertIn("'Stopping…' : 'Stop'", block)

    def test_both_stops_come_from_the_one_predicate(self):
        """Header and composer: two buttons, one rule, one action."""
        self.assertIn("this.agentIsWorking", self.xml)
        self.assertGreaterEqual(
            self.xml.count("this.cancelGeneration()"),
            2,
            "Stop is no longer reachable from both the header and the composer",
        )
        # The button's own class, so a later restyle can find it and a later
        # ticket can move it without hunting a bare word.
        self.assertIn("o_ts_working_stop", self.xml)
        self.assertIn(".o_ts_working_stop", self.scss)
        self.assertIn(".o_ts_working", self.scss)

    def test_the_bar_carries_the_servers_own_words(self):
        """`activity` when there is one, the state's own label when there is not.

        The same fact the transcript's live line shows, so a person reading the
        thread and a person with their hand on the composer read one sentence —
        and the fallback is `stateLabel`, the header's own word for the same
        state, so the bar cannot say "Working…" over a session the header calls
        "Waiting for you".
        """
        working = self.xml[self.xml.find('class="o_ts_working"') :][:2600]
        self.assertIn("this.workingLine", working)
        line = _block_at(self.js, "get workingLine()")
        self.assertIn("state.session", line)
        self.assertIn(".activity", line)
        self.assertIn("this.stateLabel(state)", line)
        # ...and the label it borrows knows what `running` and `attention` are.
        # `stateLabel(state) {` — with the brace — so the search anchors on the
        # method's own definition rather than on `this.stateLabel(state)` inside
        # `workingLine` above it.
        labels = _block_at(self.js, "stateLabel(state) {")
        self.assertIn("attention: _t(\"Waiting for you\")", labels)
        self.assertIn("running:", labels)

    def test_the_phone_keeps_the_bar(self):
        """A phone is where the header's 34px row is furthest from the thumb."""
        phone = self.scss[self.scss.find("@media (max-width: 760px)") :]
        self.assertIn(".o_ts_working", phone, "the working bar has no phone rule")
        self.assertIn("max-width: 100%", phone)

    # -- criterion 3: acknowledgement, and no double-fire -------------------

    def test_the_request_is_taken_under_the_busy_lock(self):
        """`withBusy` is what actually prevents a double fire.

        A `disabled` attribute only lands on the next render; two clicks inside
        one frame both reach the handler. `withBusy` takes the lock
        synchronously, before the first `await`, so the second call returns.
        """
        cancel = _block_at(self.js, "async cancelGeneration()")
        self.assertIn('this.withBusy("stop"', cancel)
        self.assertIn('rpc("/turnstone/session/cancel"', cancel)
        # ...and the lock is taken before the RPC, or a click during the round
        # trip is not prevented.
        self.assertLess(
            cancel.find('withBusy("stop"'),
            cancel.find('rpc("/turnstone/session/cancel"'),
        )
        self.assertIn('t-att-disabled="state.busy"', self.xml)

    def test_the_click_is_acknowledged_immediately(self):
        """Feedback at the click, before the server answers.

        Two places, both from state the first render already has: the button says
        "Stopping…" and the composer note says the same in a sentence. Then the
        answer says what actually happened.
        """
        self.assertIn("Stopping…", self.xml)
        self.assertIn("Stopping — cancelling the turn now.", self.js)
        self.assertIn("busy === ", self.js)
        # The toast is written from the session that came back, not assumed —
        # and not from `this.state.session`, which may have been replaced by a
        # different conversation during the round trip.
        acknowledge = _block_at(self.js, "acknowledgeStop(answered)")
        self.assertIn("agentIsWorking(answered)", acknowledge)
        self.assertNotIn("this.agentIsWorking", acknowledge)
        self.assertIn("notification.add", acknowledge)

    def test_a_stopped_session_is_visible_on_screen(self):
        """The bar and the header Stop leave on the same render the state lands.

        "Stopped" has to be observable: `acknowledgeStop` picks its sentence
        from `agentIsWorking` on the ANSWERED session, so the words and the
        controls cannot disagree. Each branch must promise something different,
        or the acknowledgement says nothing.
        """
        acknowledge = _block_at(self.js, "acknowledgeStop(answered)")
        branches = re.findall(r"_t\(\s*[\"']([^\"']{20,})", acknowledge, re.S)
        self.assertGreaterEqual(
            len(branches), 2, "acknowledgeStop no longer distinguishes the two outcomes"
        )
        self.assertIn("no longer working", " ".join(branches))
        self.assertIn("winding down", " ".join(branches))

    def test_the_cancel_keeps_watching(self):
        """A cancel is a request, so the pane must not freeze on it.

        The old handler called `stopPolling()`, which is right for Close (the
        session is gone) and wrong here: a turn that is still unwinding would
        keep the screen reading "Working…" until the user clicked something.
        """
        cancel = _block_at(self.js, "async cancelGeneration()")
        self.assertIn("this.maybePoll()", cancel)
        self.assertNotIn("this.stopPolling()", cancel)

    def test_a_slow_stop_cannot_replace_another_conversation(self):
        """The answer belongs to the session that was stopped, not to the pane.

        The round trip takes time and the rail is live, so the person can open a
        different conversation before the cancel answers. Assigning
        `res.session` unconditionally would replace the conversation they are
        now reading with the one they stopped, and restarting the poll for it
        would leave the new one un-polled. The guard is asserted here because
        nothing else notices if it is removed: both branches of the toast are
        still reachable.
        """
        cancel = _block_at(self.js, "async cancelGeneration()")
        self.assertIn("const stillOpen", cancel)
        self.assertIn("this.state.session.id === sessionId", cancel)
        # Every write to the open session, and the poll restart, sit behind it.
        still_open_at = cancel.find("const stillOpen")
        self.assertLess(still_open_at, cancel.find("this.state.session = res.session"))
        self.assertLess(still_open_at, cancel.find("this.maybePoll()"))

    # -- criterion 4: a human failure sentence -----------------------------

    def test_the_raw_server_text_does_not_reach_the_toast(self):
        """Measured in OTI-5947 §3.7: Stop printed
        `HTTP 501 … {"owner":"unclaimed",…}` to the user.

        `stopFailureMessage` keeps the one part a person can repeat (the HTTP
        status) and drops the rest. The cases above run it over the real payload
        and over a real-server-shaped one.
        """
        failure = _block_at(self.js, "function stopFailureMessage(raw)")
        self.assertIn("HTTP", failure)
        # The raw text must not be spread into the message.
        self.assertNotIn("${", failure.replace("${status}", ""))
        self.assertNotIn("%s", failure)

    def test_the_failure_path_does_not_use_the_generic_fail(self):
        """`fail()` stops the poll loop, which is the wrong thing after a failed
        stop: the agent is still working, and a frozen view of it is worse than
        the toast. It also prints whatever string it is given, which is how the
        server's body got there in the first place.
        """
        cancel = _block_at(self.js, "async cancelGeneration()")
        self.assertIn("this.failedStop(", cancel)
        self.assertNotIn("this.fail(res.error)", cancel)
        failed_stop = _block_at(self.js, "failedStop(message, detail)")
        self.assertIn("this.maybePoll()", failed_stop)
        self.assertNotIn("this.stopPolling()", failed_stop)
        # The raw text goes where somebody debugging will look, not where a user
        # reads it.
        self.assertIn("console.warn", failed_stop)
        self.assertIn("sticky: true", failed_stop)