#!/usr/bin/env node
/**
 * queued-remove — browser evidence for OTI-5951.
 *
 * Drives a real Chromium against a throwaway stack (artifacts/oti5951/) and the
 * mock's queue arm, and answers this ticket's acceptance criteria by LOOKING at
 * the page and by reading what the mock actually received:
 *
 *   1. Remove is on the queued row, and only while something is queued;
 *   2. clicking it sends the real `msg_id` per 1.8.3's `DequeueRequest`;
 *   3. `removed` clears the indicator; `not_found` is explained, not an error;
 *   4. the running turn is untouched — it is not a second Stop.
 *
 * Every screenshot is preceded by a DOM assertion, so a screenshot can never be
 * evidence of a page that has not been proven to contain the thing it is
 * evidence for (the rule scripts/browser-smoke.mjs established after this
 * project shipped a blank screenshot that "looked fine").
 *
 *   node scripts/check-queued-remove-browser.mjs   # writes artifacts/oti5951/
 */

import { mkdir } from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { chromium } from "playwright";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const OUT = path.join(REPO_ROOT, "artifacts", "oti5951");

const BASE_URL = (process.env.OTI_WEB_URL || "http://localhost:5970").replace(/\/+$/, "");
const MOCK_URL = (process.env.OTI_MOCK_URL || "http://localhost:5971").replace(/\/+$/, "");
const MOCK_TOKEN = process.env.OTI_DEV_MOCK_TOKEN || "dev-local-mock-token";
const NAV_TIMEOUT = Number(process.env.OTI_SMOKE_TIMEOUT_MS || 90_000);
const CHAT_ACTION = "turnstone_integration.action_turnstone_chat";

const LOGIN = {
    login: process.env.OTI_ADMIN_LOGIN || "oti-admin",
    password: process.env.OTI_ADMIN_PASSWORD || "admin",
};

/**
 * The three conversations, planted before the browser opens by
 * artifacts/oti5951/seed.py. `queue_status` is the mock's arm on the SESSION
 * (never a field on a send body), so the browser sends exactly what a real
 * user's would.
 */
const IDLE = { ws: "ws-dev-1", name: "Amsterdam patch window" };
const FOLDED = { ws: "ws-dev-3", name: "Q4 invoice reconciliation" };
const DEFERRED = { ws: "ws-dev-5", name: "What changed in staging overnight?" };

const CLS = {
    queuedTurn: ".o_ts_queued_turn",
    queuedStrip: ".o_ts_queued_strip",
    remove: ".o_ts_queued_remove",
    removeNote: ".o_ts_queued_remove_note",
    composerNote: ".o_ts_composer_note",
    input: ".o_ts_pill_input",
    send: ".o_ts_pill_send",
    headMeta: ".o_ts_head_meta",
    composer: ".o_ts_composer",
    stop: ".o_ts_head_act_text",
    said: ".o_ts_said",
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

async function mockState(leaf) {
    const res = await fetch(`${MOCK_URL}/v1/api/admin/mock${leaf}`, {
        headers: { Authorization: `Bearer ${MOCK_TOKEN}` },
    });
    const text = await res.text();
    if (!res.ok) {
        throw new Error(`mock ${leaf} -> ${res.status}: ${text.slice(0, 300)}`);
    }
    return JSON.parse(text);
}

/** The end of a running turn: the queue dispatches, the session goes idle. */
async function release(ws) {
    return mock(`/queue/${ws}/release`, {});
}

async function remote(ws) {
    const rows = (await mockState("/state")).workstreams || [];
    return rows.find((row) => row.id === ws) || null;
}

/** Every DELETE .../send the mock received, newest last. */
async function deletes() {
    const body = await mockState("/requests?limit=200&method=DELETE");
    return (body.requests || []).filter((c) => String(c.path).endsWith("/send"));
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

async function openByName(page, name) {
    await page.fill('.o_ts_rail_filter input[type="search"]', name);
    const row = page.locator(".o_ts_rail_row", { has: page.locator(`text="${name}"`) }).first();
    await row.locator(".o_ts_rail_open").click();
    await page.waitForFunction(
        (expected) => (document.querySelector(".o_ts_head_name")?.textContent || "").trim() === expected,
        name,
        { timeout: NAV_TIMEOUT }
    );
    await page.waitForSelector(CLS.composer, { timeout: NAV_TIMEOUT });
    await page
        .waitForFunction(() => document.querySelectorAll(".o_ts_turn").length > 0, null,
            { timeout: NAV_TIMEOUT })
        .catch(() => null);
}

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

/** Screenshot, once the page has stopped talking to the server. */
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

/** Toast text on screen, so an error can be told from an explanation. */
async function toasts(page) {
    return page
        .locator(".o_notification")
        .allInnerTexts()
        .catch(() => []);
}

async function main() {
    await mkdir(OUT, { recursive: true });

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
        await openChat(page);

        // ==================================================================
        // The control, or its absence: an idle agent holds nothing
        // ==================================================================
        await openByName(page, IDLE.name);
        check(
            (await page.locator(CLS.queuedTurn).count()) === 0 &&
                (await page.locator(CLS.remove).count()) === 0,
            "with nothing queued there is no queued row and no Remove control",
            {
                rows: await page.locator(CLS.queuedTurn).count(),
                removes: await page.locator(CLS.remove).count(),
            }
        );
        await shot(page, "01-idle-no-remove");

        // ==================================================================
        // 1. Remove is ON the queued row
        // ==================================================================
        await openByName(page, FOLDED.name);
        const headMeta = await text(page, CLS.headMeta);
        check(/Working/.test(headMeta || ""), "the conversation is working", { headMeta });

        await page.fill(CLS.input, "and November too");
        await waitForSendEnabled(page);
        await page.click(CLS.send);
        await page.waitForSelector(CLS.queuedTurn, { timeout: 20_000 });
        await page.waitForSelector(CLS.remove, { timeout: 20_000 });

        check(
            (await page.locator(CLS.queuedTurn).count()) === 1,
            "the queued message has its own row",
            { count: await page.locator(CLS.queuedTurn).count() }
        );
        check(
            (await page.locator(CLS.remove).count()) === 1,
            "exactly one Remove control is drawn",
            { count: await page.locator(CLS.remove).count() }
        );

        // INSIDE the row, by geometry — a class being in the file proves
        // nothing about where a person sees it.
        const rowBox = await page.locator(CLS.queuedTurn).boundingBox();
        const removeBox = await page.locator(CLS.remove).boundingBox();
        check(
            !!rowBox && !!removeBox &&
                removeBox.y >= rowBox.y &&
                removeBox.y + removeBox.height <= rowBox.y + rowBox.height + 1 &&
                removeBox.x >= rowBox.x &&
                removeBox.x + removeBox.width <= rowBox.x + rowBox.width + 1,
            "the Remove control is inside the queued row",
            { rowBox, removeBox }
        );

        const removeLabel = await page.locator(CLS.remove).innerText();
        check(
            /remove/i.test(removeLabel || ""),
            "the control is labelled Remove",
            { removeLabel }
        );
        const removeNote = await text(page, CLS.removeNote);
        check(
            /running turn/i.test(removeNote || "") && /keeps going/i.test(removeNote || ""),
            "the row says, next to the control, that the running turn keeps going",
            { removeNote }
        );

        // It is NOT in the header beside Stop, and it is not the Stop control.
        const stopBox = await page.locator(CLS.stop).first().boundingBox().catch(() => null);
        check(
            !stopBox || !removeBox || removeBox.y > stopBox.y + stopBox.height,
            "the control is not in the header next to Stop",
            { stopBox, removeBox }
        );
        const title = await page.locator(CLS.remove).getAttribute("title");
        check(
            /not stopped|not affected|keeps going/i.test(title || ""),
            "its tooltip carries the same distinction",
            { title }
        );
        await shot(page, "02-remove-on-the-queued-row");

        const before = await remote(FOLDED.ws);
        check(
            before && before.state === "thinking",
            "the fixture is mid-turn before Remove is clicked",
            { state: before?.state }
        );
        const heldBefore = (before?.queue || []).map((e) => e.msg_id);
        check(heldBefore.length === 1, "the mock is holding one message", { heldBefore });
        const typedBefore = await page.locator(`${CLS.said}`).allInnerTexts();

        // ==================================================================
        // 2. The real msg_id, per DequeueRequest — read off the wire
        // ==================================================================
        await page.click(CLS.remove);
        await page.waitForTimeout(2500);
        const sent = await deletes();
        const last = sent[sent.length - 1];
        check(!!last, "Remove sent a DELETE .../send", { sent: sent.length });
        let body = {};
        try {
            body = JSON.parse(last?.body || "{}");
        } catch {
            body = {};
        }
        check(
            body.msg_id === heldBefore[0],
            "the body carries the real msg_id the send answered with",
            { body, expected: heldBefore[0] }
        );
        check(last?.status === 200, "the mock accepted it", { status: last?.status });

        // ==================================================================
        // 3. `removed` clears it
        // ==================================================================
        await page.waitForFunction(() => !document.querySelector(".o_ts_queued_turn"), null, {
            timeout: 25_000,
        });
        check(
            (await page.locator(CLS.queuedTurn).count()) === 0 &&
                (await page.locator(CLS.queuedStrip).count()) === 0 &&
                (await page.locator(CLS.remove).count()) === 0,
            "the row, the strip and the control all clear on `removed`",
            {}
        );
        const afterAnswer = await toasts(page);
        check(
            afterAnswer.some((t) => /taken back/i.test(t)),
            "the confirmation says it was taken back",
            { afterAnswer }
        );
        check(
            !afterAnswer.some((t) => /could not|cannot|failed|error/i.test(t)),
            "no error is shown for a successful removal",
            { afterAnswer }
        );
        const after = await remote(FOLDED.ws);
        check((after?.queue || []).length === 0, "the message is gone from the server", {
            queue: after?.queue,
        });
        await shot(page, "03-removed-clears-it");

        // ==================================================================
        // 4. The running turn is untouched
        // ==================================================================
        check(
            after?.state === "thinking",
            "the turn is still running after the queued message was taken back",
            { state: after?.state }
        );
        const headAfter = await text(page, CLS.headMeta);
        check(
            /Working/.test(headAfter || ""),
            "the header still says the agent is working",
            { headAfter }
        );
        check(
            (await page.locator(CLS.stop).count()) > 0,
            "Stop is still offered — the turn it would stop is still in flight",
            {}
        );
        const typedAfter = await page.locator(`${CLS.said}`).allInnerTexts();
        check(
            JSON.stringify(typedAfter) === JSON.stringify(typedBefore),
            "the transcript is unchanged: nothing was added and nothing was killed",
            { typedBefore, typedAfter }
        );
        // And it never arrives later either: it was retracted, not paused.
        await release(FOLDED.ws);
        await page.waitForTimeout(2000);
        const delivered = await page.locator(`${CLS.said}`).allInnerTexts();
        check(
            !delivered.some((t) => t.includes("and November too")),
            "the retracted message never reaches the transcript",
            { delivered }
        );
        await shot(page, "04-turn-untouched-and-message-gone");

        // ==================================================================
        // 3b. `not_found` — the race, explained rather than raised
        // ==================================================================
        // Rearm: send a message while the session is working, then take it out
        // of the queue OUT OF BAND so the browser is left holding a stale row —
        // exactly the window a dispatch creates.
        await mock(`/seed`, {
            kind: "interactive",
            ws_id: DEFERRED.ws,
            name: DEFERRED.name,
            title: DEFERRED.name,
            state: "thinking",
            activity: "Running a long command",
            queue_status: "queued",
            append: true,
            messages: [{ role: "user", content: "and the January one too" }],
        });
        await openByName(page, DEFERRED.name);
        await page
            .waitForFunction(
                () => /queued/i.test(document.querySelector(".o_ts_composer_note")?.textContent || ""),
                null,
                { timeout: 20_000 }
            )
            .catch(() => null);
        await page.fill(CLS.input, "take this back too");
        await waitForSendEnabled(page);
        await page.click(CLS.send);
        await page.waitForSelector(CLS.queuedTurn, { timeout: 20_000 });

        const raced = (await remote(DEFERRED.ws)).queue || [];
        check(raced.length === 1, "the deferred arm is holding one message", { raced });
        // Out of band: the running turn took it. The browser has not polled yet.
        await mock(`/queue/${DEFERRED.ws}/release`, {});
        check(
            (await remote(DEFERRED.ws)).queue.length === 0,
            "the message has left the queue while the browser still shows it",
            {}
        );

        const toastsBeforeRace = (await toasts(page)).length;
        await page.click(CLS.remove);
        await page.waitForFunction(() => !document.querySelector(".o_ts_queued_turn"), null, {
            timeout: 25_000,
        });
        const raceToasts = await toasts(page);
        const raceAnswer = raceToasts.slice(toastsBeforeRace);
        check(
            raceAnswer.some((t) => /no longer waiting/i.test(t) && /on its way/i.test(t)),
            "`not_found` is explained: it had already gone, and it is on its way",
            { raceAnswer }
        );
        check(
            !raceAnswer.some((t) => /could not|failed|error/i.test(t)),
            "`not_found` is NOT shown as an error",
            { raceAnswer }
        );
        check(
            (await page.locator(CLS.queuedTurn).count()) === 0,
            "either answer takes the row down",
            {}
        );
        await shot(page, "05-not-found-explained");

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
