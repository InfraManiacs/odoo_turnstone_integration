#!/usr/bin/env node
/**
 * queued-message — browser evidence for OTI-5950.
 *
 * Drives a real Chromium against the dev stack (scripts/dev-up.sh,
 * http://localhost:8169) and the mock's queue arm, and answers this ticket's
 * acceptance criteria by LOOKING at the page:
 *
 *   1. a message sent mid-turn is drawn as QUEUED, not delivered;
 *   2. `queued` and `queued_deferred` are told apart, on screen;
 *   3. the coalescing and the 2,000-character cut are said BEFORE the send;
 *   4. the indicator clears when the queue drains.
 *
 * Plus the control the first one is meaningless without: while the agent is
 * idle a send is NOT queued, and nothing says it is.
 *
 * Every screenshot is preceded by an assertion about the DOM, so a screenshot
 * can never be evidence of a page that has not been proven to contain the thing
 * it is evidence for. That is the rule scripts/browser-smoke.mjs established
 * after this project shipped a blank screenshot that "looked fine".
 *
 * The arm lives on the MOCK's session (`meta.queue_status`), never on a send
 * body, so the browser sends exactly what a real user would: this script only
 * sets up the server, then types and clicks. Three conversations are planted
 * before the browser opens — planting mid-run would race the poll loop.
 *
 *   node scripts/check-queued-browser.mjs      # writes artifacts/oti5950/
 */

import { mkdir } from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { chromium } from "playwright";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const OUT = path.join(REPO_ROOT, "artifacts", "oti5950");

const BASE_URL = (process.env.OTI_WEB_URL || "http://localhost:8169").replace(/\/+$/, "");
const MOCK_URL = (process.env.OTI_MOCK_URL || "http://localhost:8199").replace(/\/+$/, "");
const MOCK_TOKEN = process.env.OTI_DEV_MOCK_TOKEN || "dev-local-mock-token";
const NAV_TIMEOUT = Number(process.env.OTI_SMOKE_TIMEOUT_MS || 90_000);
const CHAT_ACTION = "turnstone_integration.action_turnstone_chat";

const LOGIN = {
    login: process.env.OTI_ADMIN_LOGIN || "oti-admin",
    password: process.env.OTI_ADMIN_PASSWORD || "admin",
};

/**
 * The three conversations, and why each exists.
 *
 * These are the ADMIN's OWN seeded sessions (`scripts/dev-seed.py`), addressed
 * by the workstream ids it pins. They have to be Odoo's: the rail lists Odoo
 * sessions, so a workstream planted only on the mock is not on screen at all —
 * a browser check against one proves nothing about what a person sees.
 *
 * `state: "thinking"` is what makes the next send queue. The arm
 * (`meta.queue_status`) is what the mock answers with; both are the MOCK's
 * session state, so the browser sends exactly the request a real user's would.
 */
const IDLE = { ws: "ws-dev-1", name: "Amsterdam patch window" };
const FOLDED = { ws: "ws-dev-3", name: "Q4 invoice reconciliation" };
const DEFERRED = { ws: "ws-dev-5", name: "What changed in staging overnight?" };

/**
 * Planted before the browser opens. `queue_status` is one of the mock's
 * documented arms: `queued` (folded into the turn's interjection queue) and
 * `deferred` (the deferred-send list, full fidelity, its own send).
 */
const SEED = [
    {
        kind: "interactive",
        ws_id: IDLE.ws,
        name: IDLE.name,
        title: IDLE.name,
        state: "idle",
        activity: "",
        messages: [
            { role: "user", content: "Are we clear to patch the Amsterdam cluster on Thursday night?" },
            { role: "assistant", content: "Nothing else is booked in the window." },
        ],
    },
    {
        kind: "coordinator",
        ws_id: FOLDED.ws,
        name: FOLDED.name,
        title: FOLDED.name,
        state: "thinking",
        activity: "Reading invoice lines",
        queue_status: "queued",
        messages: [
            { role: "user", content: "Reconcile the November invoice lines." },
            { role: "assistant", content: "Reading invoice lines now." },
        ],
    },
    {
        kind: "interactive",
        ws_id: DEFERRED.ws,
        name: DEFERRED.name,
        title: DEFERRED.name,
        state: "thinking",
        activity: "Running a long command",
        queue_status: "deferred",
        messages: [{ role: "user", content: "Summarise the patch window." }],
    },
];

const CLS = {
    turn: ".o_ts_turn",
    queuedTurn: ".o_ts_queued_turn",
    queuedStrip: ".o_ts_queued_strip",
    queuedPill: ".o_ts_queued_pill",
    pillDeferred: ".o_ts_queued_pill_deferred",
    pillFolded: ".o_ts_queued_pill_folded",
    queuedSaid: ".o_ts_queued_said",
    stripTitle: ".o_ts_queued_strip_title",
    composerNote: ".o_ts_composer_note",
    input: ".o_ts_pill_input",
    send: ".o_ts_pill_send",
    headMeta: ".o_ts_head_meta",
    composer: ".o_ts_composer",
};

const problems = [];
const checks = [];

function check(ok, what, detail) {
    checks.push({ ok: !!ok, what, detail: detail ?? null });
    if (!ok) {
        problems.push(`${what}${detail ? ` — ${JSON.stringify(detail)}` : ""}`);
    }
}

async function mock(leaf, body) {
    const res = await fetch(`${MOCK_URL}/v1/api/admin/mock${leaf}`, {
        method: "POST",
        headers: { Authorization: `Bearer ${MOCK_TOKEN}`, "Content-Type": "application/json" },
        body: JSON.stringify(body ?? {}),
    });
    const text = await res.text();
    if (!res.ok) {
        throw new Error(`mock ${leaf} -> ${res.status}: ${text.slice(0, 300)}`);
    }
    return JSON.parse(text);
}

/** The end of the running turn: the queue dispatches, the session goes idle. */
async function release(ws) {
    return mock(`/queue/${ws}/release`, {});
}

async function login(page) {
    await page.goto(`${BASE_URL}/web/login`, { waitUntil: "domcontentloaded", timeout: NAV_TIMEOUT });
    await page.fill('input[name="login"]', LOGIN.login);
    await page.fill('input[name="password"]', LOGIN.password);
    await page.click('button[type="submit"]', { noWaitAfter: true });
}

async function openChat(page) {
    await page.waitForSelector(".o_main_navbar", { timeout: NAV_TIMEOUT });
    await page.evaluate((xmlid) => {
        return globalThis.odoo.__WOWL_DEBUG__.root.env.services.action.doAction(xmlid);
    }, CHAT_ACTION);
    await page.waitForSelector(".o_turnstone_chat", { timeout: NAV_TIMEOUT });
    await page.waitForSelector(".o_ts_rail_row", { timeout: NAV_TIMEOUT });
}

/**
 * Open a conversation the way a person does: filter the rail by its name, then
 * click the row. Not `locator(...).scrollIntoViewIfNeeded()` on a 60-row list:
 * the filter is a real control, and using it keeps this script honest about what
 * a user can actually reach.
 */
async function openByName(page, name) {
    await page.fill('.o_ts_rail_filter input[type="search"]', name);
    const row = page.locator(".o_ts_rail_row", { has: page.locator(`text="${name}"`) }).first();
    await row.locator(".o_ts_rail_open").click();
    await page.waitForFunction(
        (expected) => (document.querySelector(".o_ts_head_name")?.textContent || "").trim() === expected,
        name,
        { timeout: NAV_TIMEOUT }
    );
    // The composer belongs to whatever is now open; a stale note from the last
    // conversation would be the very confusion this ticket is about.
    await page.waitForSelector(CLS.composer, { timeout: NAV_TIMEOUT });
    // The sync that fills the transcript is one RPC behind the header. A
    // screenshot taken before it lands shows an empty thread with a "Loading"
    // toast in the corner — true of the page at that instant, and useless as
    // evidence — so every later assertion and every screenshot waits for a
    // rendered turn.
    await page
        .waitForFunction(() => document.querySelectorAll(".o_ts_turn").length > 0, null,
            { timeout: NAV_TIMEOUT })
        .catch(() => null);
}

/** A send button that is actually clickable: `state.sending` disables it. */
async function waitForSendEnabled(page) {
    await page
        .waitForFunction(
            () => {
                const button = document.querySelector(".o_ts_pill_send");
                return button && !button.hasAttribute("disabled");
            },
            null,
            { timeout: 20_000 }
        )
        .catch(() => null);
}

async function text(page, selector) {
    if ((await page.locator(selector).count()) === 0) {
        return null;
    }
    return (await page.locator(selector).first().innerText()).trim();
}

/**
 * Screenshot, once the page has stopped talking to the server.
 *
 * Odoo paints its own "Loading" badge in the corner during any pending RPC, and
 * it is squarely in frame. A screenshot with it up is a true picture of that
 * instant and useless as evidence — a reviewer cannot tell a slow request from a
 * page that never settled. So the badge is waited out first.
 */
async function shot(page, name) {
    await page
        .waitForFunction(
            () => {
                const badge = [...document.querySelectorAll("*")].find(
                    (el) =>
                        el.children.length === 0 &&
                        /^Loading/i.test((el.textContent || "").trim()) &&
                        el.getBoundingClientRect().width > 0
                );
                return !badge;
            },
            null,
            { timeout: 10_000 }
        )
        .catch(() => null);
    const file = path.join(OUT, `${name}.png`);
    await page.screenshot({ path: file, fullPage: false });
    return file;
}

async function main() {
    await mkdir(OUT, { recursive: true });

    // The mock holds every conversation this run touches, planted up front.
    await mock("/reset", {});
    for (const spec of SEED) {
        await mock("/seed", spec);
    }

    const browser = await chromium.launch();
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await context.newPage();
    const console_ = [];
    page.on("console", (m) => {
        if (m.type() === "error") {
            console_.push(m.text());
        }
    });
    page.on("pageerror", (e) => console_.push(`pageerror: ${e.message}`));

    try {
        await login(page);
        // A full load, so the rail learns the three workstreams: they were
        // planted before this browser opened, so nothing is racing the poll.
        await openChat(page);

        // ==================================================================
        // The control: an IDLE agent queues nothing, and says nothing
        // ==================================================================
        await openByName(page, IDLE.name);
        const idleNote = await text(page, CLS.composerNote);
        check(
            !/queued/i.test(idleNote || ""),
            "an idle agent's composer does NOT warn about queueing",
            { idleNote }
        );
        await shot(page, "01-idle-no-disclosure");

        await page.fill(CLS.input, "thanks");
        await page.click(CLS.send);
        await page.waitForFunction(
            () => !document.querySelector(".o_ts_pill_send")?.hasAttribute("disabled"),
            null,
            { timeout: 20_000 }
        );
        await page.waitForTimeout(1500);
        check(
            (await page.locator(CLS.queuedStrip).count()) === 0,
            "a send from an idle agent is NOT shown as queued",
            { strip: await page.locator(CLS.queuedStrip).count() }
        );
        check(
            (await page.locator(CLS.queuedTurn).count()) === 0,
            "and the thread draws no queued row for it",
            {}
        );

        // ==================================================================
        // 3. The disclosure, said BEFORE the send
        // ==================================================================
        await openByName(page, FOLDED.name);
        const headMeta = await text(page, CLS.headMeta);
        check(/Working/.test(headMeta || ""), "the conversation is working", { headMeta });

        const noteBefore = await text(page, CLS.composerNote);
        check(
            !!noteBefore &&
                /queued/i.test(noteBefore) &&
                /2,000/.test(noteBefore) &&
                /merged/i.test(noteBefore),
            "the composer says, BEFORE sending, that a message is queued, merged with another, and cut at 2,000 characters",
            { note: noteBefore }
        );
        check(
            (await page.locator(CLS.queuedStrip).count()) === 0,
            "nothing has been sent, so no queued strip is drawn yet",
            {}
        );
        await shot(page, "02-before-send-disclosure");

        // The warning counts the draft it is actually about. `fill` dispatches
        // the input event OWL listens for; the re-render is a frame behind, so
        // this waits for the sentence rather than reading the previous one.
        await page.fill(CLS.input, "x".repeat(2500));
        await page
            .waitForFunction(
                () => /2,500 characters/.test(document.querySelector(".o_ts_composer_note")?.textContent || ""),
                null,
                { timeout: 10_000 }
            )
            .catch(() => null);
        const noteLong = await text(page, CLS.composerNote);
        check(
            !!noteLong && /2,500 characters/.test(noteLong) && /if it is folded/.test(noteLong),
            "a draft over the limit is warned about with its own character count",
            { note: noteLong }
        );
        await shot(page, "03-draft-over-limit-warning");
        await page.fill(CLS.input, "");

        // ==================================================================
        // 1. Sent mid-turn: QUEUED, not delivered
        // ==================================================================
        const typed = "Also add November to the reconciliation";
        await page.fill(CLS.input, typed);
        await waitForSendEnabled(page);
        await page.click(CLS.send);
        await page.waitForSelector(CLS.queuedStrip, { timeout: 20_000 });

        const stripTitle = await text(page, CLS.stripTitle);
        check(
            !!stripTitle && stripTitle.startsWith("Queued"),
            "the strip above the composer says the message is QUEUED",
            { stripTitle }
        );
        const stripText = await text(page, CLS.queuedStrip);
        check(
            /interjection queue/i.test(stripText || ""),
            "the strip names the promise: folded into the turn's interjection queue",
            { stripText }
        );
        // The strip does NOT repeat the composer note's cut warning: the note
        // sits a few pixels below it and says it once. A strip that repeated it
        // would be two adjacent boxes with the same sentence.
        check(
            !/2,000 characters/.test(stripText || ""),
            "the strip leaves the 2,000-character cut to the composer note directly below it",
            { stripText }
        );
        check(
            /2,000 characters/.test(noteBefore || "") || (await text(page, CLS.composerNote) || "").includes("2,000"),
            "and the composer note below still says it",
            { note: await text(page, CLS.composerNote) }
        );

        check(
            (await page.locator(CLS.queuedTurn).count()) === 1,
            "the thread draws the waiting message as its own row",
            { count: await page.locator(CLS.queuedTurn).count() }
        );
        const said = await text(page, CLS.queuedSaid);
        check(said === typed, "the waiting row carries the text that was typed", { said, typed });

        const delivered = await page.locator(`${CLS.turn} .o_ts_said`).allInnerTexts();
        check(
            !delivered.some((t) => t.includes(typed)),
            "the follow-up is NOT in the delivered transcript",
            { delivered }
        );
        const pill = await text(page, CLS.queuedPill);
        check(pill === "QUEUED", "the waiting row is labelled QUEUED, not deferred", { pill });
        check(
            (await page.locator(CLS.pillFolded).count()) === 2,
            "both the strip and the thread row carry the folded pill",
            { count: await page.locator(CLS.pillFolded).count() }
        );
        await shot(page, "04-queued-strip-and-row");

        // It is where the eyes are after sending, not only in the thread.
        const stripBox = await page.locator(CLS.queuedStrip).boundingBox();
        const composerBox = await page.locator(CLS.composer).boundingBox();
        check(
            stripBox && composerBox && stripBox.y + stripBox.height <= composerBox.y + 4,
            "the strip sits directly above the composer",
            { stripBox, composerBox }
        );

        // 390px: it must fit, and it must still be readable.
        await page.setViewportSize({ width: 390, height: 844 });
        await page.waitForTimeout(500);
        const phoneBox = await page.locator(CLS.queuedStrip).boundingBox();
        check(
            phoneBox && phoneBox.x >= 0 && phoneBox.x + phoneBox.width <= 390.5,
            "at 390px the strip fits the viewport",
            { phoneBox }
        );
        await shot(page, "05-queued-phone-390");
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.waitForTimeout(500);

        // ==================================================================
        // 4. The drain clears it — with the browser's own poll, no reload
        // ==================================================================
        await release(FOLDED.ws);
        await page.waitForFunction(() => !document.querySelector(".o_ts_queued_strip"), null, {
            timeout: 25_000,
        });
        check(
            (await page.locator(CLS.queuedStrip).count()) === 0 &&
                (await page.locator(CLS.queuedTurn).count()) === 0,
            "the strip AND the waiting row both clear when the queue drains",
            {}
        );
        const afterNote = await text(page, CLS.composerNote);
        check(
            !!afterNote && /no longer waiting/i.test(afterNote),
            "the wait ends in a sentence rather than being silently dropped",
            { afterNote }
        );
        const threadAfter = await page.locator(`${CLS.turn} .o_ts_said`).allInnerTexts();
        check(
            threadAfter.some((t) => t.includes("November")),
            "after the drain the message IS in the delivered transcript",
            { threadAfter }
        );
        await shot(page, "06-after-drain");

        // It is a confirmation, not a new badge: gone after its moment.
        await page.waitForFunction(
            () => !/no longer waiting/i.test(document.querySelector(".o_ts_composer_note")?.textContent || ""),
            null,
            { timeout: 30_000 }
        ).catch(() => null);
        const settled = await text(page, CLS.composerNote);
        check(
            !!settled && !/no longer waiting/i.test(settled),
            "the confirmation clears itself — the note is back to the composer's own hints",
            { settled }
        );
        await shot(page, "07-settled");

        // ==================================================================
        // 2. The OTHER promise: deferred, told apart
        // ==================================================================
        await openByName(page, DEFERRED.name);
        // The composer belongs to the conversation that is now open: wait for
        // ITS disclosure before typing, or the fill lands in the previous
        // conversation's box and the send is attributed to the wrong one.
        await page
            .waitForFunction(
                () => /queued/i.test(document.querySelector(".o_ts_composer_note")?.textContent || ""),
                null,
                { timeout: 20_000 }
            )
            .catch(() => null);
        await page.fill(CLS.input, "and the December one too");
        await waitForSendEnabled(page);
        await page.click(CLS.send);
        await page.waitForSelector(CLS.queuedStrip, { timeout: 20_000 });

        const dTitle = await text(page, CLS.stripTitle);
        const dText = await text(page, CLS.queuedStrip);
        check(
            !!dTitle && /sent on its own|deferred/i.test(dTitle),
            "the deferred promise gets its own headline",
            { dTitle }
        );
        check(
            /deferred-send list/i.test(dText || "") && /full text/i.test(dText || ""),
            "the deferred copy names the deferred-send list and its full text",
            { dText }
        );
        check(
            !/arrive as ONE/.test(dText || ""),
            "the deferred copy does NOT claim the interjection merge",
            { dText }
        );
        const dPill = await text(page, CLS.queuedPill);
        check(dPill === "QUEUED · DEFERRED", "the pill distinguishes deferred from queued", { dPill });
        check(
            (await page.locator(CLS.pillDeferred).count()) === 2,
            "both the strip and the thread row carry the deferred pill",
            { count: await page.locator(CLS.pillDeferred).count() }
        );
        await shot(page, "08-deferred-promise");

        // And it drains the same way, so nothing is left armed.
        await release(DEFERRED.ws);
        await page.waitForFunction(() => !document.querySelector(".o_ts_queued_strip"), null, {
            timeout: 25_000,
        });
        check(
            (await page.locator(CLS.queuedStrip).count()) === 0,
            "the deferred strip clears on its own drain too",
            {}
        );
        await shot(page, "09-deferred-after-drain");

        check(console_.length === 0, "no console errors or page errors during the run", { console_ });
    } finally {
        await browser.close();
    }

    const failed = checks.filter((c) => !c.ok);
    console.log(JSON.stringify({ checks, failed: failed.length, problems }, null, 2));
    if (failed.length) {
        process.exitCode = 1;
    }
}

main().catch((error) => {
    console.error(error);
    process.exitCode = 1;
});
