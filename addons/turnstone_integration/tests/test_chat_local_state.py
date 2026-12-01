"""The Recents ring and the title filter are client state (OTI-5876).

WHY THIS FILE EXISTS, AND WHY IT RUNS `node`

Two acceptance criteria here are about behaviour, not about the source:

1. the Recents ring buffer works and is bounded;
2. the title filter matches name / agent / skill — and nothing else.

The code that does either lives in
``static/src/js/turnstone_local_state.js``: it imports nothing, and every
function takes the ``storage`` it works on as an argument. That is deliberate,
and it is what makes *this* file possible. The test imports **the shipped
file** — not a copy pasted into the test — as a real ES module (``node
--input-type=module``), hands it a two-line fake ``localStorage``, and calls
it. A pasted copy would keep passing after the real one changed.

The Odoo test image has ``node`` 18 (the ``odoo:19.0`` image ships it), and an
``import()`` of a ``data:text/javascript;base64,…`` URL resolves an
import-free module, so there is no vitest, no npm and no ``package.json`` in
this repository to keep current. ``node`` runs the browser's own module.

WHAT IT IS REALLY GUARDING

* **Nothing regresses.** The pointer and the ring share one key and one write.
  A payload written before the ring existed — the single-session store every
  user has right now — must still restore, and it must appear as the top of the
  ring rather than as a gap. Both are asserted against real payloads.
* **The ring is bounded.** Eight, on write and on read: a store that somehow
  holds a hundred entries is drawn as eight and rewritten as eight.
* **The poll cannot write.** ``rememberOpenSession`` is called on every 2-second
  tick. It must return ``changed: false`` and leave storage untouched when the
  session has not changed — that is one of the two things this ticket exists to
  protect (the thinking panel and the phone layout are the other two).
* **The filter cannot quietly widen.** It matches three fields. ``preview``,
  message bodies and tool output are *not* searched, and a test says so, so a
  later "just also check the preview" is a red test rather than a silent change
  to what the UI's note promises.

See ``design/chat-inventory.md`` items 6 and 7 for the requirement, and
``architecture/chat-client-session-restore.md`` for the pointer this extends.
"""

import re
import shutil
import subprocess

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

MODULE_JS = "static/src/js/turnstone_local_state.js"
CHAT_JS = "static/src/js/turnstone_chat.js"
RAIL_JS = "static/src/js/turnstone_rail.js"

# Everything the assertions below need happens inside this one node process: the
# module is imported once and each case calls into it. Node's own `assert` keeps
# the failure messages readable in the Odoo log.
#
# The cases are written as a list of `[name, fn]` pairs rather than one long
# script so a failure names the case that failed.
HARNESS = r"""
import assert from "node:assert/strict";

const source = process.env.OTI_MODULE_SOURCE;
const mod = await import(
    "data:text/javascript;base64," + Buffer.from(source, "utf8").toString("base64")
);

/** A `localStorage` good enough for the shape the module uses. */
function fakeStorage(seed) {
    const data = new Map(Object.entries(seed || {}));
    const writes = [];
    return {
        data,
        writes,
        getItem(key) {
            return data.has(key) ? data.get(key) : null;
        },
        setItem(key, value) {
            data.set(key, String(value));
            writes.push(["set", key, String(value)]);
        },
        removeItem(key) {
            data.delete(key);
            writes.push(["remove", key]);
        },
    };
}

const cases = [];
const test = (name, fn) => cases.push([name, fn]);

// -- the key, and the compatibility that is the ticket's first condition -----

test("the ring lives in the existing chat.v1 key, not a new one", () => {
    assert.equal(mod.storageKey(7), "turnstone_integration.chat.v1.uid:7");
    assert.equal(mod.storageKey(0), null, "no user, no key");
    assert.equal(mod.STORAGE_VERSION, 1, "the payload grew a field; the key must not move");
});

test("a store from before the ring still restores exactly as it did", () => {
    // The exact payload today's shipped code writes: one session, no `recents`.
    const legacy = {
        uid: 7,
        version: 1,
        session_id: 41,
        agent_id: 3,
        agent_name: "Kafka Ops",
        connection_id: 1,
    };
    const storage = fakeStorage({ "turnstone_integration.chat.v1.uid:7": JSON.stringify(legacy) });
    assert.deepEqual(mod.readStoredSession(7, storage), {
        sessionId: 41,
        agentId: 3,
        agentName: "Kafka Ops",
        connectionId: 1,
    });
    // ...and the same session is the top of the ring, undated.
    assert.deepEqual(mod.readRecents(7, storage), [{ sessionId: 41, at: null }]);
});

test("the restore refuses a payload for someone else", () => {
    const storage = fakeStorage({
        "turnstone_integration.chat.v1.uid:7": JSON.stringify({ uid: 8, session_id: 41 }),
    });
    assert.equal(mod.readStoredSession(7, storage), null);
    assert.deepEqual(mod.readRecents(7, storage), []);
});

// -- the ring ---------------------------------------------------------------

test("remembering sessions builds a ring, newest first, with stamps", () => {
    const storage = fakeStorage();
    const t1 = new Date("2026-11-30T10:00:00Z");
    const t2 = new Date("2026-11-30T11:00:00Z");
    mod.rememberOpenSession(7, storage, { sessionId: 1 }, t1);
    mod.rememberOpenSession(7, storage, { sessionId: 2 }, t2);
    assert.deepEqual(mod.readRecents(7, storage), [
        { sessionId: 2, at: "2026-11-30T11:00:00.000Z" },
        { sessionId: 1, at: "2026-11-30T10:00:00.000Z" },
    ]);
    assert.equal(mod.readStoredSession(7, storage).sessionId, 2, "the pointer is the top");
});

test("reopening a session moves it to the top without duplicating it", () => {
    const storage = fakeStorage();
    const t = (h) => new Date(`2026-11-30T${h}:00:00Z`);
    mod.rememberOpenSession(7, storage, { sessionId: 1 }, t("10"));
    mod.rememberOpenSession(7, storage, { sessionId: 2 }, t("11"));
    mod.rememberOpenSession(7, storage, { sessionId: 3 }, t("12"));
    mod.rememberOpenSession(7, storage, { sessionId: 1 }, t("13"));
    assert.deepEqual(
        mod.readRecents(7, storage).map((e) => e.sessionId),
        [1, 3, 2]
    );
});

test("the ring is bounded at eight, oldest dropped", () => {
    const storage = fakeStorage();
    for (let id = 1; id <= 12; id += 1) {
        mod.rememberOpenSession(7, storage, { sessionId: id }, new Date(2026, 0, id));
    }
    const recents = mod.readRecents(7, storage);
    assert.equal(recents.length, mod.RECENTS_SIZE);
    assert.deepEqual(
        recents.map((e) => e.sessionId),
        [12, 11, 10, 9, 8, 7, 6, 5]
    );
});

test("an over-long stored ring is drawn as eight and rewritten as eight", () => {
    const many = Array.from({ length: 20 }, (_, i) => ({ session_id: i + 1 }));
    const key = "turnstone_integration.chat.v1.uid:7";
    const storage = fakeStorage({ [key]: JSON.stringify({ uid: 7, session_id: 1, recents: many }) });
    assert.equal(mod.readRecents(7, storage).length, 8);
    mod.rememberOpenSession(7, storage, { sessionId: 99 });
    assert.equal(JSON.parse(storage.getItem(key)).recents.length, 8);
});

test("a hand-edited ring cannot smuggle in a non-session", () => {
    const key = "turnstone_integration.chat.v1.uid:7";
    const storage = fakeStorage({
        [key]: JSON.stringify({
            uid: 7,
            recents: [
                { session_id: 0 },
                { session_id: "abc" },
                { session_id: -4 },
                { session_id: 5 },
                { session_id: 5 },
                null,
                { session_id: 6 },
            ],
        }),
    });
    assert.deepEqual(
        mod.readRecents(7, storage).map((e) => e.sessionId),
        [5, 6]
    );
});

test("a stamp that does not parse keeps the row and drops the time", () => {
    const key = "turnstone_integration.chat.v1.uid:7";
    const storage = fakeStorage({
        [key]: JSON.stringify({ uid: 7, recents: [{ session_id: 5, at: "not a date" }] }),
    });
    assert.deepEqual(mod.readRecents(7, storage), [{ sessionId: 5, at: null }]);
});

test("the ring survives closing a conversation; only the pointer goes", () => {
    const storage = fakeStorage();
    mod.rememberOpenSession(7, storage, { sessionId: 1 }, new Date("2026-11-30T10:00:00Z"));
    mod.rememberOpenSession(7, storage, { sessionId: 2 }, new Date("2026-11-30T11:00:00Z"));
    const { recents } = mod.rememberOpenSession(7, storage, null);
    assert.equal(mod.readStoredSession(7, storage), null, "nothing to reopen");
    assert.deepEqual(
        recents.map((e) => e.sessionId),
        [2, 1],
        "a closed chat is still one you had"
    );
    assert.deepEqual(
        mod.readRecents(7, storage).map((e) => e.sessionId),
        [2, 1]
    );
});

// -- the poll ---------------------------------------------------------------

test("remembering the same session again writes nothing and says so", () => {
    const storage = fakeStorage();
    const first = mod.rememberOpenSession(7, storage, { sessionId: 41, agentId: 3 });
    assert.equal(first.changed, true);
    storage.writes.length = 0;

    // Three "polls": the same session, twice more.
    const second = mod.rememberOpenSession(7, storage, { sessionId: 41, agentId: 3 });
    const third = mod.rememberOpenSession(7, storage, { sessionId: 41, agentId: 3 });
    assert.equal(second.changed, false);
    assert.equal(third.changed, false);
    assert.deepEqual(storage.writes, [], "the 2s poll must not touch storage");

    // The stamp did not move either: restamping on every tick would make the
    // Recents order depend on how long a tab was left open.
    const recents = mod.readRecents(7, storage);
    assert.equal(recents.length, 1);
    assert.equal(recents[0].at, first.recents[0].at);
});

test("a changed agent name is a write, and keeps the opening time", () => {
    const storage = fakeStorage();
    const { recents } = mod.rememberOpenSession(
        7,
        storage,
        { sessionId: 41, agentId: 3, agentName: null },
        new Date("2026-11-30T10:00:00Z")
    );
    const openedAt = recents[0].at;
    const again = mod.rememberOpenSession(7, storage, {
        sessionId: 41,
        agentId: 3,
        agentName: "Kafka Ops",
    });
    assert.equal(again.changed, true, "the fallback key changed, so the payload must");
    assert.equal(mod.readStoredSession(7, storage).agentName, "Kafka Ops");
    assert.equal(again.recents[0].at, openedAt, "pollling must not restamp a conversation");
});

// -- the filter -------------------------------------------------------------

const ROW = {
    id: 1,
    name: "Kafka lag on fulfilment consumers",
    agent_name: "Kafka Ops",
    skill: "incident-triage",
    // Real as of OTI-5868: `_as_list_item()` sends the last thing the user
    // said. It is deliberately NOT one of the three fields this filter reads.
    preview: "Both consumers are healthy after the restart.",
};

test("the filter matches the title, case-insensitively and by substring", () => {
    assert.equal(mod.matchesTitleFilter(ROW, "kafka lag"), true);
    assert.equal(mod.matchesTitleFilter(ROW, "FULFILMENT"), true);
    assert.equal(mod.matchesTitleFilter(ROW, "  lag  "), true, "surrounding space is trimmed");
});

test("the filter matches the agent's name and the skill", () => {
    assert.equal(mod.matchesTitleFilter(ROW, "Kafka Ops"), true);
    assert.equal(mod.matchesTitleFilter(ROW, "ops"), true);
    assert.equal(mod.matchesTitleFilter(ROW, "incident"), true);
});

test("an empty filter matches everything, including a row with no fields", () => {
    assert.equal(mod.matchesTitleFilter(ROW, ""), true);
    assert.equal(mod.matchesTitleFilter(ROW, "   "), true);
    assert.equal(mod.matchesTitleFilter({}, ""), true);
    assert.equal(mod.matchesTitleFilter(null, ""), true);
});

test("the filter does NOT search the preview — titles only, as the note says", () => {
    // The promise the template makes ("never words inside a conversation") is
    // only true if this is false. OTI-5868 made `preview` a REAL field on the
    // list row (the last thing the user said, bounded), so this is no longer
    // hypothetical: searching it would let a query find a row by a word that
    // is inside its conversation and is not in the title, the agent or the
    // skill — exactly what the note says cannot happen.
    assert.equal(mod.matchesTitleFilter(ROW, "restart"), false);
    assert.equal(mod.matchesTitleFilter(ROW, "healthy"), false);
    assert.equal(mod.matchesTitleFilter(ROW, "Both consumers"), false);
});

test("a row with no name, agent or skill does not match a real query", () => {
    assert.equal(mod.matchesTitleFilter({ id: 9, preview: "Kafka lag" }, "kafka"), false);
    assert.equal(mod.matchesTitleFilter(null, "kafka"), false);
    assert.equal(mod.matchesTitleFilter({ name: 42, agent_name: null }, "kafka"), false);
});

test("matching is one contiguous substring, never two words apart", () => {
    // "kafka ... lag" is two hits in two different fields; the filter reports
    // a hit only where the reader can see one.
    assert.equal(mod.matchesTitleFilter({ name: "Kafka war room", skill: "lag" }, "kafka lag"), false);
    assert.equal(mod.matchesTitleFilter({ name: "Kafka lag" }, "kafka lag"), true);
});

// -- the title slot's precedence (OTI-5902) ---------------------------------
//
// `railRowLabel` is the one place the order is written down, so these cases
// are the executable version of "user rename → adopted title → derived
// first-message label": each one asserts a step, and the pair of the first two
// is what makes the third safe.

const PLACEHOLDER = "New session";

const row = (fields) => ({
    name: PLACEHOLDER,
    name_is_placeholder: true,
    preview: null,
    agent_name: "Mock Chat Agent",
    ...fields,
});

test("an untitled row shows the first user message, not the agent's name", () => {
    // The exact defect: every Agent-card chat read "Mock Chat Agent", which
    // distinguishes nothing. The derived label does.
    const label = mod.railRowLabel(row({ preview: "What is our Q3 revenue?" }));
    assert.equal(label, "What is our Q3 revenue?");
    assert.notEqual(label, "Mock Chat Agent");
    assert.equal(mod.railLabelIsDerived(row({ preview: "What is our Q3 revenue?" })), true,
        "and the preview line is suppressed, so the row does not say it twice");
});

test("two untitled chats of one agent are told apart by their first message", () => {
    const a = mod.railRowLabel(row({ preview: "What is our Q3 revenue?" }));
    const b = mod.railRowLabel(row({ preview: "Which invoices are overdue?" }));
    assert.notEqual(a, b);
});

test("a user rename wins, even while the row is otherwise untouched", () => {
    const renamed = row({ name: "Quarterly close", name_is_placeholder: false,
                          preview: "What is our Q3 revenue?" });
    assert.equal(mod.railRowLabel(renamed), "Quarterly close");
    assert.equal(mod.railLabelIsDerived(renamed), false,
        "a real title still gets its own preview line");
});

test("an adopted Turnstone title wins over the derived label too", () => {
    // Adoption writes `name` and clears the flag; from the client's side that
    // is indistinguishable from a rename, and it must be: both are a title.
    const adopted = row({ name: "And which of those are over 30 days?",
                          name_is_placeholder: false,
                          preview: "What is our Q3 revenue?" });
    assert.equal(mod.railRowLabel(adopted), "And which of those are over 30 days?");
});

test("the derived label is bounded, with the ellipsis inside the budget", () => {
    const long = "a".repeat(200);
    const label = mod.railRowLabel(row({ preview: long }));
    assert.equal(label.length, mod.RAIL_LABEL_LENGTH);
    assert.equal(label.endsWith("…"), true);
    assert.equal(mod.RAIL_LABEL_LENGTH, 60);
});

test("a label exactly at the limit is not elided", () => {
    const exact = "b".repeat(mod.RAIL_LABEL_LENGTH);
    assert.equal(mod.railRowLabel(row({ preview: exact })), exact);
});

test("a draft with nothing said yet keeps the placeholder", () => {
    // No preview is not "an empty label" — nothing has been read about this
    // conversation, so the row says the one true thing it knows.
    assert.equal(mod.railRowLabel(row({ preview: null })), PLACEHOLDER);
    assert.equal(mod.railRowLabel(row({ preview: "   " })), PLACEHOLDER);
    assert.equal(mod.railLabelIsDerived(row({ preview: null })), false);
});

test("a row from a server without the flag is left exactly as it was", () => {
    // `name_is_placeholder` arrives with this change; an older payload, or a
    // row built by hand in another test, must render its name rather than
    // being re-read as a placeholder (the client never guesses a rename).
    assert.equal(mod.railRowLabel({ name: "Mock Chat Agent", preview: "hello" }),
        "Mock Chat Agent");
    assert.equal(mod.railRowLabel({ name: "Mock Chat Agent" }), "Mock Chat Agent");
    assert.equal(mod.railLabelIsDerived({ name: "Mock Chat Agent", preview: "hello" }), false);
});

test("a missing row is the empty string, never a label", () => {
    assert.equal(mod.railRowLabel(null), "");
    assert.equal(mod.railRowLabel(undefined), "");
    assert.equal(mod.railRowLabel({}), "");
    assert.equal(mod.railLabelIsDerived(null), false);
});

// -- running them -----------------------------------------------------------

let failed = 0;
for (const [name, fn] of cases) {
    try {
        fn();
    } catch (error) {
        failed += 1;
        console.error(`FAIL: ${name}\n${error && error.stack ? error.stack : error}`);
    }
}
console.log(`ran ${cases.length} cases, ${failed} failed`);
if (failed) {
    process.exit(1);
}
"""


def _read(relative_path):
    """Read a file from this addon by its path inside it (see test_phone_layout)."""
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    with open(module_path + "/" + relative_path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop `//` and `/* */` so prose about a rule is not read as the rule."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


@tagged("post_install", "-at_install")
class ChatLocalStateCase(TransactionCase):
    """The shipped module, driven as an ES module by `node`."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = shutil.which("node")
        cls.source = _read(MODULE_JS)

    def _run(self):
        """Import the shipped file and run every case. Returns stdout+stderr."""
        self.assertTrue(
            self.node,
            "no `node` on PATH: this test drives the shipped JS as a real ES module "
            "(see the module docstring). It is part of the odoo:19 test image; "
            "if it is missing, the ring and the filter are untested.",
        )
        result = subprocess.run(
            [self.node, "--input-type=module", "-"],
            input=HARNESS,
            capture_output=True,
            text=True,
            timeout=120,
            env={"OTI_MODULE_SOURCE": self.source, "PATH": "/usr/local/bin:/usr/bin:/bin"},
        )
        return result

    def test_the_ring_and_the_filter(self):
        """Every case above, as one Odoo test.

        One test method rather than one per case: they all need the same
        subprocess (node startup is the cost, not the cases), and the harness
        already names the case that failed in its own output. What a reader
        sees in the Odoo log is the failing case's name and stack.
        """
        result = self._run()
        self.assertEqual(
            result.returncode,
            0,
            "the local-state cases failed:\n%s\n%s" % (result.stdout, result.stderr),
        )
        # A run that collected no case would otherwise pass silently — the
        # failure mode of a harness that stopped registering them.
        self.assertIn(" cases, 0 failed", result.stdout)
        self.assertNotIn("FAIL:", result.stderr)


@tagged("post_install", "-at_install")
class ChatLocalStatePollCase(TransactionCase):
    """The ring must not be written by the poll, and the ring must not own poll
    state.

    `tick()` runs every ~2 seconds and calls `refreshSidebar()` →
    `state.sessions = …`, then (when a session is open) `rememberSession()`.
    The two ways that goes wrong are silent and both have already happened
    once in this codebase — the thinking panel opened on one poll and closed on
    the next, and the phone pane was reset by every poll:

    1. **a storage write on every tick.** A ring that restamps or rewrites
       itself each time re-renders the Recents section every two seconds, and
       a section that re-renders is a section that loses scroll position and
       any transient state.
    2. **ring state living in the polled object.** If the filter or the ring
       were a field of `state` (the object `tick()` replaces wholesale), a poll
       would clear what the reader typed.

    The runtime halves of both are proven in `ChatLocalStateCase` above (the
    no-op write, the unchanged stamp). What is asserted here is the *shape* of
    the two components — the part a later refactor breaks without any test
    going red, because the code would still work on a quiet conversation.
    """

    def test_the_filter_is_not_polled_state(self):
        """`rail.filter` lives in the rail's own `useState`, never in `state`.

        The test is deliberately about the binding rather than the prose: a
        `t-model="state.filter"` would be reset by the next `tick()`.
        """
        xml = _read("static/src/xml/turnstone_chat.xml")
        self.assertIn('t-model="rail.filter"', xml)
        self.assertNotIn('t-model="state.filter"', xml)
        self.assertNotIn('t-model="state.rail', xml)
        rail = _read(RAIL_JS)
        self.assertIn('filter: "",', rail, "the filter is not initialised in rail state")

    def test_the_recents_ring_is_not_polled_state(self):
        """The ring is `rail.recents`, assigned whole, never a field of `state`.

        `this.state.sessions` is replaced on every poll; a ring stored on it
        would be rebuilt from storage every two seconds (or lost), and the
        `rememberSession()` call in `tick()` exists precisely so the ring does
        *not* have to be part of the poll's payload.
        """
        chat = _strip_comments(_read(CHAT_JS))
        rail = _strip_comments(_read(RAIL_JS))
        self.assertIn("this.rail.recents = recents", chat)
        self.assertNotIn("state.recentIds", chat)
        self.assertNotIn("state.recentIds", rail)
        self.assertNotIn("this.rail.recents.push", chat, "assign, do not mutate in place")
        # The rail reads the ring once, at setup (`railReadRecents()`); a getter
        # that read storage would do one `localStorage.getItem()` per row per
        # poll, and `railGroups` runs on every poll.
        self.assertEqual(
            rail.count("readRecents("),
            1,
            "the ring is read somewhere other than setup — see railReadRecents()",
        )
        self.assertIn("readRecents(user.userId, browser.localStorage)", rail)

    def test_the_pointer_and_the_ring_have_one_writer(self):
        """`chat.v1` is written by `rememberOpenSession()` and nowhere else.

        The rail shipped its own key (`turnstone_integration.rail.v1`) before
        this ticket. Two writers of one fact is how "reopen where I was" and
        "my recent conversations" drift apart, so the second key is gone and
        nothing else may `setItem` under the chat's namespace.
        """
        for path in (CHAT_JS, RAIL_JS):
            source = _strip_comments(_read(path))
            self.assertNotIn("rail.v1", source, f"{path} still has the second recents key")
            self.assertNotIn("setItem", source, f"{path} writes storage directly")
            self.assertNotIn("localStorage.setItem", source)
        module = _strip_comments(_read(MODULE_JS))
        self.assertEqual(
            module.count("storage.setItem("),
            1,
            "more than one write path: the pointer and the ring must be one write",
        )
