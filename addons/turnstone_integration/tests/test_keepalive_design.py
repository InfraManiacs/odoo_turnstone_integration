"""The keepalive: a hidden tab misses nothing and idles nothing out (OTI-5970).

WHY THIS FILE EXISTS

`decisions/004-connection-resilience-retry-and-keepalive.md` records the defect
from the record: `visibilitychange` called `stopPolling()` and `tick()`
early-returns while hidden, so a backgrounded chat touched the workstream
**never**. It idled past Turnstone's `server.workstream_idle_timeout` (120 min,
from source — OTI-5964) and past any outer proxy's idle window, and the next
read then answered 404 — a 404 the session layer takes as a statement about the
session. The conversation the user came back to was gone.

The fix is a **slow, read-only heartbeat**: one `GET session_detail` a minute,
including while `document.hidden`, on its own timer, and cleared when the
conversation is closed, the pane is torn down, or the tab is closed. The 2s poll
must NOT resume while hidden — it renders, and a background tab has nobody to
render for.

WHAT IS ASSERTED, AND WHY EACH ONE CAN REGRESS SILENTLY

1. **The beat is its own timer, at 60 s, and the poll stays stopped.** The
   obvious wrong fix is to resume the poll when hidden: everything looks right
   in a browser, and a background tab then costs a full transcript sync every
   two seconds forever. The other silent regression is a beat on
   `pollHandle` — stopping the poll (fifteen call sites) then silently stops the
   keepalive, which is the original bug wearing the fix's clothes.
2. **GET only, no tokens.** A beat that sends, cancels or approves would be a
   background tab acting on a conversation nobody is watching, and would spend
   model tokens to keep a connection warm. `sync: true` is asserted, because a
   read of the local mirror is a no-op on the wire and keeps nothing alive.
3. **No UI flash.** The scroll effect's signature includes
   `threadMessages.length` and `state.session.state`, so a beat that writes its
   response back can fire an auto-scroll from a tab the reader is not in — they
   come back to the bottom of a conversation they had scrolled up in. The beat
   must therefore leave `state.session` and its `messages` array alone.
4. **Cleared on close, teardown and page hide.** One timer, one place
   (`stopPolling()`); `pagehide` for the closing-tab case `onWillUnmount` does
   not always get; and the bfcache case (`event.persisted`) must KEEP it,
   because a page restored from the back/forward cache resumes its timers and
   has nothing else to re-arm them.

HOW IT IS DRIVEN

`node`, like `test_chat_local_state.py` and `test_stop_availability.py`: the
**shipped** `turnstone_chat.js` is imported as a real ES module with only its
import specifiers stubbed, and its **real** `setup()`, `maybePoll()`,
`stopPolling()` and lifecycle hooks are called. `setTimeout`/`clearTimeout` are
replaced with a clock this harness holds, so "was a beat armed, at what delay"
is a fact rather than a race, and `document`/`window` are a stub whose listeners
the harness dispatches.

The code is also checked statically for the two shapes that would pass the
runtime cases for the wrong reason: a heartbeat scheduled onto `pollHandle`, and
`HEARTBEAT_INTERVAL` drifting off 60 s.

The behaviour was verified in a real browser as well (the request while hidden,
in `scripts/check-keepalive-browser.mjs`); what this file keeps true afterwards
is the rule.
"""

import os
import re
import shutil
import subprocess

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

CHAT_JS = "static/src/js/turnstone_chat.js"
RAIL_JS = "static/src/js/turnstone_rail.js"
LOCAL_STATE_JS = "static/src/js/turnstone_local_state.js"
MARKDOWN_JS = "static/src/js/markdown.js"


def _read(relative_path):
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop `//` and `/* */` so prose about a rule is not read as the rule."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def _block_at(source, signature):
    """The whole `{…}` body of the member whose declaration starts at `signature`.

    Brace-counted rather than regexed: `heartbeat()` contains object literals
    and a `try/finally`, and a non-greedy match to the first `}` would hand the
    test a truncated function — which would then fail for the wrong reason and
    teach the next reader to distrust the test rather than the code.
    """
    start = source.find(signature)
    assert start != -1, "%s is gone from %s" % (signature, CHAT_JS)
    brace = source.index("{", start + len(signature) - 1)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError("%s's body is not closed" % signature)


#: The module's socket, the browser it runs in, and a clock the harness owns —
#: then every case, in order. Copied out of the shipped source rather than
#: re-implemented: a re-implementation of `heartbeat()` would keep passing after
#: the real one changed, which is the failure mode this file exists to prevent.
HARNESS = r"""
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";

const ROOT = process.env.OTI_MODULE_ROOT;
if (!ROOT) {
    throw new Error("OTI_MODULE_ROOT is not set: the harness must be pointed at the addon");
}
const read = (relative) => readFileSync(path.join(ROOT, ...relative.split("/")), "utf8");

const RAIL_SOURCE = read("static/src/js/turnstone_rail.js");
const CHAT_SOURCE = read("static/src/js/turnstone_chat.js");
const LOCAL_SOURCE = read("static/src/js/turnstone_local_state.js");
const MARKDOWN_SOURCE = read("static/src/js/markdown.js");

// -- a clock this file owns, so "a timer was armed, at what delay" is a fact --
//
// The shipped setTimeout/clearTimeout only, and only for the module: the
// harness's own `setImmediate` is left alone, because returning from the
// visibility handler has to be awaited the way the browser would.

let timers = [];
let nextTimerId = 1;
globalThis.setTimeout = (fn, ms) => {
    const id = nextTimerId++;
    timers.push({ id, fn, ms });
    return id;
};
globalThis.clearTimeout = (id) => {
    timers = timers.filter((timer) => timer.id !== id);
};
const pending = () => timers.map((timer) => timer.ms);
/** Fire the one armed timer, the way the browser would a minute later. */
const fire = async () => {
    const timer = timers.shift();
    assert.ok(timer, "no timer was armed — a beat that cannot fire is not a keepalive");
    await timer.fn();
};
/**
 * Fire the one armed timer WITHOUT waiting for it to finish.
 *
 * `fire()` returns once the timer's callback has settled, which is the wrong
 * shape for the case this file exists to keep: a beat that is mid-flight — its
 * GET out, its response not back — when the pane is torn down. `start()` runs
 * the callback up to its first await and hands back the promise; the case then
 * tears down, releases the gate and awaits. Nothing else in the file uses it.
 */
const start = () => {
    const timer = timers.shift();
    assert.ok(timer, "no timer was armed — a beat that cannot fire is not a keepalive");
    return timer.fn();
};
/** Let every microtask the module queued run, the way the browser's turn would. */
const settle = async () => {
    for (let i = 0; i < 3; i += 1) {
        await new Promise((resolve) => setImmediate(resolve));
    }
};

// -- the module's socket, recorded ----------------------------------------

//: Set by `holdSessionGet()`: the next `outstanding` session/get responses hang
//: here until the case releases them, which is how a beat is held mid-flight.
let GATE = null;
/**
 * Make the next `count` `/turnstone/session/get` responses wait for `release()`.
 *
 * The defect is a beat whose GET has gone out but whose response has not come
 * back. The harness's socket resolves at once, so without this every beat is
 * already settled by the time a case could unmount — which is exactly why the
 * shipped suite drove unmount only from a settled state and shipped red.
 */
function holdSessionGet(count = 1) {
    const gate = { outstanding: count, called: 0, released: false, waiters: [] };
    gate.release = () => {
        gate.released = true;
        if (GATE === gate) {
            GATE = null;
        }
        for (const wake of gate.waiters.splice(0)) {
            wake();
        }
    };
    GATE = gate;
    return gate;
}

const CALLS = [];
globalThis.__otiRpc = async (route, params) => {
    CALLS.push({ route, params });
    if (route === "/turnstone/session/get") {
        if (GATE && GATE.outstanding > 0 && !GATE.released) {
            GATE.outstanding -= 1;
            GATE.called += 1;
            await new Promise((resolve) => GATE.waiters.push(resolve));
        }
        return {
            session: {
                id: params.session_id,
                state: "idle",
                name: "Amsterdam patch window",
                // A DIFFERENT body list from the one on screen: replacing
                // `state.session` with this is exactly the auto-scroll bug
                // criterion 3 forbids, and the payload has to be able to cause
                // it for the case that forbids it to mean anything.
                messages: [
                    { id: 1, role: "user", body: "hello" },
                    { id: 2, role: "assistant", body: "a new turn arrived while you were away" },
                ],
            },
        };
    }
    if (route === "/turnstone/bootstrap") {
        return { sessions: [], groups: [] };
    }
    throw new Error(`${route} is not read-only — a keepalive may only read`);
};

// -- the browser the chat runs in -----------------------------------------

const VISIBILITY = { hidden: false };
//: What the module bound to the window, through `browser.addEventListener`.
const WINDOW_LISTENERS = {};
globalThis.__otiWindowListeners = {
    add(name, fn) { (WINDOW_LISTENERS[name] ||= []).push(fn); },
    remove(name, fn) { WINDOW_LISTENERS[name] = (WINDOW_LISTENERS[name] || []).filter((f) => f !== fn); },
};
const LISTENERS = { document: {}, window: WINDOW_LISTENERS };

globalThis.document = {
    get hidden() {
        return VISIBILITY.hidden;
    },
    addEventListener(name, fn) {
        (LISTENERS.document[name] ||= []).push(fn);
    },
    removeEventListener(name, fn) {
        LISTENERS.document[name] = (LISTENERS.document[name] || []).filter((f) => f !== fn);
    },
};
const dispatch = (target, name, event) => {
    for (const fn of [...(LISTENERS[target][name] || [])]) {
        fn(event || {});
    }
};

const STORE = new Map();
globalThis.__otiStorage = {
    getItem: (key) => (STORE.has(key) ? STORE.get(key) : null),
    setItem: (key, value) => STORE.set(key, String(value)),
    removeItem: (key) => STORE.delete(key),
};
globalThis.__otiUid = 7;
globalThis.__otiHooks = { willStart: [], unmount: [] };

const dataUrl = (source) =>
    "data:text/javascript;base64," + Buffer.from(source, "utf8").toString("base64");

/** Load `source` with each import specifier replaced, asserting it is there once. */
function stub(source, replacements) {
    let out = source;
    for (const [specifier, replacement] of Object.entries(replacements)) {
        const quoted = `"${specifier}"`;
        const occurrences = out.split(quoted).length - 1;
        assert.equal(
            occurrences,
            1,
            `\`${specifier}\` is imported ${occurrences} times; the harness replaces it once`
        );
        out = out.replace(quoted, `"${dataUrl(replacement)}"`);
    }
    return out;
}

const OWL = `
    export const useState = (value) => value;
    export const onWillStart = (fn) => globalThis.__otiHooks.willStart.push(fn);
    export const onWillUnmount = (fn) => globalThis.__otiHooks.unmount.push(fn);
    export const useEffect = (fn) => { globalThis.__otiHooks.effect = fn; };
    export const useRef = (name) => ({ el: null, name });
    export const Component = class Component {
        constructor(props) { this.props = props || {}; }
        setup() {}
    };
    export const markup = (value) => value;
`;

const STUBS = {
    "@odoo/owl": OWL,
    "@web/core/registry": `export const registry = { category: () => ({ add: () => {} }) };`,
    "@web/core/network/rpc": `export const rpc = (route, params) => globalThis.__otiRpc(route, params);`,
    "@web/core/utils/hooks": `
        export const useService = (name) => ({ ref() {}, doAction() {}, add() {} });
    `,
    "@web/core/l10n/translation": `
        export const _t = (message, vars) =>
            String(message).replace(/%\\((\\w+)\\)/g, (whole, key) =>
                vars && key in vars ? vars[key] : whole);
    `,
    "@web/core/user": `export const user = { userId: globalThis.__otiUid };`,
    "@web/core/browser/browser": `
        // The real object is Odoo's window seam (see web/static/src/core/browser/
        // browser.js): every window method bound, so a component that binds a
        // window listener can be driven without a window. This is the smallest
        // version of that — localStorage, and add/removeEventListener wired to
        // the harness's own listener table so "was the listener bound, and was
        // it released" are things this file can see.
        export const browser = {
            localStorage: globalThis.__otiStorage,
            addEventListener: (name, fn) => globalThis.__otiWindowListeners.add(name, fn),
            removeEventListener: (name, fn) => globalThis.__otiWindowListeners.remove(name, fn),
        };
    `,
};

const LOCAL_URL = dataUrl(LOCAL_SOURCE);
const MARKDOWN_URL = dataUrl(stub(MARKDOWN_SOURCE, { "@odoo/owl": OWL }));
const RAIL_URL = dataUrl(stub(RAIL_SOURCE, {
    "@odoo/owl": OWL,
    "@web/core/network/rpc": STUBS["@web/core/network/rpc"],
    "@web/core/l10n/translation": STUBS["@web/core/l10n/translation"],
    "@web/core/user": STUBS["@web/core/user"],
    "@web/core/browser/browser": STUBS["@web/core/browser/browser"],
    "@turnstone_integration/js/turnstone_local_state": `export * from "${LOCAL_URL}";`,
}));

const CHAT_URL = dataUrl(stub(CHAT_SOURCE, {
    ...STUBS,
    "@turnstone_integration/js/markdown": `export { renderMarkdown } from "${MARKDOWN_URL}";`,
    "@turnstone_integration/js/turnstone_rail": `export { RailMixin, glyphInitial } from "${RAIL_URL}";`,
    "@turnstone_integration/js/turnstone_local_state": `export * from "${LOCAL_URL}";`,
}));

const { TurnstoneChat } = await import(CHAT_URL);
assert.equal(typeof TurnstoneChat, "function", "TurnstoneChat is no longer exported");

const APP = { show() {}, async waitForIdle() {} };

/** A freshly mounted pane, in a browser showing no conversation of its own. */
function mount({ closed = false, noSession = false } = {}) {
    timers = [];
    CALLS.length = 0;
    VISIBILITY.hidden = false;
    globalThis.__otiHooks = { willStart: [], unmount: [] };
    // Every mount is a new pane. The previous case's pane is torn down by its
    // own unmount hook (asserted below); clearing here keeps one case's
    // listeners from answering the next one's events.
    for (const key of Object.keys(LISTENERS.document)) delete LISTENERS.document[key];
    for (const key of Object.keys(LISTENERS.window)) delete LISTENERS.window[key];
    const chat = new TurnstoneChat({ action: { params: {} } }, APP);
    chat.env = APP;
    chat.setup();
    chat.state.session = noSession
        ? null
        : {
              id: 77,
              state: closed ? "closed" : "idle",
              messages: [{ id: 1, role: "user", body: "hello" }],
          };
    return chat;
}

const failures = [];
let ran = 0;
async function step(name, fn) {
    ran += 1;
    try {
        await fn();
        console.log(`ok - ${name}`);
    } catch (error) {
        failures.push(`${name}: ${error.message}`);
        console.log(`FAIL - ${name}\n  ${error.message}`);
    }
}

// -- 1. the beat exists, at 60 s, on its own timer ------------------------

await step("visible: the 6s poll is armed and no heartbeat is", async () => {
    const chat = mount();
    chat.maybePoll();
    assert.deepEqual(pending(), [6000], `timers: ${JSON.stringify(pending())}`);
    assert.notEqual(chat.pollHandle, null, "the visible poll was not armed");
    assert.equal(chat.heartbeatHandle, null, "a beat was armed in a visible tab");
});

await step("hidden: a heartbeat is armed at 60s and the 2s poll is not", async () => {
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    assert.deepEqual(pending(), [60000], `timers: ${JSON.stringify(pending())}`);
    assert.equal(chat.pollHandle, null, "the visible poll was armed in a hidden tab");
    assert.notEqual(chat.heartbeatHandle, null, "no beat was armed in a hidden tab");
});

// -- 2. the beat is one read-only GET ------------------------------------

await step("a beat issues one read-only session/get and nothing else", async () => {
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    await fire();
    assert.equal(CALLS.length, 1, `called ${JSON.stringify(CALLS.map((call) => call.route))}`);
    assert.equal(CALLS[0].route, "/turnstone/session/get", "the beat is not the session read");
    assert.equal(CALLS[0].params.sync, true, "an unsynced read touches nothing on Turnstone");
    assert.equal(CALLS[0].params.session_id, 77);
    assert.deepEqual(pending(), [60000], "the beat did not re-arm for the next minute");
});

await step("a beat does not replace the session or the transcript", async () => {
    const chat = mount();
    const session = chat.state.session;
    const messages = session.messages;
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    await fire();
    assert.equal(chat.state.session, session, "the beat replaced state.session — the UI flashes");
    assert.equal(
        chat.state.session.messages,
        messages,
        "the beat replaced the transcript — the scroll effect fires from a hidden tab"
    );
});

// -- 3. coming back: the beat stops, the poll resumes --------------------

await step("visible again: the beat stops and a poll runs immediately", async () => {
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    assert.equal(pending().length, 1);
    VISIBILITY.hidden = false;
    // Coming back must refresh the view NOW rather than wait out an interval.
    CALLS.length = 0;
    dispatch("document", "visibilitychange");
    assert.equal(chat.heartbeatHandle, null, "the beat is still armed after coming back");
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
    assert.ok(
        CALLS.some((call) => call.route === "/turnstone/session/get"),
        "coming back did not refresh the conversation"
    );
    assert.deepEqual(pending(), [6000], `timers after return: ${JSON.stringify(pending())}`);
});

// -- 4. it is cleared when nothing is watching ---------------------------

await step("stopPolling clears the heartbeat too", async () => {
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    assert.equal(pending().length, 1);
    chat.stopPolling();
    assert.deepEqual(pending(), [], "a beat survived stopPolling — it outlives the conversation");
    assert.equal(chat.heartbeatHandle, null);
});

await step("pagehide stops the beat; a bfcache page keeps it", async () => {
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    dispatch("window", "pagehide", { persisted: true });
    assert.equal(
        pending().length,
        1,
        "a bfcached page lost the keepalive it needs when the user presses Back"
    );
    dispatch("window", "pagehide", { persisted: false });
    assert.deepEqual(pending(), [], "a closing tab kept a heartbeat");
});

await step("unmount stops the beat and the listeners", async () => {
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    for (const hook of globalThis.__otiHooks.unmount.splice(0)) {
        hook.call(chat);
    }
    assert.deepEqual(pending(), [], "a timer outlived the pane");
    assert.equal((LISTENERS.window.pagehide || []).length, 0, "the pagehide listener leaked");
    assert.equal(
        (LISTENERS.document.visibilitychange || []).length,
        0,
        "the visibilitychange listener leaked"
    );
});

await step("a beat mid-flight at teardown does not re-arm the dead pane", async () => {
    // The interleaving #6004 found, driven rather than hoped for: the beat's
    // GET is OUT and its response has not come back when the pane is torn
    // down. `heartbeat()` nulls `heartbeatHandle` at its ENTRY, so at that
    // moment there is no armed timer for `stopHeartbeat()` to clear — the
    // shipped `onWillUnmount` then cleared nothing, and the in-flight
    // `finally` re-armed a 60s beat on a component with no DOM. That beat's
    // own GET re-armed the next one: ~1 GET/min against a session nobody is
    // looking at, forever.
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    assert.deepEqual(pending(), [60000], "hiding the tab armed no beat to be mid-flight in");

    const gate = holdSessionGet();
    const beat = start();           // do NOT await: the beat is in flight
    await settle();
    assert.equal(gate.called, 1, "the beat's GET never went out — the case is not mid-flight");
    assert.deepEqual(
        pending(),
        [],
        "the fixture is not mid-flight: a timer is still armed, so `stopHeartbeat()` " +
            "would have something to clear and the race would not be exercised"
    );

    // Unmount WHILE the beat's GET is pending — a navigation away on a slow
    // network, which is the interleaving a real user produces and the shipped
    // suite never did.
    for (const hook of globalThis.__otiHooks.unmount.splice(0)) {
        hook.call(chat);
    }
    assert.deepEqual(pending(), [], "teardown armed a timer itself");

    // Now the response lands. This is the moment the old code re-armed.
    gate.release();
    await beat;
    assert.deepEqual(
        pending(),
        [],
        "the in-flight beat re-armed a torn-down pane — a GET a minute, forever " +
            "(decision 004: no heartbeat against a session nobody is looking at)"
    );
    assert.equal(chat.heartbeatHandle, null, "a beat handle survived teardown");

    // And the wire stays quiet: a re-armed beat would only show up here 60s
    // later, so drain every queued turn and assert nothing goes out.
    CALLS.length = 0;
    await settle();
    assert.deepEqual(
        CALLS.map((call) => call.route),
        [],
        "the dead pane issued a request — the timer outlived the component"
    );
});

await step("a tick mid-flight at teardown does not re-arm the poll either", async () => {
    // The same hole on the visible side: `tick()`'s own `finally` calls
    // `maybePoll()` after its sync lands, so a visible pane that unmounts while
    // its GET is in flight arms the 2s poll on a component that is gone. One
    // fact ("no timer may outlive the component"), two arming sites.
    const gate = holdSessionGet();
    const chat = mount();
    const tick = chat.tick();         // visible: the poll path, GET in flight
    await settle();
    assert.equal(gate.called, 1, "the tick's GET never went out");
    assert.deepEqual(pending(), [], "the fixture is not mid-flight: a timer is armed");

    for (const hook of globalThis.__otiHooks.unmount.splice(0)) {
        hook.call(chat);
    }
    gate.release();
    await tick;
    assert.deepEqual(
        pending(),
        [],
        "the in-flight tick re-armed the poll after teardown — the pane keeps reading forever"
    );
});

await step("a closed session gets no heartbeat", async () => {
    const chat = mount({ closed: true });
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    assert.deepEqual(pending(), [], "a beat was armed for a session nothing more will happen to");
    assert.equal(chat.heartbeatHandle, null);
});

await step("no open session: no heartbeat", async () => {
    const chat = mount({ noSession: true });
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    assert.deepEqual(pending(), [], "a beat was armed with nothing open");
});

// -- 5. the poll stays stopped while hidden ------------------------------

await step("a hidden tab never arms the 2s poll", async () => {
    const chat = mount();
    VISIBILITY.hidden = true;
    dispatch("document", "visibilitychange");
    chat.maybePoll();
    chat.maybePoll();
    chat.tick();
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(chat.pollHandle, null, "tick() armed the poll while hidden");
    assert.ok(
        !pending().some((ms) => ms < 60000),
        `a sub-60s timer was armed while hidden: ${JSON.stringify(pending())}`
    );
});

await step("a visible tab never arms a heartbeat", async () => {
    const chat = mount();
    chat.maybePoll();
    chat.maybePoll();
    assert.equal(chat.heartbeatHandle, null);
    assert.deepEqual(pending(), [6000]);
});

await step("mounting while hidden arms the beat and not the poll", async () => {
    // A pane opened in a background tab (a link opened behind the current page)
    // never sees a `visibilitychange`, so it has to read `document.hidden` at
    // setup rather than assume it is visible.
    VISIBILITY.hidden = true;
    timers = [];
    CALLS.length = 0;
    globalThis.__otiHooks = { willStart: [], unmount: [] };
    for (const key of Object.keys(LISTENERS.document)) delete LISTENERS.document[key];
    for (const key of Object.keys(LISTENERS.window)) delete LISTENERS.window[key];
    const chat = new TurnstoneChat({ action: { params: {} } }, APP);
    chat.env = APP;
    chat.setup();
    chat.state.session = { id: 91, state: "idle", messages: [] };
    assert.equal(chat.hidden, true, "the pane assumed it was visible");
    chat.maybePoll();
    assert.deepEqual(pending(), [60000], `timers: ${JSON.stringify(pending())}`);
    assert.equal(chat.pollHandle, null, "mounting in a background tab started the 2s poll");
});

if (failures.length) {
    console.error(failures.join("\n"));
    process.exit(1);
}
console.log(`ran ${ran} cases, 0 failed`);
"""


@tagged("post_install", "-at_install")
class TestKeepaliveDesign(TransactionCase):
    """The keepalive, run against the shipped component and asserted statically."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = shutil.which("node")
        cls.raw_js = _read(CHAT_JS)
        cls.js = _strip_comments(cls.raw_js)

    # -- the rule, driven ---------------------------------------------------

    def test_the_keepalive_holds_in_every_case_above(self):
        """Every case in the harness, as one Odoo test.

        One method rather than one per case: they all need the same node
        process (startup is the cost, not the cases), and the harness names the
        case that failed in its own output. What a reader sees in the Odoo log
        is the failing case's name and message.
        """
        self.assertTrue(
            self.node,
            "no `node` on PATH: this test drives the shipped JS as a real ES module "
            "(see the module docstring). It is part of the odoo:19 test image; if it "
            "is missing, the keepalive is untested.",
        )
        result = subprocess.run(
            [self.node, "--input-type=module", "-"],
            input=HARNESS,
            capture_output=True,
            text=True,
            timeout=180,
            env={
                "OTI_MODULE_ROOT": get_module_path("turnstone_integration"),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
            },
        )
        self.assertEqual(
            result.returncode,
            0,
            "the keepalive cases failed:\n%s\n%s" % (result.stdout, result.stderr),
        )
        # A run that collected no case would otherwise pass silently — the
        # failure mode of a harness that stopped registering them.
        self.assertIn(" cases, 0 failed", result.stdout)
        self.assertEqual(
            result.stdout.count("ok - "),
            15,
            "a case did not run:\n%s" % result.stdout,
        )

    # -- the shapes that would make it pass for the wrong reason ------------

    def test_the_beat_is_not_scheduled_onto_the_poll_handle(self):
        """The heartbeat has its own handle; sharing `pollHandle` is the bug back.

        `stopPolling()` runs on close, on teardown, on every action failure and
        from `maybePoll()`. A beat living on the same handle would be cleared by
        all fifteen of those — or worse, would clear the poll — and the
        keepalive would exist only until the first thing that stopped polling,
        which in a background tab is the moment the tab went hidden.
        """
        beat = _block_at(self.js, "startHeartbeat() {")
        self.assertIn("this.heartbeatHandle", beat, "the beat is not kept on its own handle")
        self.assertNotIn(
            "this.pollHandle",
            beat,
            "the beat is scheduled onto pollHandle — stopping the poll would stop the keepalive",
        )
        self.assertIn(
            "this.heartbeatInterval",
            beat,
            "the interval is hard-coded in the scheduler rather than in one field",
        )
        # And the interval itself: 60 s, which is what decision 004 asks for.
        # Read as a NUMBER rather than matched as an expression, so `60000`,
        # `60_000` and `60 * 1000` all pass and `6 * 1000` does not — the point is
        # the interval, not how it is spelled.
        match = re.search(r"this\.heartbeatInterval\s*=\s*([0-9_\s*]+);", self.js)
        self.assertTrue(match, "this.heartbeatInterval is not assigned to a literal")
        value = eval(match.group(1).replace("_", ""))  # noqa: S307 - digits and `*` only
        self.assertEqual(
            value,
            60000,
            "the heartbeat interval is %r ms, not 60s — decision 004: 60s, well inside "
            "the 120 min idle window and any plausible proxy timeout" % (value,),
        )
        self.assertGreaterEqual(
            value,
            30000,
            "a beat faster than 30s is a resumed poll by another name",
        )

    def test_stopping_the_poll_stops_the_keepalive(self):
        """`stopPolling()` is the one "nothing is watching" — both timers.

        Fifteen call sites already mean exactly that (close, teardown, a failed
        action, `maybePoll`'s own restart). A second, separate stop that they do
        not call is how a keepalive ends up running against a closed session.
        """
        stop = _block_at(self.js, "stopPolling() {")
        self.assertIn("this.clearPollHandle()", stop)
        self.assertIn(
            "this.stopHeartbeat()",
            stop,
            "stopPolling() no longer stops the keepalive — a beat can outlive its pane",
        )

    def test_the_beat_leaves_the_transcript_alone(self):
        """No `state.session = …` in `heartbeat()`: the scroll effect's gotcha.

        The auto-scroll keys off `threadMessages` and `state.session.state`, so
        a beat that applies its full detail can yank a background tab to the
        bottom of the conversation. Asserted on the shipped body, because this is
        the kind of "helpful" edit a later reader makes without knowing why it
        was written this way.
        """
        body = _block_at(self.js, "async heartbeat() {")
        self.assertIn("/turnstone/session/get", body)
        self.assertIn("sync: true", body, "an unsynced read keeps nothing alive on the wire")
        self.assertNotIn(
            "this.state.session = ",
            body,
            "the beat replaces the session — this is decision 004's auto-scroll gotcha",
        )
        self.assertNotIn("loadChildren()", body, "the beat re-renders subagents nobody is looking at")
        self.assertNotIn("rememberSession()", body, "the beat writes localStorage every minute")

    def test_the_beat_is_read_only(self):
        """It may only GET. Sending, cancelling or approving spends tokens.

        Decision 004 is explicit that a background tab costs "one cheap read a
        minute and no tokens — nothing is sent to the model". A POST from the
        beat would be a message, a stop, or an approval the user never made.
        """
        body = _block_at(self.js, "async heartbeat() {")
        routes = re.findall(r'rpc\(\s*"([^"]+)"', body)
        self.assertEqual(
            routes,
            ["/turnstone/session/get"],
            "the heartbeat calls more than the one read: %r" % (routes,),
        )
        self.assertNotIn('"POST"', body)
        for verb in ("send", "cancel", "approve", "retry", "rewind", "continue"):
            self.assertNotIn(
                "/turnstone/session/%s" % verb,
                body,
                "the keepalive may not call %s — it spends tokens or acts for the user" % verb,
            )

    def test_the_visibility_change_swaps_the_poll_for_the_beat(self):
        """Hidden stops the poll and starts the beat; visible does the reverse.

        The shipped defect was the first half without the second: `stopPolling()`
        and nothing else, so the workstream was never touched while hidden and
        the next read answered 404.
        """
        handler = _block_at(self.js, "this.onVisibility = () => {")
        hidden_branch, _, visible_branch = handler.partition("} else {")
        self.assertIn("this.startHeartbeat()", hidden_branch, "hiding the tab starts no beat")
        self.assertIn("this.stopPolling()", hidden_branch, "the poll keeps running while hidden")
        self.assertIn("this.stopHeartbeat()", visible_branch, "coming back leaves the beat running")
        self.assertIn("this.tick()", visible_branch, "coming back must refresh at once")

    def test_a_closing_tab_stops_the_beat(self):
        """`pagehide` is the teardown signal `onWillUnmount` does not always get.

        A tab closed with the pane still mounted fires `pagehide` and nothing
        else. The bfcache case is the exception the code must keep: a page
        restored from the back/forward cache resumes its timers, so stopping the
        beat there would leave nothing to re-arm it.
        """
        self.assertIn(
            'browser.addEventListener("pagehide", this.onPageHide)',
            self.js,
            "pagehide is not bound through Odoo's browser seam",
        )
        handler = _block_at(self.js, "this.onPageHide = (event) => {")
        self.assertIn("event.persisted", handler, "a bfcached page is not told apart")
        self.assertIn("this.stopHeartbeat()", handler)
        unmount = _block_at(self.js, "onWillUnmount(() => {")
        self.assertIn("this.stopHeartbeat()", unmount, "teardown leaves the beat armed")
        self.assertIn(
            'browser.removeEventListener("pagehide", this.onPageHide)',
            unmount,
            "the pagehide listener leaks past the pane",
        )
