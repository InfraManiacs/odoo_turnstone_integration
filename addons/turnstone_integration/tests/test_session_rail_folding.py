"""The rail's sections fold, stay folded across the poll, and say so (OTI-5931).

WHY THIS FILE EXISTS, AND WHAT IT DOES NOT DO

Three acceptance criteria here are about *behaviour*, not about the source:

1. collapsing a section removes its rows (not merely hides them), and opening
   it puts them back;
2. the fold survives the 2-second poll — the failure that would make the whole
   accordion useless in practice is a section that re-opens under the reader
   every two seconds;
3. an empty *derived* section draws no header, and an empty folder the reader
   made does (OTI-5956 — the folder exists because they named it, not because
   a row claims it).

A static assertion cannot prove any of those: a grep for `collapsedGroups` stays
green while `toggleRailGroup` `delete`s the key, which is exactly the shape that
re-folds a section the reader opened on the very next render. So the fold logic
is **driven**, in `node`, against the shipped `turnstone_rail.js` — the same
technique `tests/test_chat_local_state.py` uses for the Recents ring: the real
file is imported as an ES module and called, never a copy pasted here. Only its
*import specifiers* are replaced (Owl's `useState`, `rpc`, `_t`, `user`,
`browser`), with stand-ins that record what the module under test does with
them; the fold logic itself is untouched shipped code.

The rows are drawn by `static/src/xml/turnstone_chat.xml`, and the guard that
decides whether they are drawn at all is an Owl `t-if` — which *removes* the
block from the DOM rather than styling it away. So the harness reads that guard
and `aria-expanded` **out of the shipped template** and evaluates them with the
component as `this`. That makes the "removed from the DOM" and "aria says what
the screen shows" halves two-sided: change the guard or the binding and the
cases fail, rather than the test agreeing with a copy of the old expression.

What is *not* here: a browser. Enter/Space on the label is native `<button>`
behaviour and is asserted as the markup that gets it (a real `<button
type="button">`, its handler on `click`, no `keydown` workaround, no
`tabindex`), which is the static half this ticket allows. The runtime halves
were checked by hand in a browser when the section shipped (see
`ui/session-rail-folding.md`).

See `ui/session-rail-folding.md` for why the default fold is a function of the
section and not a stored flag, and for the numbers (four rows, four
always-open sections).
"""

import os
import re
import shutil
import subprocess

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

RAIL_JS = "static/src/js/turnstone_rail.js"
LOCAL_STATE_JS = "static/src/js/turnstone_local_state.js"
CHAT_JS = "static/src/js/turnstone_chat.js"
RAIL_XML = "static/src/xml/turnstone_chat.xml"
RAIL_SCSS = "static/src/scss/turnstone_chat.scss"

# Everything the cases need happens inside one node process: the shipped module
# is imported once and each case drives it. The cases are a list of
# `[name, fn]` pairs rather than one long script so a failure names the case
# that failed, and a harness that stopped registering them is caught by the
# count assertion in the Odoo test below.
#
# `OTI_MODULE_ROOT` is the addon directory the Odoo runner resolved with
# `get_module_path` — the harness reads the shipped files from *there*, so a
# checkout it was not meant to test cannot be the thing under test.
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
const LOCAL_SOURCE = read("static/src/js/turnstone_local_state.js");
const XML = read("static/src/xml/turnstone_chat.xml");
console.log(
    `read from ${root}: rail ${RAIL_SOURCE.length}B, local state ${LOCAL_SOURCE.length}B, ` +
        `template ${XML.length}B`
);

// -- the expressions the shipped template evaluates -------------------------
//
// Read out of the template, not retyped: the assertion is about what the
// product asks, and a copy here would keep answering after the template moved
// on. Both lookups fail loudly rather than silently testing nothing.

/** The `t-if` guarding the row list: Owl removes the block; it does not hide it. */
function rowGuardExpression(xml) {
    const rowsAt = xml.indexOf('t-foreach="group.rows"');
    assert.ok(rowsAt > 0, "the template no longer iterates `group.rows` — folding cannot be checked");
    const openAt = xml.lastIndexOf('<t t-if="', rowsAt);
    assert.ok(openAt >= 0, "the row list is not inside an `<t t-if>` at all");
    const start = openAt + '<t t-if="'.length;
    const expression = xml.slice(start, xml.indexOf('"', start));
    assert.match(
        expression,
        /railGroupCollapsed\(group\)/,
        `the rows are guarded by \`${expression}\`, not by the fold — a section that is ` +
            "collapsed would still draw its rows"
    );
    return expression;
}

/** The label's `aria-expanded`, which must be the same answer the rows are drawn from. */
function ariaExpression(xml) {
    const labelAt = xml.indexOf("o_ts_rail_group_label");
    assert.ok(labelAt > 0, "the section label class is gone — the toggle cannot be found");
    const attrAt = xml.indexOf('t-att-aria-expanded="', labelAt);
    assert.ok(attrAt > 0, "the section label no longer binds aria-expanded");
    const start = attrAt + 't-att-aria-expanded="'.length;
    const expression = xml.slice(start, xml.indexOf('"', start));
    assert.match(
        expression,
        /railGroupCollapsed\(group\)/,
        `aria-expanded is \`${expression}\` — it is not bound to the fold, so the screen ` +
            "reader's answer and the rows can disagree"
    );
    return expression;
}

const ROW_GUARD = rowGuardExpression(XML);
const ARIA_EXPANDED = ariaExpression(XML);
console.log(`row guard: ${ROW_GUARD}`);
console.log(`aria-expanded: ${ARIA_EXPANDED}`);

/**
 * The `t-if` guarding the "nothing filed here yet" hint inside an empty folder
 * (OTI-5956). Read from the template for the same reason as the row guard: the
 * assertion is about what the product draws, and a copy here would keep
 * answering after the template moved on.
 *
 * Returns `null` when the marker is absent, so a case can assert it exists.
 */
function hintGuardExpression(xml) {
    const at = xml.indexOf("o_ts_rail_group_none");
    if (at < 0) {
        return null;
    }
    const openAt = xml.lastIndexOf('<div t-if="', at);
    if (openAt < 0) {
        return null;
    }
    const start = openAt + '<div t-if="'.length;
    return xml.slice(start, xml.indexOf('"', start));
}

const HINT_GUARD = hintGuardExpression(XML);
console.log(`empty-folder hint guard: ${HINT_GUARD}`);

/**
 * The hint is only drawn under two conditions, and the second one is the fold:
 * it lives inside the section's `<t t-if="!this.railGroupCollapsed(group)">`,
 * so it disappears with the rows it explains. Assert the nesting rather than
 * assume it — a hint moved outside the guard would sit under a folded header.
 *
 * The check: the hint sits between the fold's opening `<t t-if>` and the row
 * iteration in the same block, with no `</t>` in between (which would close the
 * fold before the hint).
 */
function hintIsInsideTheFold(xml) {
    const hintAt = xml.indexOf("o_ts_rail_group_none");
    const rowsAt = xml.indexOf('t-foreach="group.rows"');
    if (hintAt < 0 || rowsAt < 0 || hintAt > rowsAt) {
        return false;
    }
    const foldAt = xml.lastIndexOf('<t t-if="', rowsAt);
    return foldAt >= 0 && foldAt < hintAt && xml.lastIndexOf("</t>", hintAt) < foldAt;
}

const HINT_INSIDE_FOLD = hintIsInsideTheFold(XML);

/** Evaluate a shipped template expression the way Owl would: `this` is the component.
 *
 * Owl's expression language allows `and`, `or` and `not`, which JavaScript does
 * not — the row guard happens to use `!` so it evaluates as written, but a guard
 * written in Owl's word form would throw. Translated here rather than changing
 * the template: the template is Owl, and `and`/`or` is what the rest of the
 * file's guards are written in (`row.agent_name and row.message_count`).
 */
const toJs = (expression) =>
    expression
        .replace(/\band\b/g, "&&")
        .replace(/\bor\b/g, "||")
        .replace(/\bnot\b/g, "!");

const evaluate = (expression, component, group) =>
    new Function("group", `return (${toJs(expression)});`).call(component, group);

// `t-if` renders its block when the expression is TRUE, and the guard is
// `!this.railGroupCollapsed(group)` — so a true guard means the rows are drawn.
const rowsDrawn = (component, group) => (evaluate(ROW_GUARD, component, group) ? group.rows : []);
const rowsDrawnIds = (component, group) => rowsDrawn(component, group).map((row) => row.id);
const ariaExpanded = (component, group) => String(evaluate(ARIA_EXPANDED, component, group));

// What the reader actually sees: the hint's own guard AND the fold it is nested
// in. Composing them here mirrors the template's nesting rather than a second
// source of truth — `HINT_INSIDE_FOLD` asserts that nesting separately.
const hintDrawn = (component, group) => {
    if (HINT_GUARD === null || !HINT_INSIDE_FOLD) {
        return null;
    }
    return !!evaluate(HINT_GUARD, component, group) && !component.railGroupCollapsed(group);
};

// -- the module's imports, replaced with stand-ins --------------------------
//
// `turnstone_rail.js` imports five things from Odoo's asset bundle and one of
// its own modules. None of them is the subject here, and none of them exists
// outside the web client, so each specifier is pointed at a small module
// instead. The local-state module is the *real shipped file*: it imports
// nothing, and `readRecents` is what seeds a component's ring.

let storage;
globalThis.__otiStorage = null; // assigned below, before the module is imported

//: What the module bound to the window, through `browser.addEventListener`.
//: `turnstone_rail.js` imports `browser` only for its `localStorage`, but the
//: stub is the window seam every module in this bundle shares, so it carries
//: the listener methods too rather than throw the day one of them binds one.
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
        // Owl's useState returns a proxy that lives on the component instance
        // and survives every render. A plain object is a faithful stand-in for
        // the only property the fold depends on: it is the same object next
        // render, and assigning a key to it is how state changes are signalled.
        export const useState = (value) => value;
    `,
    "@web/core/network/rpc": `
        // The cases that drive a sheet action route it through
        // \`globalThis.__otiRpc\`, so a server answer can be scripted without
        // the module under test knowing. The default throws: a fold case that
        // unexpectedly calls the server is a fold case that is testing two
        // things.
        export const rpc = async (route, params) => {
            if (!globalThis.__otiRpc) {
                throw new Error("the folding cases never call the server");
            }
            return globalThis.__otiRpc(route, params);
        };
    `,
    "@web/core/l10n/translation": `
        export const _t = (message, vars) =>
            String(message).replace(/%\\((\\w+)\\)s/g, (whole, key) =>
                vars && key in vars ? vars[key] : whole
            );
    `,
    "@web/core/user": `export const user = { userId: 1 };`,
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

function loadRailModule(railSource) {
    const replacements = { ...STUBS, "@turnstone_integration/js/turnstone_local_state": LOCAL_SOURCE };
    let source = railSource;
    for (const [specifier, replacement] of Object.entries(replacements)) {
        const quoted = `"${specifier}"`;
        const occurrences = source.split(quoted).length - 1;
        assert.equal(
            occurrences,
            1,
            `\`${specifier}\` is imported ${occurrences} times; the harness replaces it once — ` +
                "update the stub list if the module's imports changed"
        );
        // Quoted: a bare `data:...` is not a valid module specifier.
        source = source.replace(quoted, `"${dataUrl(replacement)}"`);
    }
    assert.ok(!/from\s+"@(odoo|web|turnstone_integration)\//.test(source), "an import was left unstubbed");
    return import(dataUrl(source));
}

// -- a storage good enough for the shape the module uses --------------------

function makeStorage() {
    let data = new Map();
    return {
        reset(seed) {
            data = new Map(Object.entries(seed || {}));
        },
        getItem(key) {
            return data.has(key) ? data.get(key) : null;
        },
        setItem(key, value) {
            data.set(key, String(value));
        },
        removeItem(key) {
            data.delete(key);
        },
    };
}

storage = makeStorage();
globalThis.__otiStorage = storage;

const rail = await loadRailModule(RAIL_SOURCE);
assert.equal(typeof rail.RailMixin, "function", "the shipped file no longer exports RailMixin");

// -- driving a component ----------------------------------------------------
//
// The smallest base class the mixin needs: `setup()` gives it the polled
// `state`, exactly as `TurnstoneChat` does. `rail` is the mixin's own useState,
// which is why a poll that replaces `state.sessions` cannot reset it. Owl's
// `useState` is stubbed to identity above, so the object the mixin builds in
// `setup()` is the object every later assertion reads.

const RailComponent = rail.RailMixin(
    class {
        setup() {
            this.state = { sessions: [], session: null };
        }
    }
);

const STORAGE_KEY = "turnstone_integration.chat.v1.uid:1";

/** Seed the ring this browser's Recents section is drawn from. */
function seedRing(sessionIds) {
    const recents = sessionIds.map((sessionId, index) => ({
        session_id: sessionId,
        at: new Date(Date.UTC(2026, 11, 1, 12, index)).toISOString(),
    }));
    storage.reset({
        [STORAGE_KEY]: JSON.stringify({
            uid: 1,
            version: 1,
            session_id: sessionIds[0] || null,
            recents,
        }),
    });
}

const GROUPS = [
    { id: 7, name: "Patch window" },
    { id: 9, name: "Rollbacks" },
];

/**
 * One list row, carrying only what the rail's sectioning reads.
 *
 * Ids are stable per `(section, index)` and **not** per call: a poll re-sends
 * the same conversation under the same id, and the ring matches rows by id.
 * Fresh ids on every `fixture()` would file each polled Recents row under
 * "Everything else" instead — a fixture that lies about what the server sends.
 */
const idsBySlot = new Map();
function row(slot, extra) {
    if (!idsBySlot.has(slot)) {
        idsBySlot.set(slot, 1000 + idsBySlot.size);
    }
    const id = idsBySlot.get(slot);
    return {
        id,
        name: `Conversation ${slot}`,
        agent_name: "Kafka Ops",
        message_count: 2,
        last_activity: "2026-12-01T12:00:00",
        state: "open",
        ...(extra || {}),
    };
}

/**
 * A rail with the given number of rows in each section.
 *
 * Recents rows are the ones in the ring, and nothing else: since OTI-5955 a row
 * in the ring reaches Recents only if it is not pinned, favourited or filed
 * into a group, so the rows this function mints for `recents` carry no other
 * claim. `recentAnd` below is what a case uses when it wants both.
 *
 * `groups` is the caller's folder list as the server sends it. `GROUPS` by
 * default (so a folder nobody filed into is always in the picture — the case
 * OTI-5956 is about); `[]` for a caller who has made none.
 */
function fixture({ recents = 0, pinned = 0, favourites = 0, group7 = 0, group9 = 0, rest = 0, groups = GROUPS } = {}) {
    const sessions = [];
    for (let n = 0; n < pinned; n += 1) sessions.push(row(`pinned:${n}`, { pinned: true }));
    for (let n = 0; n < favourites; n += 1) sessions.push(row(`fav:${n}`, { favourite: true }));
    for (let n = 0; n < group7; n += 1) sessions.push(row(`g7:${n}`, { group_id: 7 }));
    for (let n = 0; n < group9; n += 1) sessions.push(row(`g9:${n}`, { group_id: 9 }));
    for (let n = 0; n < rest; n += 1) sessions.push(row(`rest:${n}`));
    const ring = [];
    for (let n = 0; n < recents; n += 1) {
        const recent = row(`recents:${n}`);
        ring.push(recent.id);
        sessions.push(recent);
    }
    return { sessions, ring, groups };
}

/** Mount the shipped mixin over that payload. */
function mount({ sessions = [], ring = [], groups = null, session = null } = {}) {
    seedRing(ring);
    const component = new RailComponent();
    component.setup();
    component.state.sessions = sessions;
    component.state.session = session;
    if (groups) {
        // The shipped path from a payload to `rail.groups` — not a private field.
        component.syncRailGroups({ groups });
    }
    return component;
}

const section = (component, key) => {
    const group = component.railVisibleGroups.find((candidate) => candidate.key === key);
    assert.ok(group, `no section \`${key}\` in ${component.railVisibleGroups.map((g) => g.key)}`);
    return group;
};

/**
 * One poll, exactly as `tick()` → `refreshSidebar()` performs it.
 *
 * The whole point: it replaces the *polled* payload and re-reads the getters a
 * render reads. It never touches `rail`, which is where the fold lives.
 */
function poll(component, { sessions, session = undefined } = {}) {
    if (sessions) {
        component.state.sessions = sessions; // refreshSidebar(): `this.state.sessions = res.sessions`
    }
    if (session !== undefined) {
        component.state.session = session;
    }
    // Re-reading is what a re-render does; nothing here is a second code path.
    void component.railGroups;
    void component.railVisibleGroups;
}

const cases = [];
const test = (name, fn) => cases.push([name, fn]);

// -- 1. collapsing removes the rows, opening brings them back ---------------

test("collapsing a section removes its rows from the DOM, and opening restores them", () => {
    const component = mount(fixture({ recents: 8, pinned: 3, favourites: 2, group7: 6, group9: 2, rest: 5 }));

    // Several sections populated, as the case requires: five of them.
    assert.deepEqual(
        component.railVisibleGroups.map((group) => group.key),
        ["recents", "pinned", "favourites", "group:7", "group:9", "rest"],
        "the fixture is not exercising several sections"
    );

    const pinned = section(component, "pinned");
    assert.equal(pinned.rows.length, 3);
    assert.deepEqual(rowsDrawnIds(component, pinned), pinned.rows.map((r) => r.id), "it starts open");

    component.toggleRailGroup("pinned");

    assert.equal(component.railGroupCollapsed(pinned), true, "the click did not collapse it");
    assert.deepEqual(rowsDrawnIds(component, pinned), [], "the rows are still drawn after collapsing");
    assert.equal(pinned.rows.length, 3, "the fold must not empty the data — the count is drawn from it");
    assert.equal(ariaExpanded(component, pinned), "false", "aria-expanded disagrees with the rows");

    // Other sections are untouched: a key mix-up would hide the wrong list.
    assert.equal(rowsDrawnIds(component, section(component, "favourites")).length, 2);

    component.toggleRailGroup("pinned");

    assert.deepEqual(
        rowsDrawnIds(component, pinned),
        pinned.rows.map((r) => r.id),
        "opening did not bring the same rows back"
    );
    assert.equal(ariaExpanded(component, pinned), "true");
});

test("a section folded by default draws no rows either — and keeps its count", () => {
    // Six rows in a user group: over the threshold, so nothing has been clicked.
    const component = mount(fixture({ recents: 8, group7: 6 }));
    const group = section(component, "group:7");

    assert.equal(component.railGroupCollapsed(group), true, "six rows should start folded");
    assert.deepEqual(rowsDrawnIds(component, group), [], "a folded-by-default section drew its rows");
    assert.equal(group.rows.length, 6, "the count a folded heading carries is gone");
});

// -- 2. the fold survives the poll -----------------------------------------

test("a section the reader closed stays closed across repeated polls", () => {
    const component = mount(fixture({ recents: 8, pinned: 3, group7: 6, rest: 5 }));
    component.toggleRailGroup("pinned");
    assert.equal(component.railGroupCollapsed(section(component, "pinned")), true);

    const foldMap = component.rail.collapsedGroups;
    for (let tick = 1; tick <= 3; tick += 1) {
        poll(component, {
            sessions: fixture({ recents: 8, pinned: 3, group7: 6, rest: 5 }).sessions,
        });
        assert.equal(
            component.railGroupCollapsed(section(component, "pinned")),
            true,
            `the section re-opened on poll ${tick}`
        );
        assert.deepEqual(rowsDrawnIds(component, section(component, "pinned")), []);
    }
    assert.equal(component.rail.collapsedGroups, foldMap, "a poll replaced the fold map");
});

test("a section the reader opened does not re-fold when the poll makes it longer", () => {
    // This is the failure the ticket names: the default fold is re-evaluated on
    // every render, so unless the reader's `false` is written too, a section
    // they opened above the threshold folds itself again two seconds later.
    const component = mount(fixture({ recents: 8, group7: 6, rest: 5 }));
    assert.equal(component.railGroupCollapsed(section(component, "group:7")), true);

    component.toggleRailGroup("group:7");
    assert.equal(component.railGroupCollapsed(section(component, "group:7")), false);
    assert.equal(rowsDrawnIds(component, section(component, "group:7")).length, 6);

    // The poll brings three more conversations filed into the same group, so
    // the section is now well past the fold threshold.
    const grown = fixture({ recents: 8, group7: 9, rest: 5 });
    poll(component, { sessions: grown.sessions });

    const group = section(component, "group:7");
    assert.equal(group.rows.length, 9, "the poll did not actually grow the section");
    assert.equal(component.railGroupCollapsed(group), false, "the poll re-folded a section the reader opened");
    assert.equal(rowsDrawnIds(component, group).length, 9, "the opened section lost rows on the poll");
});

test("a poll that grows a section the reader closed keeps it closed", () => {
    // Three rows: the section starts OPEN (it is under the threshold), so the
    // click here is a close and the map entry written is `true`. The poll then
    // takes the section well past the fold threshold — the case where a fold
    // keyed on the section's size rather than on the reader's answer would
    // silently disagree with itself.
    const component = mount(fixture({ recents: 8, rest: 3 }));
    assert.equal(component.railGroupCollapsed(section(component, "rest")), false, "three rows should start open");

    component.toggleRailGroup("rest");
    assert.equal(component.railGroupCollapsed(section(component, "rest")), true);

    poll(component, { sessions: fixture({ recents: 8, rest: 11 }).sessions });

    const group = section(component, "rest");
    assert.equal(group.rows.length, 11, "the count the heading carries did not follow the poll");
    assert.equal(component.railGroupCollapsed(group), true, "the poll re-opened a section the reader closed");
    assert.deepEqual(rowsDrawnIds(component, group), []);
});

// -- 3. the label is the state, in both channels ---------------------------

test("aria-expanded and the rows always give the same answer", () => {
    const component = mount(fixture({ recents: 8, pinned: 3, favourites: 2, group7: 6, rest: 5 }));
    for (const key of ["recents", "pinned", "favourites", "group:7", "rest"]) {
        const group = section(component, key);
        assert.equal(
            ariaExpanded(component, group),
            rowsDrawn(component, group).length ? "true" : "false",
            `\`${key}\` announces a state its rows contradict`
        );
    }
    // ...and after a click, in both directions, for sections of both defaults.
    for (const key of ["pinned", "recents", "group:7"]) {
        component.toggleRailGroup(key);
        const group = section(component, key);
        assert.equal(
            ariaExpanded(component, group),
            rowsDrawn(component, group).length ? "true" : "false",
            `\`${key}\` disagrees with its rows after being toggled`
        );
    }
});

test("the filtered list is one section that never folds, however many hits", () => {
    const component = mount(fixture({ recents: 8, rest: 9 }));
    component.rail.filter = "Conversation";

    const group = section(component, "filter");
    assert.ok(group.rows.length > 4, "the filter section is not over the fold threshold");
    assert.equal(component.railGroupCollapsed(group), false, "a filter folded away its own hits");
    assert.equal(ariaExpanded(component, group), "true");
});

// -- 4. what an empty section draws ----------------------------------------
//
// Two kinds of section, one rule each (OTI-5956).
//
// A **derived** section (`recents`, `pinned`, `favourites`, `rest`) exists only
// because a row claims it, so with no rows it is not drawn at all — a label, a
// count of 0 and a chevron that opens onto nothing is a worse shape than a long
// list (OTI-5932).
//
// A **folder the reader made** is the opposite: it exists because they named it,
// not because anything was filed into it. Dropping it while empty made a freshly
// created group invisible — which reads as "my group did not save" — so it is
// drawn with its name and `0` until something is filed into it, and folds like
// any other section.

test("a group with no rows is drawn, with a name and a count of zero", () => {
    // `Rollbacks` (id 9) is a real group the caller made; nothing is filed in it.
    // This is the ticket: before OTI-5956 the group was not in the list at all.
    const component = mount(fixture({ recents: 2, group7: 3, rest: 0 }));
    const keys = component.railVisibleGroups.map((group) => group.key);

    assert.ok(keys.includes("group:7"), "the populated group's header is missing");
    assert.ok(keys.includes("group:9"), "an empty user group drew no header — it looks like it never saved");

    const empty = section(component, "group:9");
    assert.deepEqual(empty.rows, [], "the empty group claims rows nobody filed into it");
    assert.equal(empty.label, "Rollbacks", "the empty group lost its name");
    assert.equal(empty.mine, true, "the empty group is not marked as the reader's own");
    assert.equal(
        component.railEmpty,
        false,
        "a rail drawing an empty folder's header is claiming to be empty"
    );
});

test("a derived section with no rows draws no header", () => {
    // The rule OTI-5932 added, still in force: these sections are computed from
    // the rows, so one with no rows is a header over nothing.
    const component = mount(fixture({ recents: 2, group7: 3 }));
    const keys = component.railVisibleGroups.map((group) => group.key);

    for (const derived of ["pinned", "favourites", "rest"]) {
        assert.ok(!keys.includes(derived), `the empty \`${derived}\` section drew a header`);
    }
    assert.ok(keys.includes("recents"), "the fixture's populated Recents section is missing");
});

test("every section empty, no folders made: the empty state, not a column of headers", () => {
    // A caller who has made no folders and has no conversations: nothing to
    // draw, so the empty state is the whole rail.
    const component = mount(fixture({ groups: [] }));
    assert.equal(component.railEmpty, true);
    assert.deepEqual(component.railVisibleGroups, [], "headers were drawn over an empty rail");
    assert.ok(
        !component.railFilteredEmpty,
        "an empty rail with no filter typed is claiming the filter hid something"
    );
});

test("every row gone but a folder made: the folder's header, not the empty state", () => {
    // The state the reader lands in right after creating their first folder on
    // a rail with nothing in it. Before OTI-5956 they saw "No conversations yet"
    // and no folder: the group had not saved.
    const component = mount(fixture({ groups: [{ id: 7, name: "Patch window" }] }));

    assert.equal(component.railEmpty, false, "the empty state is drawn over a folder's header");
    assert.deepEqual(
        component.railVisibleGroups.map((group) => group.key),
        ["group:7"],
        "the caller's only folder is not what the rail draws"
    );
});

test("the section filter keeps a folder and drops a derived section", () => {
    // The rule, isolated from `railGroups`: whatever is handed to
    // `railVisibleGroups`, a folder the reader made survives with no rows and a
    // derived section without rows does not. Reinstating OTI-5932's
    // `rows.length > 0` for both fails the first assertion; dropping the filter
    // for derived sections fails the second.
    const component = mount(fixture({ recents: 2 }));
    assert.ok(
        component.railVisibleGroups.some((group) => group.key === "group:9"),
        "an empty folder is already being dropped — check `railGroups`/`railVisibleGroups`"
    );
    Object.defineProperty(component, "railGroups", {
        configurable: true,
        get: () => [
            { key: "pinned", label: "Pinned", rows: [] },
            { key: "group:9", label: "Rollbacks", rows: [], mine: true },
            { key: "group:7", label: "Patch window", rows: [{ id: 1 }], mine: true },
            { key: "rest", label: "Everything else", rows: [] },
        ],
    });
    assert.deepEqual(
        component.railVisibleGroups.map((group) => group.key),
        ["group:9", "group:7"],
        "the section filter no longer separates a folder the reader made from a derived section"
    );

    // The same through the shipped `take()`: an empty `Everything else` must not
    // be emitted at all, even though `railVisibleGroups` would drop it. The two
    // rules are belt and braces on purpose — `railGroups` decides what exists,
    // `railVisibleGroups` decides what is drawn — so a change to either is
    // caught here rather than only in the other one.
    const bare = mount(fixture({ recents: 2, groups: [] }));
    assert.deepEqual(
        bare.railGroups.map((group) => group.key),
        ["recents"],
        "`railGroups` emitted a derived section with no rows in it"
    );
});

// -- 4b. the empty folder folds, and survives the poll ---------------------

test("an empty group collapses and expands like any other section", () => {
    // "It is visibly empty rather than invisible, and still collapses" — the
    // fold is the one control every section has, and adding an empty state to
    // the row list must not put an empty folder outside it.
    const component = mount(fixture({ recents: 3, group7: 2 }));
    const empty = section(component, "group:9");

    assert.equal(component.railGroupCollapsed(empty), false, "an empty folder should start open");
    assert.equal(ariaExpanded(component, empty), "true");

    component.toggleRailGroup("group:9");

    assert.equal(component.railGroupCollapsed(section(component, "group:9")), true, "the click did not collapse it");
    assert.equal(ariaExpanded(component, section(component, "group:9")), "false");
    assert.deepEqual(
        rowsDrawnIds(component, section(component, "group:9")),
        [],
        "a folded empty folder drew its rows"
    );

    // The hint belongs to the opened section, so a folded one is a bare header.
    assert.equal(
        hintDrawn(component, section(component, "group:9")),
        false,
        "a folded empty folder still draws the \"nothing filed here\" hint"
    );
    assert.equal(
        hintDrawn(component, section(component, "group:7")),
        false,
        "a populated folder draws the empty hint"
    );

    component.toggleRailGroup("group:9");
    assert.equal(component.railGroupCollapsed(section(component, "group:9")), false);
    assert.equal(ariaExpanded(component, section(component, "group:9")), "true");
    assert.equal(
        hintDrawn(component, section(component, "group:9")),
        true,
        "an opened empty folder draws nothing at all under its header"
    );
});

test("an empty group's fold survives the poll that fills it", () => {
    // The reader closes the empty folder, then files something into it: the
    // section must stay closed (a poll never overrides the reader), and the
    // count it now carries has to be the new one.
    const component = mount(fixture({ recents: 3, group7: 2 }));
    component.toggleRailGroup("group:9");
    assert.equal(component.railGroupCollapsed(section(component, "group:9")), true);

    poll(component, { sessions: fixture({ recents: 3, group7: 2, group9: 2 }).sessions });

    const filled = section(component, "group:9");
    assert.equal(filled.rows.length, 2, "the poll did not fill the folder");
    assert.equal(component.railGroupCollapsed(filled), true, "the poll re-opened a folder the reader closed");
    assert.deepEqual(rowsDrawnIds(component, filled), [], "a closed folder drew rows after the poll");
});

test("creating a group from the sheet puts it on the rail empty", async () => {
    // The reader's actual path, end to end through the shipped handler: the
    // route answers with the folder it created (no session filed yet), and the
    // rail has to draw it before anything is filed into it. Without opening the
    // sheet on a row, `commitNewGroup` names the folder and files nothing.
    const component = mount(fixture({ recents: 2 }));
    globalThis.__otiRpc = async (route, params) => {
        assert.equal(route, "/turnstone/session/groups");
        assert.equal(params.name, "Night shifts");
        return { groups: [...GROUPS, { id: 11, name: "Night shifts" }], group: { id: 11, name: "Night shifts" } };
    };

    await component.commitNewGroup("  Night shifts  ");

    assert.deepEqual(
        component.rail.groups.map((group) => group.name),
        ["Patch window", "Rollbacks", "Night shifts"],
        "the created folder was not adopted from the route's answer"
    );
    const created = section(component, "group:11");
    assert.equal(created.rows.length, 0, "the newly created folder claims rows");
    assert.equal(created.label, "Night shifts");
});

// -- 5. the precedence: an explicit filing beats an implicit record ---------
//
// OTI-5955. `railSectionOf` used to check Recents first, and `railRecents`
// puts the currently-open session at the head of the ring — so filing a chat
// into a group left it in Recents, opening it to check moved it to the *top*
// of Recents, and the group drew no header at all (an empty section is not
// rendered). The owner reported exactly that: the groups were made and never
// showed up with the chats in them.
//
// Order: pinned, favourite, group:<id>, recents, rest.

/** The one section a row is drawn in — the classification, not a copy of it. */
function sectionOfRow(component, id) {
    const holders = component.railVisibleGroups.filter((group) =>
        group.rows.some((candidate) => candidate.id === id)
    );
    assert.equal(
        holders.length,
        1,
        `row ${id} is drawn in ${holders.length} sections (${holders.map((g) => g.key).join(", ") || "none"})` +
            " — a session is in exactly one section"
    );
    return holders[0].key;
}

/**
 * A component holding one row that is recent *and* carries `extra`.
 *
 * `session` is that row, so it is first in `railRecents` — the case the bug was
 * made of: open a filed conversation to check it and Recents claims it at the
 * strongest possible position.
 */
function recentAnd(extra) {
    const subject = row(`both:${JSON.stringify(extra)}`, extra);
    const control = row("both:control");
    const component = mount({
        sessions: [subject, control],
        ring: [subject.id, control.id],
        groups: GROUPS,
        session: { id: subject.id },
    });
    assert.ok(
        component.railRecents.includes(subject.id),
        "the subject is not recent — this case is not exercising the precedence"
    );
    assert.equal(component.railRecents[0], subject.id, "the open session is not first in Recents");
    return { component, subject, control };
}

test("recent + group: the conversation shows under its group, not under Recents", () => {
    // The owner's path: file a chat into `Patch window`, then open it to look.
    // The group section must exist and hold it.
    const { component, subject } = recentAnd({ group_id: 7 });

    assert.equal(sectionOfRow(component, subject.id), "group:7", "a filed chat stayed in Recents");
    assert.ok(
        component.railVisibleGroups.some((group) => group.key === "group:7"),
        "the group drew no header at all — the filed chat is nowhere the reader filed it"
    );

    // And on the next poll, which is when a reader comes back to it.
    poll(component, { sessions: component.state.sessions.slice() });
    assert.equal(sectionOfRow(component, subject.id), "group:7", "the group lost it on the poll");
});

test("recent + favourite: the conversation shows under Favourites", () => {
    const { component, subject } = recentAnd({ favourite: true });
    assert.equal(sectionOfRow(component, subject.id), "favourites", "a recent favourite is in Recents");
});

test("recent + pinned: the conversation shows under Pinned", () => {
    const { component, subject } = recentAnd({ pinned: true });
    assert.equal(sectionOfRow(component, subject.id), "pinned", "a recent pin is in Recents");
});

test("recent only: the conversation shows under Recents", () => {
    // The control. Without it the three cases above would also pass on a rail
    // that simply never drew Recents.
    const { component, control } = recentAnd({ group_id: 7 });
    assert.equal(sectionOfRow(component, control.id), "recents", "an unfiled recent left Recents");
    assert.ok(component.railVisibleGroups.some((group) => group.key === "recents"));
});

test("every overlap resolves highest claim first: pinned > favourite > group > recents", () => {
    // The order stated in the code, as the answer it gives for each overlap. A
    // reorder that only lifted group above Recents would fail one of these.
    const expectations = [
        [{ pinned: true, favourite: true, group_id: 9 }, "pinned"],
        [{ pinned: true, group_id: 9 }, "pinned"],
        [{ favourite: true, group_id: 9 }, "favourites"],
        [{ favourite: true, pinned: true }, "pinned"],
        [{ group_id: 9 }, "group:9"],
        [{}, "recents"],
    ];
    for (const [extra, key] of expectations) {
        const { component, subject } = recentAnd(extra);
        assert.equal(
            sectionOfRow(component, subject.id),
            key,
            `a recent conversation carrying ${JSON.stringify(extra)} should be in \`${key}\``
        );
    }
});

// -- 6. the default state, per section -------------------------------------

test("a section over four rows starts folded, four or fewer starts open", () => {
    const over = mount(fixture({ recents: 8, group7: 5, rest: 0 }));
    assert.equal(over.railGroupCollapsed(section(over, "group:7")), true, "five rows did not fold");

    const at = mount(fixture({ recents: 8, group7: 4, rest: 0 }));
    assert.equal(at.railGroupCollapsed(section(at, "group:7")), false, "four rows should stay open");

    const under = mount(fixture({ recents: 8, group7: 3, rest: 0 }));
    assert.equal(under.railGroupCollapsed(section(under, "group:7")), false, "three rows should stay open");

    // `Everything else` follows the same threshold.
    assert.equal(mount(fixture({ rest: 5 })).railGroupCollapsed(section(mount(fixture({ rest: 5 })), "rest")), true);
    const restFour = mount(fixture({ rest: 4 }));
    assert.equal(restFour.railGroupCollapsed(section(restFour, "rest")), false);
});

test("the four always-open sections never fold by count", () => {
    const component = mount(fixture({ recents: 8, pinned: 9, favourites: 9, rest: 0 }));
    for (const key of ["recents", "pinned", "favourites"]) {
        assert.equal(
            component.railGroupCollapsed(section(component, key)),
            false,
            `\`${key}\` folded by count — it is one of the sections a returning reader looks for`
        );
    }
    assert.equal(rail.RAIL_AUTO_FOLD_OVER, 4, "the documented threshold moved");
});

test("the default is re-derived, not stored: reading it writes nothing", () => {
    // If the default were seeded into `collapsedGroups`, the map could no
    // longer tell "the reader opened this" from "the rail left it open", and
    // the reader's answer would stop winning. It must stay empty until a click.
    const component = mount(fixture({ recents: 8, group7: 6, rest: 5 }));
    assert.equal(component.railGroupCollapsed(section(component, "group:7")), true);
    assert.deepEqual({ ...component.rail.collapsedGroups }, {}, "reading the fold seeded the state");

    component.toggleRailGroup("group:7");
    assert.deepEqual({ ...component.rail.collapsedGroups }, { "group:7": false });

    component.toggleRailGroup("group:7");
    assert.deepEqual({ ...component.rail.collapsedGroups }, { "group:7": true });
});

// -- the run ---------------------------------------------------------------

// Cases may be async (one drives a sheet action, which awaits the route);
// everything else returns synchronously and is awaited all the same, so there
// is one code path for both.
let failed = 0;
for (const [name, fn] of cases) {
    try {
        await fn();
        console.log(`ok - ${name}`);
    } catch (error) {
        failed += 1;
        console.error(`FAIL: ${name}\n${error && error.stack ? error.stack : error}`);
    } finally {
        globalThis.__otiRpc = null;
    }
}
console.log(`ran ${cases.length} cases, ${failed} failed`);
if (failed) {
    process.exit(1);
}
"""


def _read(relative_path):
    """Read a file from this addon by its path inside it (see `test_phone_layout`)."""
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    with open(module_path + "/" + relative_path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop the comments, so prose about a rule is not read as the rule.

    The rail's markup and SCSS both *describe* the fold in comments — "the rows
    are guarded by `t-if`", "the count stays" — and an assertion that matched
    one of those sentences would pass on a file that no longer does the thing.
    """
    source = re.sub(r"<!--.*?-->", "", source, flags=re.S)
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def _opening_tag(source, needle):
    """The whole opening tag that contains `needle`, attributes and all.

    Not a regex: Owl's handlers are `t-on-click="() => this.toggleRailGroup(…)"`,
    whose `=>` ends a lazy `<[^>]*>` at the arrow and silently drops the
    handler the assertion is about. This scans for the tag's real `>`, skipping
    any inside a quoted attribute value.
    """
    at = source.find(needle)
    assert at >= 0, "`%s` is not in the template" % needle
    start = source.rfind("<", 0, at)
    assert start >= 0, "`%s` is not inside a tag" % needle
    quote = None
    for index in range(start, len(source)):
        char = source[index]
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == ">":
            return source[start : index + 1]
    raise AssertionError("the tag containing `%s` is never closed" % needle)


def _rule(scss, selector):
    """The body of one SCSS rule, by its selector.

    Brace-counted from the selector's own opening brace, so a nested rule is
    included and the next sibling is not. Raises rather than returning "" — a
    missing rule is a failure of the assertion that asked for it, not a pass.
    """
    start = scss.find(selector + " {")
    assert start >= 0, "the rule `%s` is gone" % selector
    opening = scss.index("{", start)
    depth = 0
    for index in range(opening, len(scss)):
        if scss[index] == "{":
            depth += 1
        elif scss[index] == "}":
            depth -= 1
            if depth == 0:
                return scss[opening + 1 : index]
    raise AssertionError("the rule `%s` is never closed" % selector)


@tagged("post_install", "-at_install")
class TestSessionRailFoldingMarkup(TransactionCase):
    """The half of the fold that is true or false of the shipped markup.

    Which element is the control, whether `aria-expanded` is bound to the same
    answer the rows are drawn from, and whether the fold is achieved by not
    drawing the rows or by styling them away. The *behaviour* is in
    `TestSessionRailFoldBehaviour` below; these are the statements a later edit
    breaks without any test going red until someone looks at the page.
    """

    def setUp(self):
        super().setUp()
        self.xml = _strip_comments(_read(RAIL_XML))
        self.scss = _strip_comments(_read(RAIL_SCSS))
        self.rail = _strip_comments(_read(RAIL_JS))
        self.chat = _strip_comments(_read(CHAT_JS))

    def test_the_rows_are_removed_by_a_t_if_not_hidden_by_a_class(self):
        """A collapsed section's rows are not rendered at all.

        Owl's `t-if` removes the block; a `t-att-class` with `display: none`
        would leave every row in the DOM (and in the accessibility tree, and in
        every browser test's query). The two are indistinguishable in a
        screenshot, which is why this is asserted against the template.
        """
        rows_at = self.xml.find('t-foreach="group.rows"')
        self.assertGreater(rows_at, 0, "the rail no longer iterates `group.rows`")
        guard_at = self.xml.rfind('<t t-if="', 0, rows_at)
        self.assertGreater(guard_at, 0, "the row list is not inside an `<t t-if>`")
        guard = self.xml[guard_at : guard_at + 120]
        self.assertIn(
            "!this.railGroupCollapsed(group)",
            guard,
            "the row list is no longer guarded by the fold:\n" + guard,
        )

    def test_nothing_hides_rows_with_css(self):
        """The fold may not be drawn by `display: none` on the rows.

        A `display: none` row list is still in the DOM: it is still counted by
        `document.querySelectorAll`, still reaches a screen reader's tree in the
        cases where the CSS does not apply, and would make "collapse" a paint
        trick rather than a fold. The folded *label* is restyled (a hairline and
        a padding change) and that is all.
        """
        hiding = re.compile(
            r"display\s*:\s*none"
            r"|visibility\s*:\s*hidden"
            r"|content-visibility\s*:\s*hidden"
            r"|opacity\s*:\s*0(?![.\d])"
        )
        # `display: flex` on a row is how it is laid out, not how it is folded —
        # the assertion is about the *values* that remove a box, not the names.
        # `.o_ts_rail_group` is an unstyled wrapper (no rule of its own), so the
        # two selectors that could hide a row are the row itself and the rail.
        for selector in (".o_ts_rail_row", ".o_ts_rail"):
            rule = _rule(self.scss, selector)
            match = hiding.search(rule)
            self.assertIsNone(
                match,
                "`%s` hides its contents with `%s` — a fold drawn that way leaves the rows in "
                "the DOM, so the accordion would not actually collapse" % (selector, match and match.group(0)),
            )
        folded_rule = _rule(self.scss, ".o_ts_rail_group_folded")
        self.assertIsNone(
            hiding.search(folded_rule),
            "the folded label hides something by CSS rather than by the rows not being drawn",
        )
        for invented in ("o_ts_rail_row_hidden", "o_ts_rail_group_collapsed_rows"):
            self.assertNotIn(invented, self.xml, "a hide-the-rows class appeared in the template")
            self.assertNotIn(invented, self.scss, "a hide-the-rows class appeared in the stylesheet")

    def test_the_label_is_a_real_button_carrying_its_state(self):
        """Focusable, Enter/Space operable and announced, from the markup alone.

        A `<button type="button">` gets all three from the browser: it is in the
        tab order, Space and Enter fire `click`, and its handler is on `click`.
        So the assertions are that the control *is* a button, that its handler
        is the click, and that nothing re-implements the keyboard on top (a
        `keydown` handler beside a button double-fires; a `tabindex="-1"` takes
        it out of the tab order).
        """
        markup = _opening_tag(self.xml, "o_ts_rail_group_label")
        self.assertTrue(markup.startswith("<button"), "the section label is not a <button>: " + markup[:60])
        self.assertIn('type="button"', markup, "a button with no type submits the nearest form")
        self.assertIn("t-att-aria-expanded=", markup, "the label carries no aria-expanded")
        self.assertIn("this.railGroupCollapsed(group)", markup, "aria-expanded is not the fold's answer")
        self.assertIn("this.toggleRailGroup(group.key)", markup, "the label does not toggle its section")
        self.assertNotIn("tabindex", markup, "the label is removed from the tab order")
        self.assertNotIn("t-on-keydown", markup, "a button does not need a keydown handler")

        # `aria-expanded` is not announced by every screen reader, and a
        # triangle is not a word, so the state is also a visually-hidden string.
        group_block = self.xml[self.xml.find('class="o_ts_rail_group"') :]
        self.assertIn('class="o_ts_visually_hidden"', group_block)
        self.assertIn("'Collapsed' : 'Expanded'", group_block, "the state has no word for a screen reader")
        self.assertIn('aria-hidden="true"', group_block, "the chevron is a second name for the button")

    def test_the_sections_drawn_are_the_ones_with_rows_and_the_callers_folders(self):
        """The template iterates `railVisibleGroups`, and that list keeps a
        section when it has rows **or** when it is a folder the caller made
        (OTI-5956).

        Reverting it to `railGroups` would draw the `filter` section's empty
        header; reverting it to a bare `rows.length > 0` filter would drop a
        freshly created folder — the reader's group looking like it never
        saved. Both halves are asserted, because the two rules now differ.
        """
        self.assertIn('t-foreach="this.railVisibleGroups"', self.xml)
        self.assertIn(
            "return this.railGroups.filter((group) => group.mine || group.rows.length > 0)",
            self.rail,
            "railVisibleGroups no longer keeps the caller's folders, or no longer drops empty "
            "derived sections",
        )
        # The folder marker comes from `railGroups`, where the difference between
        # a derived section and the reader's own folder is decided.
        self.assertIn(
            "take(`group:${group.id}`, group.name, { mine: true })",
            self.rail,
            "a user-made group is no longer marked as the caller's own",
        )

    def test_an_empty_folder_says_what_fills_it(self):
        """A header with a name, a `0` and a chevron that opens onto nothing is
        the shape OTI-5932 called worse than a long list. OTI-5956 keeps the
        empty folder — it is how the reader knows their group saved — and pays
        for it: opened onto nothing, it says what goes there.

        Only a folder the reader made, and only while it is empty: a derived
        section is not drawn empty at all, and a filled folder has rows.
        """
        block_at = self.xml.find('class="o_ts_rail_group_none"')
        self.assertGreater(block_at, 0, "the empty folder's own line is gone")
        guard_at = self.xml.rfind('<div t-if="', 0, block_at)
        self.assertGreater(guard_at, 0, "the empty folder's line is not guarded")
        guard = self.xml[guard_at : guard_at + 80]
        self.assertIn("group.mine", guard, "the line is not restricted to the caller's folders:" + guard)
        self.assertIn("!group.rows.length", guard, "the line is not restricted to an empty folder:" + guard)
        self.assertIn("File in a group", self.xml, "the line does not say how to fill the folder")
        # Inside the fold's block, so a folder the reader closed is a bare header:
        # the line sits after the fold's own `<t t-if>` and before the rows it
        # precedes (both inside that block).
        fold_at = self.xml.rfind('<t t-if="', 0, block_at)
        rows_at = self.xml.find('t-foreach="group.rows"', block_at)
        self.assertGreater(fold_at, 0, "the empty folder's line is not inside the fold's block")
        self.assertIn("!this.railGroupCollapsed(group)", self.xml[fold_at : fold_at + 60])
        self.assertGreater(rows_at, block_at, "the empty folder's line is not inside the rows' block")
        # ...and it has a rule, so it does not arrive unstyled at the reader.
        self.assertIn(".o_ts_rail_group_none", self.scss, "the empty folder's line has no styling")

    def test_the_fold_is_component_state_not_polled_state(self):
        """`collapsedGroups` lives in the rail's own `useState`, and the 2s poll
        replaces only the polled payload.

        If the fold lived on `state`, the object `refreshSidebar()` rewrites, a
        poll would open every section the reader closed. The behavioural half is
        in `TestSessionRailFoldBehaviour`; what is asserted here is the shape
        that makes it true — one assignment of `rail`, and a poll path that
        writes `state.sessions` and nothing else.
        """
        self.assertIn("collapsedGroups: {},", self.rail, "the fold map is not initialised in rail state")
        self.assertEqual(
            self.rail.count("this.rail = "),
            1,
            "`this.rail` is assigned more than once — a poll could replace the fold map",
        )
        self.assertNotIn("collapsedGroups", self.chat, "the chat owns the fold; the rail must")
        self.assertIn(
            "this.state.sessions = res.sessions",
            self.chat,
            "refreshSidebar no longer writes the polled session list",
        )


@tagged("post_install", "-at_install")
class TestSessionRailFoldBehaviour(TransactionCase):
    """The shipped `turnstone_rail.js`, driven as an ES module by `node`."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.node = shutil.which("node")
        cls.module_root = get_module_path("turnstone_integration")

    def _run(self):
        self.assertTrue(
            self.node,
            "no `node` on PATH: this test drives the shipped rail as a real ES module "
            "(see the module docstring). It is part of the odoo:19 test image; if it is "
            "missing, the accordion is untested.",
        )
        self.assertTrue(self.module_root, "turnstone_integration is not on the addons path")
        return subprocess.run(
            [self.node, "--input-type=module", "-"],
            input=HARNESS,
            capture_output=True,
            text=True,
            timeout=120,
            env={
                "OTI_MODULE_ROOT": self.module_root,
                "PATH": "/usr/local/bin:/usr/bin:/bin",
            },
        )

    @staticmethod
    def _tail(text, limit=4000):
        """The last `limit` characters, so a failure is readable.

        The harness hands the module under test to `node` as base64 data URLs, and
        a stack trace from inside one prints the entire module. The first lines
        are the summary and the last are the failing case; the middle is base64.
        """
        text = text or ""
        if len(text) <= limit:
            return text
        return "…(%d bytes elided)…\n%s" % (len(text) - limit, text[-limit:])

    def test_the_fold_holds(self):
        """Every case above, as one Odoo test.

        One method rather than one per case: they all need the same subprocess
        (node startup is the cost, not the cases), and the harness names the
        failing case in its own output. What a reader sees in the Odoo log is
        the case's name and its stack.
        """
        result = self._run()
        self.assertEqual(
            result.returncode,
            0,
            "the rail folding cases failed:\n%s\n%s"
            % (self._tail(result.stdout), self._tail(result.stderr)),
        )
        # A run that collected no case would otherwise pass silently — the
        # failure mode of a harness that stopped registering them.
        match = re.search(r"ran (\d+) cases, 0 failed", result.stdout)
        self.assertIsNotNone(
            match, "the harness did not report a clean run:\n%s" % self._tail(result.stdout)
        )
        self.assertGreaterEqual(int(match.group(1)), 12, "the harness registered fewer cases than it has")
        self.assertNotIn("FAIL:", result.stderr)
        # The shipped files really were the ones read, from the addon Odoo resolved.
        self.assertIn("read from %s" % self.module_root, result.stdout)
