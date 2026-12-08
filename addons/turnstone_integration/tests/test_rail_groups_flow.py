"""Creating a group, filing a chat into it, and finding it afterwards — once, end to end.

WHY THIS FILE EXISTS

The rail's group flow shipped once and did not work, and every test that existed
at the time was green. Two separate defects were behind it, and each was
invisible to the tests that were supposed to cover it:

1. **The precedence (OTI-5955).** `railSectionOf` checked Recents *first*, and
   `railRecents` puts the currently-open session at the head of the ring. So a
   reader created a folder, filed a chat into it, opened that chat to check it —
   and Recents claimed it at the top of the list, the folder drew no header at
   all (an empty section is not rendered), and the whole thing read as "your
   group did not save". `tests/test_session_rail_folding.py` does cover the
   classification, but with a hand-built fixture: it never went through a route,
   through `syncRailGroups`, or through the ring being written by the act of
   opening a conversation.
2. **The empty folder (OTI-5956).** `railVisibleGroups` dropped every section
   with zero rows, so a folder nothing was filed into yet was not drawn — the
   reader's own folder, which they had just named, invisible.

Each of those had a unit test. What nothing had was the **path**: create →
file → draw → open → still filed. That path crosses four modules (`main.py`'s
routes, `turnstone_rail.js`'s handlers, `turnstone_chat.js`'s open, and
`turnstone_local_state.js`'s ring), and a defect at any joint is invisible to a
test that only drives one of them. So this file drives all four, in order.

how: the routes are REAL, and so is the module
---------------------------------------------

`:class:`TestRailGroupsFlow` is an `HttpCase`: the Odoo test HTTP server is up
with the record rules live, and the caller is authenticated as a real Turnstone
User. The steps are then performed by the **shipped handlers**:

* create — ``commitNewGroup()`` from ``turnstone_rail.js``, which calls
  ``/turnstone/session/groups`` and adopts the answer into ``rail.groups``;
* file — ``fileInGroup()`` from the same module, which calls
  ``/turnstone/session/group``, and the row the route answers with is what the
  rail is then drawn from;
* open — ``openSession()`` from ``turnstone_chat.js``: ``/turnstone/session/get``
  and then ``rememberSession()``, which writes the ring through the shipped
  ``rememberOpenSession()``. Opening a conversation is the only thing that puts
  it at the head of Recents, and this is the call that does it;
* a poll — ``refreshSidebar()`` from ``turnstone_chat.js``, which is the 2s tick:
  ``/turnstone/bootstrap``, then ``syncRailGroups()``.

The component code runs in ``node`` (as in ``test_session_rail_folding.py``):
only the module *import specifiers* are replaced — Owl's hooks, ``rpc``, ``_t``,
``user``, ``browser`` and the two shims for services the chat uses — and the
rpc stub posts to the real server with the real session cookie. The files under
test are the shipped ones, read from the addon path Odoo resolved, so a checkout
this run was not meant to test cannot be the thing under test.

the rail is read the way the template reads it
----------------------------------------------

`railVisibleGroups` is what the template iterates; each section's `label` is its
name, `rows` are its rows, and the empty-folder hint's guard is read **out of the
shipped template** and evaluated with the component as `this` (the same trick
`test_session_rail_folding.py` uses). So "the group appears by its name with
that chat under it" is asserted against what the product draws, not a
reconstruction of it.

what this file does NOT prove
-----------------------------

A browser. `node` drives the methods; it does not render `<div>`s. The pixels for
this flow are checked by hand in a browser and the screenshot goes on the
ticket; what is asserted here is the state those pixels are drawn from.

THE MUTATION CHECK IS PART OF THE CONTRACT

``TestRailGroupsFlow.test_the_whole_flow`` is only worth its runtime if it can
fail. ``scripts/test-odoo.sh`` was run against a copy of ``turnstone_rail.js``
with ``railSectionOf``'s order reverted to Recents-first, and the case fails at
step 5 (the filed conversation moves to Recents the moment it is opened). The
details are in ``ui/rail-section-precedence.md``; do not reorder that function
without re-running it.
"""

import os
import re
import shutil
import subprocess
import tempfile
from unittest.mock import patch

from odoo.modules.module import get_module_path
from odoo.tests import HttpCase, new_test_user, tagged
from odoo.tests.common import TEST_CURSOR_COOKIE_NAME

RAIL_JS = "static/src/js/turnstone_rail.js"
CHAT_JS = "static/src/js/turnstone_chat.js"
LOCAL_STATE_JS = "static/src/js/turnstone_local_state.js"
MARKDOWN_JS = "static/src/js/markdown.js"
CHAT_XML = "static/src/xml/turnstone_chat.xml"

#: Distinct from every other suite in this module, so a shared database cannot
#: surprise this one with a unique-constraint collision on a login.
FLOW_USER = "rail-groups-flow"

#: The folder's name, asserted character for character: the flow's whole point
#: is that a folder appears in the rail *by the name the reader gave it*.
GROUP_NAME = "Patch window"

#: The rail's OWL imports are stubbed (see the harness); this is the one the
#: component skeleton below has to match, asserted in `_run` so a change to the
#: import list is a red test rather than a silent mismatch.
HARNESS = r"""
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";

const root = process.env.OTI_MODULE_ROOT;
if (!root) {
    throw new Error("OTI_MODULE_ROOT is not set: the harness must be pointed at the addon");
}
const read = (relative) => readFileSync(path.join(root, ...relative.split("/")), "utf8");

const RAIL_SOURCE = read("static/src/js/turnstone_rail.js");
const CHAT_SOURCE = read("static/src/js/turnstone_chat.js");
const LOCAL_SOURCE = read("static/src/js/turnstone_local_state.js");
const MARKDOWN_SOURCE = read("static/src/js/markdown.js");
const XML = read("static/src/xml/turnstone_chat.xml");

// -- what the real server is, and who the caller is ------------------------
//
// Handed in by the Odoo test, which authenticated the browser. The session
// cookie is the browser's own: the calls below are the calls the client makes,
// against the dispatcher the client talks to, with the record rules live.

const BASE_URL = process.env.OTI_FLOW_BASE_URL;
const SESSION_SID = process.env.OTI_FLOW_SESSION_SID;
//: The cookie that lets a request open a cursor while a test is running.
const TEST_COOKIE = `${process.env.OTI_FLOW_COOKIE_NAME}=${process.env.OTI_FLOW_COOKIE_KEY}`;
const UID = Number(process.env.OTI_FLOW_UID);
const SESSION_ID = Number(process.env.OTI_FLOW_SESSION_ID);
//: The caller's other conversation: nothing but recent, the control step 5 reads.
const OTHER_ID = Number(process.env.OTI_FLOW_OTHER_SESSION_ID);
if (!BASE_URL || !SESSION_SID || !UID || !SESSION_ID || !OTHER_ID) {
    throw new Error("the flow harness was not given a base URL, a session and a caller");
}

/** `/turnstone/…` as JSON-RPC, exactly as `rpc()` from the web client sends it. */
async function post(route, params) {
    const response = await fetch(BASE_URL + route, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            Cookie: `session_id=${SESSION_SID}; ${TEST_COOKIE}`,
        },
        body: JSON.stringify({ jsonrpc: "2.0", method: "call", id: 1, params: params || {} }),
    });
    assert.equal(response.status, 200, `${route} answered HTTP ${response.status}`);
    const payload = await response.json();
    if (payload.error) {
        const detail = payload.error.data && payload.error.data.message;
        throw new Error(`${route} refused: ${detail || payload.error.message}`);
    }
    return payload.result;
}

const ROUTES = [];
globalThis.__otiRpc = async (route, params) => {
    ROUTES.push(route);
    return post(route, params);
};

// -- the module's imports, replaced with stand-ins -------------------------
//
// Same technique as `test_session_rail_folding.py`: the shipped source is
// imported as a real ES module and only its import specifiers are swapped. The
// rpc stub above is what makes the *shipped handlers* call the *real routes*.

globalThis.__otiStorage = null; // assigned below, before either module loads
globalThis.__otiHooks = { willStart: [], unmount: [] };

//: What the module bound to the window, through `browser.addEventListener`.
//: `setup()` binds `pagehide` (the back/forward-cache teardown) and
//: `onWillUnmount` unbinds it; nothing in the flow dispatches one, but the seam
//: has to exist or `setup()` throws before step 1 ever runs.
const WINDOW_LISTENERS = {};
globalThis.__otiWindowListeners = {
    add(name, fn) {
        (WINDOW_LISTENERS[name] ||= []).push(fn);
    },
    remove(name, fn) {
        WINDOW_LISTENERS[name] = (WINDOW_LISTENERS[name] || []).filter((f) => f !== fn);
    },
};

const STUBS = {
    "@odoo/owl": `
        // Owl's \`useState\` is identity here for the same reason the folding
        // harness does it: the object the mixin builds in \`setup()\` has to be
        // the object every later assertion reads, and it has to survive a poll.
        export const useState = (value) => value;
        // The lifecycle hooks run in Node, on purpose: \`onWillStart\` is where
        // the chat loads bootstrap and reopens the remembered conversation, and
        // that is the real mount path this flow starts from.
        export const onWillStart = (fn) => globalThis.__otiHooks.willStart.push(fn);
        export const onWillUnmount = (fn) => globalThis.__otiHooks.unmount.push(fn);
        export const useEffect = (fn) => { globalThis.__otiHooks.effect = fn; };
        export const useRef = (name) => ({ el: null, name });
        export const Component = class Component {
            constructor(props) { this.props = props || {}; }
            // \`RailMixin.setup()\` calls \`super.setup()\`, which in Owl is where
            // the framework collects the hooks registered above. Here there is
            // nothing to collect, so it is the empty method Owl's is.
            setup() {}
        };
        export const markup = (value) => value;
    `,
    "@web/core/registry": `
        // The client's action registry: the real one is a browser catalog. Only
        // the chat registers, and registering is not part of the flow.
        export const registry = { category: () => ({ add: () => {} }) };
    `,
    "@web/core/network/rpc": `export const rpc = (route, params) => globalThis.__otiRpc(route, params);`,
    "@web/core/utils/hooks": `
        // The two services the chat reaches for. Neither is exercised by the
        // flow; a call to one is a failure rather than a silent no-op, because
        // it would mean the flow took a path this test does not cover.
        export const useService = (name) => ({
            ref() { throw new Error("the flow does not use the " + name + " service"); },
            doAction() { throw new Error("the flow does not use the " + name + " service"); },
        });
    `,
    "@web/core/registry": `
        // The client's action registry: the real one is a browser catalog. Only
        // the chat registers, and registering is not part of the flow.
        export const registry = { category: () => ({ add: () => {} }) };
    `,
    "@web/core/l10n/translation": `
        export const _t = (message, vars) =>
            String(message).replace(/%\\((\\w+)\\)s/g, (whole, key) =>
                vars && key in vars ? vars[key] : whole
            );
    `,
    "@web/core/user": `export const user = { userId: globalThis.__otiUid };`,
    "@web/core/browser/browser": `
        // The real object is Odoo's window seam: every window method bound, so a
        // component that binds a window listener can be driven without a window.
        // This is the smallest version of that — localStorage, and
        // add/removeEventListener wired to the harness's own listener table, the
        // same shape \`test_keepalive_design.py\` uses.
        export const browser = {
            localStorage: globalThis.__otiStorage,
            addEventListener: (name, fn) => globalThis.__otiWindowListeners.add(name, fn),
            removeEventListener: (name, fn) => globalThis.__otiWindowListeners.remove(name, fn),
        };
    `,
};

const dataUrl = (source) =>
    "data:text/javascript;base64," + Buffer.from(source, "utf8").toString("base64");

/** Load `source`, with each of `replacements` swapped in wherever it is imported.
 *
 * A replacement is for a **specifier the module really imports**, so finding
 * zero of it is a failure: it means the module's imports changed and the stub
 * list is stale. */
function stub(source, replacements) {
    let out = source;
    for (const [specifier, replacement] of Object.entries(replacements)) {
        const quoted = `"${specifier}"`;
        const occurrences = out.split(quoted).length - 1;
        assert.equal(
            occurrences,
            1,
            `\`${specifier}\` is imported ${occurrences} times; the harness replaces it once — ` +
                "update the stub list if the module's imports changed"
        );
        out = out.replace(quoted, `"${dataUrl(replacement)}"`);
    }
    assert.ok(
        !/from\s+"@(odoo|web|turnstone_integration)\//.test(out),
        "an import was left unstubbed"
    );
    return out;
}

// -- a localStorage good enough for the shape the modules use --------------

let data = new Map();
globalThis.__otiUid = UID;
// The chat binds one document listener on setup (the visibility change that
// pauses polling in a background tab). Nothing in the flow depends on it, and a
// browser is not present, so it is a no-op — not a fake that pretends.
globalThis.document = {
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
};
globalThis.__otiStorage = {
    getItem(key) { return data.has(key) ? data.get(key) : null; },
    setItem(key, value) { data.set(key, String(value)); },
    removeItem(key) { data.delete(key); },
};

// Every module is stubbed ONCE and referred to by its data URL everywhere it is
// imported. The module cache is keyed on that URL, so the rail the chat imports
// is the rail this file drives — one `RailMixin`, one `useState`.
const LOCAL_URL = dataUrl(LOCAL_SOURCE);
const OWL_URL = dataUrl(STUBS["@odoo/owl"]);
const MARKDOWN_URL = dataUrl(
    stub(MARKDOWN_SOURCE, { "@odoo/owl": STUBS["@odoo/owl"] })
);
const RAIL_URL = dataUrl(
    stub(RAIL_SOURCE, {
        "@odoo/owl": STUBS["@odoo/owl"],
        "@web/core/network/rpc": STUBS["@web/core/network/rpc"],
        "@web/core/l10n/translation": STUBS["@web/core/l10n/translation"],
        "@web/core/user": STUBS["@web/core/user"],
        "@web/core/browser/browser": STUBS["@web/core/browser/browser"],
        "@turnstone_integration/js/turnstone_local_state": `export * from "${LOCAL_URL}";`,
    })
);

const rail = await import(RAIL_URL);
const chatModule = await import(
    dataUrl(
        stub(CHAT_SOURCE, {
            "@odoo/owl": STUBS["@odoo/owl"],
            "@web/core/registry": STUBS["@web/core/registry"],
            "@web/core/network/rpc": STUBS["@web/core/network/rpc"],
            "@web/core/utils/hooks": STUBS["@web/core/utils/hooks"],
            "@web/core/l10n/translation": STUBS["@web/core/l10n/translation"],
            "@web/core/user": STUBS["@web/core/user"],
            "@web/core/browser/browser": STUBS["@web/core/browser/browser"],
            // The real specifiers are quoted with their closing quote in the
            // source, so the replacement closes the quote too.
            "@turnstone_integration/js/markdown": `export { renderMarkdown } from "${MARKDOWN_URL}";`,
            "@turnstone_integration/js/turnstone_rail": `export { RailMixin, glyphInitial } from "${RAIL_URL}";`,
            "@turnstone_integration/js/turnstone_local_state": `export * from "${LOCAL_URL}";`,
        })
    )
);
assert.equal(typeof rail.RailMixin, "function", "the rail module no longer exports RailMixin");
assert.equal(
    typeof chatModule.TurnstoneChat,
    "function",
    "the chat module no longer exports TurnstoneChat"
);

// -- the empty folder's hint, read out of the template ---------------------
//
// The hint is what an unfiled folder has to say for itself (OTI-5956). Its guard
// is read from the shipped template, not retyped: "the group remains visible,
// now empty, with its hint text" is a claim about what the product draws.

function hintGuardExpression(xml) {
    const at = xml.indexOf("o_ts_rail_group_none");
    assert.ok(at > 0, "the empty folder's own line is gone from the template");
    const openAt = xml.lastIndexOf('<div t-if="', at);
    assert.ok(openAt >= 0, "the empty folder's line is not guarded");
    const start = openAt + '<div t-if="'.length;
    return xml.slice(start, xml.indexOf('"', start));
}

const HINT_GUARD = hintGuardExpression(XML);

/** The row list's fold guard, so a folded section is checked against the template. */
function rowGuardExpression(xml) {
    const rowsAt = xml.indexOf('t-foreach="group.rows"');
    assert.ok(rowsAt > 0, "the template no longer iterates `group.rows`");
    const openAt = xml.lastIndexOf('<t t-if="', rowsAt);
    assert.ok(openAt >= 0, "the row list is not inside an `<t t-if>`");
    const start = openAt + '<t t-if="'.length;
    return xml.slice(start, xml.indexOf('"', start));
}

const ROW_GUARD = rowGuardExpression(XML);

const toJs = (expression) =>
    expression.replace(/\band\b/g, "&&").replace(/\bor\b/g, "||").replace(/\bnot\b/g, "!");
const evaluate = (expression, component, group) =>
    new Function("group", `return (${toJs(expression)});`).call(component, group);

const hintDrawn = (component, group) =>
    !!evaluate(HINT_GUARD, component, group) && !component.railGroupCollapsed(group);
const rowsDrawn = (component, group) =>
    evaluate(ROW_GUARD, component, group) ? group.rows : [];

// -- the component ---------------------------------------------------------
//
// The shipped `TurnstoneChat`, constructed with the props the action gives it.
// Every step below calls one of its methods — the same methods the template's
// handlers call — so the flow crosses the shipped code at every joint.

const APP = {
    show() {},
    async waitForIdle() {},
};

function mountChat() {
    const chat = new chatModule.TurnstoneChat({ action: { params: {} } }, APP);
    chat.env = APP;
    chat.setup();
    return chat;
}

/** Run the lifecycle hooks the framework would run on mount. */
async function willStart(chat) {
    for (const hook of globalThis.__otiHooks.willStart.splice(0)) {
        await hook.call(chat);
    }
}

const sectionOf = (groups, key, { computed = false } = {}) => {
    const group = groups.find((candidate) => candidate.key === key);
    assert.ok(
        group,
        `no ${computed ? "computed" : "drawn"} section \`${key}\`; the rail has ${JSON.stringify(
            groups.map((g) => g.key)
        )}`
    );
    return group;
};

/** A section the template draws (`railVisibleGroups`). */
const section = (component, key) => sectionOf(component.railVisibleGroups, key);

/** A section the rail computed (`railGroups`) whether or not it is drawn. */
const computedSection = (component, key) =>
    sectionOf(component.railGroups, key, { computed: true });

/** The one section a row is drawn in. Exactly one: a duplicate row is two handles on one chat. */
function sectionOfRow(component, id) {
    const holders = component.railVisibleGroups.filter((group) =>
        group.rows.some((candidate) => candidate.id === id)
    );
    assert.equal(
        holders.length,
        1,
        `session ${id} is drawn in ${holders.length} sections (${holders
            .map((g) => g.key)
            .join(", ") || "none"}) — a session is drawn in exactly one`
    );
    return holders[0].key;
}

// -- the flow, in seven steps, in one run ----------------------------------

const STEPS = [];

async function step(name, fn) {
    try {
        await fn();
        STEPS.push(name);
        console.log(`ok - ${name}`);
    } catch (error) {
        console.error(`FAIL: ${name}\n${error && error.stack ? error.stack : error}`);
        console.log(`ran ${STEPS.length} of 7 steps`);
        process.exit(1);
    }
}

// The browser this reader comes back to: it has opened the control
// conversation before (that is what makes it a Recents row and nothing else),
// and it is not standing on any conversation yet. Seeded through the shipped
// writer, so the stored shape is the product's own.
const localState = await import(LOCAL_URL);
localState.rememberOpenSession(
    UID,
    globalThis.__otiStorage,
    { sessionId: OTHER_ID, agentName: "Kafka Ops" },
    new Date(Date.now() - 60 * 60 * 1000)
);
assert.equal(
    localState.readRecents(UID, globalThis.__otiStorage)[0].sessionId,
    OTHER_ID,
    "the seeded ring did not take — the control conversation would not be recent"
);

// Mount. The chat's mount path reopens whatever this browser remembered, so
// the control conversation is the one on screen — a real reader landing in the
// chat, not an empty shell.
const chat = mountChat();
// Timer housekeeping, not part of the flow: this case runs no poll on a clock,
// it calls `refreshSidebar()` itself so a poll is a step and not a race.
chat.maybePoll = () => {};
chat.stopPolling = () => {};

await willStart(chat);
assert.ok(chat.state.sessions.length > 0, "bootstrap did not list the fixture's conversation");
assert.equal(
    chat.state.session?.id,
    OTHER_ID,
    "the chat did not reopen the remembered conversation — the mount path is not the real one"
);

// The fixture's two conversations: `OTI_FLOW_SESSION_ID` is the one the flow
// files and opens, `OTI_FLOW_OTHER_SESSION_ID` carries no claim at all and is
// what makes Recents a section this rail can actually draw.
const rows = new Map(chat.state.sessions.map((session) => [session.id, session]));
assert.ok(rows.has(SESSION_ID), "bootstrap does not list the conversation the flow files");
assert.ok(rows.has(OTHER_ID), "bootstrap does not list the control conversation");

// The control, asserted before anything changes: it is a Recents row *now*, so
// "it is in Recents" is a claim this rail can make. Without this, step 5's
// "the filed conversation is not in Recents" would pass on a rail that could
// never put anything there.
assert.ok(
    chat.railRecents.includes(OTHER_ID),
    "the control conversation is not in the ring; Recents could not draw it either"
);

await step("1. a group is created through /turnstone/session/groups", async () => {
    assert.deepEqual(chat.rail.groups, [], "the caller already had groups — this is not a fresh flow");
    await chat.commitNewGroup(`  ${process.env.OTI_FLOW_GROUP_NAME}  `);
    assert.deepEqual(
        chat.rail.groups.map((group) => group.name),
        [process.env.OTI_FLOW_GROUP_NAME],
        "the created group was not adopted from the route's answer"
    );
    assert.ok(
        ROUTES.includes("/turnstone/session/groups"),
        `the group was not created through the real route; calls were ${ROUTES.join(", ")}`
    );
    const group = chat.rail.groups[0];
    // The name is trimmed by `commitNewGroup`, so the spaces sent above are gone.
    assert.equal(group.name, group.name.trim());
    globalThis.__group = group;

    // ...and the rail draws it, empty, by that name: OTI-5956's rule.
    const drawn = section(chat, `group:${group.id}`);
    assert.equal(drawn.label, group.name, "the rail drew a header that is not the group's name");
    assert.deepEqual(drawn.rows, [], "a group nothing is filed into claims rows");
    assert.equal(drawn.mine, true, "the group is not marked as the caller's own");
});

await step("2. a conversation is filed into it through /turnstone/session/group", async () => {
    const group = globalThis.__group;
    const before = ROUTES.length;
    // The reader's path: open the row's sheet, then click the folder's button.
    // The row is found by id, not by position: the listing's order is the
    // server's (newest activity first), and the sheet is opened on a row.
    chat.openRowSheet(rows.get(SESSION_ID));
    assert.equal(chat.sheetRow.id, SESSION_ID, "the sheet is not open on the fixture's conversation");
    await chat.fileInGroup(group);
    const filed = ROUTES.slice(before);
    assert.deepEqual(
        filed,
        ["/turnstone/session/group"],
        `filing went through ${filed.join(", ")}, not the filing route`
    );
    const row = chat.state.sessions.find((session) => session.id === SESSION_ID);
    assert.equal(row.group_id, group.id, "the route's answer did not carry the filing");
});

await step("3. the group is in the rail BY ITS NAME, with that conversation under it", async () => {
    const group = globalThis.__group;
    const drawn = section(chat, `group:${group.id}`);

    assert.equal(
        drawn.label,
        process.env.OTI_FLOW_GROUP_NAME,
        "the section's label is not the name the reader gave the group"
    );
    assert.deepEqual(
        drawn.rows.map((row) => row.id),
        [SESSION_ID],
        "the filed conversation is not under the group"
    );
    assert.equal(
        rowsDrawn(chat, drawn).length,
        1,
        "the section exists but the template would draw no rows for it"
    );
    assert.equal(sectionOfRow(chat, SESSION_ID), `group:${group.id}`);
    // Nobody has opened it, so Recents is not in the picture yet — and the rail
    // is not the empty state.
    assert.equal(chat.railEmpty, false, "a rail drawing a folder claims to be empty");
});

await step(
    "4. opening the conversation puts it at the head of Recents",
    async () => {
        // The reader clicks the row: `openRailRow` → `pickSession` →
        // `openSession` → `/turnstone/session/get` → `rememberSession()`.
        await chat.openRailRow(chat.state.sessions.find((session) => session.id === SESSION_ID));
        assert.equal(chat.state.session.id, SESSION_ID, "the conversation did not open");

        const ring = globalThis.__otiStorage.getItem(`turnstone_integration.chat.v1.uid:${UID}`);
        assert.ok(ring, "opening the conversation wrote nothing to this browser");
        const stored = JSON.parse(ring);
        assert.equal(stored.session_id, SESSION_ID);
        assert.equal(
            stored.recents[0].session_id,
            SESSION_ID,
            "the opened conversation is not at the head of the ring"
        );
        assert.ok(
            stored.recents.map((entry) => entry.session_id).includes(OTHER_ID),
            "opening one conversation dropped the other out of this browser's ring"
        );
        assert.equal(
            chat.rail.recents[0].sessionId,
            SESSION_ID,
            "the rail's Recents does not lead with the open session"
        );
    }
);

await step(
    "5. it is STILL under its group, not under Recents — the step that was broken",
    async () => {
        const group = globalThis.__group;
        // A poll first: this is what a reader who comes back later sees.
        await chat.refreshSidebar();

        assert.equal(
            sectionOfRow(chat, SESSION_ID),
            `group:${group.id}`,
            "opening a filed conversation moved it to Recents (OTI-5955 regressed)"
        );
        const drawn = section(chat, `group:${group.id}`);
        assert.equal(drawn.label, process.env.OTI_FLOW_GROUP_NAME);
        assert.deepEqual(drawn.rows.map((row) => row.id), [SESSION_ID]);
        // The control that makes the assertion mean something: Recents holds a
        // conversation that carries no other claim (the fixture's second chat)
        // and the filed, opened one is not with it. The section itself is not
        // drawn — every row in the ring is filed, so it has none, and a
        // derived section with no rows draws no header (OTI-5932) — but the
        // *computed* section is there with the other chat in it, which is what
        // proves the filed conversation was not silently left in Recents.
        // The control: a conversation with no claim of its own is still a
        // Recents row. With the filed chat in its folder, that control row is
        // the whole section, so the section is drawn — and the filed chat is
        // not in it.
        assert.equal(
            sectionOfRow(chat, OTHER_ID),
            "recents",
            "a conversation with no claim of its own is not in Recents — the section is not being drawn"
        );
        assert.ok(
            !computedSection(chat, "recents").rows.some((row) => row.id === SESSION_ID),
            "the filed conversation is in Recents as well"
        );
    }
);

await step(
    "6. unfiling it keeps the group visible, now empty, with its hint text",
    async () => {
        const group = globalThis.__group;
        chat.openRowSheet(chat.state.sessions.find((session) => session.id === SESSION_ID));
        await chat.railAction("group", { session_id: SESSION_ID, group_id: null });

        const row = chat.state.sessions.find((session) => session.id === SESSION_ID);
        assert.ok(!row.group_id, "the route did not record the unfiling");

        // The conversation is recent, and nothing else claims it: Recents is
        // where an unfiled, opened chat belongs.
        assert.equal(
            sectionOfRow(chat, SESSION_ID),
            "recents",
            "an unfiled but opened conversation should be back in Recents"
        );

        const drawn = section(chat, `group:${group.id}`);
        assert.deepEqual(drawn.rows, [], "the emptied group still claims a row");
        assert.equal(drawn.label, process.env.OTI_FLOW_GROUP_NAME, "the empty group lost its name");
        assert.equal(
            hintDrawn(chat, drawn),
            true,
            "an opened, empty group draws nothing under its header — the dead end OTI-5956 fixed"
        );
        assert.equal(chat.railEmpty, false, "the empty state is drawn over a folder's header");
    }
);

await step("7. collapsing the empty group survives a poll", async () => {
    const group = globalThis.__group;
    chat.toggleRailGroup(`group:${group.id}`);
    assert.equal(
        chat.railGroupCollapsed(section(chat, `group:${group.id}`)),
        true,
        "the click did not collapse the empty group"
    );

    // The 2s poll, twice: `/turnstone/bootstrap` → `syncRailGroups`, and the
    // fold lives in `rail`, which the poll must not touch.
    for (const tick of [1, 2]) {
        await chat.refreshSidebar();
        const drawn = section(chat, `group:${group.id}`);
        assert.equal(
            chat.railGroupCollapsed(drawn),
            true,
            `the empty group re-opened on poll ${tick}`
        );
        assert.deepEqual(rowsDrawn(chat, drawn), [], "a folded section still draws rows");
        assert.equal(drawn.rows.length, 0);
        assert.equal(
            hintDrawn(chat, drawn),
            false,
            "a folded empty group still draws the hint that explains it"
        );
        assert.equal(drawn.label, process.env.OTI_FLOW_GROUP_NAME, "the group lost its name on the poll");
    }
});

console.log(`ran 7 of 7 steps`);
"""


@tagged("post_install", "-at_install")
class TestRailGroupsFlow(HttpCase):
    """Create → file → draw → open → still filed → unfile → collapse, in one run."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(
            cls.env,
            login=FLOW_USER,
            name="Rail Groups Flow",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        #: The conversation the flow files. A draft on purpose: the flow is about
        #: where the rail draws a row, and a draft is a row like any other — no
        #: mock transcript is needed for it, and reaching the mock would make a
        #: rail test depend on a second server's state.
        connection = cls.env["turnstone.connection"].create({
            "name": "Rail flow connection",
            "base_url": "http://mock-turnstone:8099",
            "api_token": "rail-flow-token",
            "is_default": True,
        })
        cls.flow_record = cls.env["turnstone.session"].sudo().create({
            "name": "A conversation to file",
            "connection_id": connection.id,
            "user_id": cls.user.id,
            "kind": "interactive",
        })
        #: The focus of the flow, and the control beside it: this one carries
        #: no claim (no pin, no star, no folder), so it is a Recents row — the
        #: section step 5 has to see something in before "the filed chat is not
        #: in it" says anything.
        cls.control_record = cls.env["turnstone.session"].sudo().create({
            "name": "A conversation with nothing filed",
            "connection_id": connection.id,
            "user_id": cls.user.id,
            "kind": "interactive",
        })

    def _run_flow(self, module_root=None):
        """The seven steps, against the addon `module_root` (the shipped one by default)."""
        node = shutil.which("node")
        self.assertTrue(
            node,
            "no `node` on PATH: this test drives the shipped rail and chat as real ES "
            "modules. It is part of the odoo:19 test image.",
        )
        module_root = module_root or get_module_path("turnstone_integration")
        self.assertTrue(module_root, "turnstone_integration is not on the addons path")

        # Sign in as the fixture's user on the test HTTP server, then hand the
        # browser's own session cookie to `node`: the calls it makes are the
        # client's calls, with the record rules live.
        self.authenticate(FLOW_USER, FLOW_USER)
        self.assertTrue(self.session.sid, "the authenticated session has no id")

        # The fixture's rows have to be on the database before another thread can
        # read them: `node` calls the server over a socket, and the server runs
        # the request in its own thread.
        self.env.flush_all()

        # `allow_requests()` is what lets a request open a test cursor at all,
        # and it hands out the cookie that says so (`HttpCase.url_open` does
        # the same for its own opener). `node` is a separate browser here, so it
        # carries the cookie itself instead of sharing the opener's.
        # `allow_requests()` yields nothing; it sets `http_request_key` on the
        # case, and that is the key a request must present.
        with self.allow_requests():
            key = self.http_request_key
            self.assertTrue(key, "allow_requests() set no request key")
            return subprocess.run(
                [node, "--input-type=module", "-"],
                input=HARNESS,
                capture_output=True,
                text=True,
                timeout=240,
                env={
                    "OTI_MODULE_ROOT": module_root,
                    "OTI_FLOW_BASE_URL": self.base_url(),
                    "OTI_FLOW_SESSION_SID": self.session.sid,
                    "OTI_FLOW_COOKIE_NAME": TEST_CURSOR_COOKIE_NAME,
                    "OTI_FLOW_COOKIE_KEY": key,
                    "OTI_FLOW_UID": str(self.user.id),
                    "OTI_FLOW_SESSION_ID": str(self.flow_record.id),
                    "OTI_FLOW_OTHER_SESSION_ID": str(self.control_record.id),
                    "OTI_FLOW_GROUP_NAME": GROUP_NAME,
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                },
            )

    def _mutant_root(self, old, new):
        """A copy of the addon with `old` replaced by `new` in `turnstone_rail.js`.

        A copy, so the shipped file is never written to; the harness reads the
        module from whichever root it is pointed at, which is what makes a
        mutation a real second run of the same seven steps.
        """
        source = get_module_path("turnstone_integration")
        root = os.path.join(tempfile.mkdtemp(prefix="oti-mutant-"), "turnstone_integration")
        shutil.copytree(os.path.join(source, "static"), os.path.join(root, "static"))
        rail = os.path.join(root, RAIL_JS)
        with open(rail, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(text.count(old), 1, "the mutation target is not in the shipped rail")
        with open(rail, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old, new))
        self.addCleanup(shutil.rmtree, os.path.dirname(root), True)
        return root

    @staticmethod
    def _tail(text, limit=5000):
        """The end of `text`, with the module URLs collapsed.

        Every module the harness loads is handed to `node` as a base64 data URL,
        and a stack from inside one prints the whole module: one blob of tens of
        kilobytes. Left in, it is all a reader of the log ever sees.
        """
        text = re.sub(r"data:text/javascript;base64,[A-Za-z0-9+/=]+", "<module>", text or "")
        if len(text) <= limit:
            return text
        return "…(%d bytes elided)…\n%s" % (len(text) - limit, text[-limit:])

    def test_the_whole_flow(self):
        """Create, file, draw, open, still filed, unfile, collapse — in one run.

        Seven steps rather than seven tests, because the sequence *is* the
        subject: step 5 is only meaningful on a conversation step 2 filed and
        step 4 opened, and step 7 is only meaningful on the group step 6 emptied.
        A test per step would hand each one a fixture built by this file, which
        is the shape that let the defect ship — every unit green, the path dead.
        """
        result = self._run_flow()
        self.assertEqual(
            result.returncode,
            0,
            "the group flow failed:\n%s\n%s"
            % (self._tail(result.stdout), self._tail(result.stderr)),
        )
        # A run that collected no step would otherwise pass on nothing.
        match = re.search(r"ran (\d+) of (\d+) steps", result.stdout)
        self.assertIsNotNone(match, "the harness did not report a step count:\n%s" % self._tail(result.stdout))
        self.assertEqual(match.group(1), "7", "the harness did not complete all seven steps")
        self.assertNotIn("FAIL:", result.stderr)
        # The shipped files really were the ones read, from the addon Odoo resolved.
        self.assertIn("ok - 1.", result.stdout)

    def test_reverting_the_precedence_turns_the_flow_red(self):
        """The mutation check, run every time: the case above can fail.

        A test that cannot fail is what let this ship broken, so the precedence
        is not *documented* as mutation-checked here — it is re-checked. The
        shipped rail is copied, `railSectionOf`'s order is reverted to
        Recents-first (the OTI-5955 defect exactly), and the same seven steps run
        against the copy. They must stop at step 5, on the assertion that names
        the regression.

        The copy is why the shipped file is never edited: the harness is pointed
        at the mutant root and imports the same code the product would run.
        """
        rail = get_module_path("turnstone_integration") + "/" + RAIL_JS
        with open(rail, encoding="utf-8") as handle:
            shipped = handle.read()
        group_first = """
            if (hasField(row, "group_id") && row.group_id) {
                return `group:${row.group_id}`;
            }
            if (recents.includes(row.id)) {
                return "recents";
            }"""
        recent_first = """
            if (recents.includes(row.id)) {
                return "recents";
            }
            if (hasField(row, "group_id") && row.group_id) {
                return `group:${row.group_id}`;
            }"""
        self.assertIn(group_first, shipped, "railSectionOf's order is not the one this check reverts")

        mutant = self._mutant_root(group_first, recent_first)
        result = self._run_flow(module_root=mutant)

        self.assertNotEqual(result.returncode, 0, "reverting the precedence left the flow green")
        self.assertIn(
            "FAIL: 5.",
            result.stderr,
            "the flow did not stop at the precedence step:\n%s" % self._tail(result.stderr),
        )
        self.assertIn(
            "OTI-5955",
            result.stderr,
            "step 5 failed for some other reason than the precedence:\n%s" % self._tail(result.stderr),
        )

    def test_reverting_the_empty_group_rule_turns_the_flow_red(self):
        """OTI-5956's half, re-checked the same way: an empty folder is drawn.

        With `railVisibleGroups` back to `rows.length > 0`, a group nothing is
        filed into is not drawn — which is step 1's assertion (the group appears
        the moment it is made) and step 6's (it is still there when emptied).
        """
        old = "return this.railGroups.filter((group) => group.mine || group.rows.length > 0);"
        mutant = self._mutant_root(
            old, "return this.railGroups.filter((group) => group.rows.length > 0);"
        )
        result = self._run_flow(module_root=mutant)

        self.assertNotEqual(result.returncode, 0, "dropping an empty folder left the flow green")
        self.assertIn(
            "FAIL: 1.",
            result.stderr,
            "the flow did not stop when the new group was not drawn:\n%s" % self._tail(result.stderr),
        )

    def test_the_flow_left_the_group_and_the_filing_in_the_database(self):
        """The flow's effects are real rows, not just client state.

        The steps above assert what the rail draws; this asserts that what it
        drew came from records two readers would agree on — the folder exists,
        belongs to the caller, and the conversation's preference row was filed
        and then cleared by the same route calls.
        """
        result = self._run_flow()
        self.assertEqual(result.returncode, 0, self._tail(result.stderr))
        self.env.invalidate_all()

        groups = self.env["turnstone.session.group"].with_user(self.user).search([])
        self.assertEqual(
            [group.name for group in groups],
            [GROUP_NAME],
            "the route did not leave one group, named by the reader",
        )
        self.assertEqual(groups.user_id, self.user, "the group does not belong to its creator")

        pref = self.env["turnstone.session.preference"].sudo().search([
            ("session_id", "=", self.flow_record.id),
            ("user_id", "=", self.user.id),
        ])
        self.assertTrue(pref, "the flow did not leave a preference row")
        self.assertFalse(pref.group_id, "the unfiling did not reach the database")
