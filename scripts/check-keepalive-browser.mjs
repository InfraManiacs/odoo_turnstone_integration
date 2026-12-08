#!/usr/bin/env node
/**
 * keepalive — browser evidence for OTI-5970.
 *
 * Drives a real Chromium against a running stack and answers the ticket's
 * browser criterion by LOOKING at the wire: **while the tab is hidden, a
 * read-only session read still arrives, once a minute, and the 2s poll does
 * not come back.**
 *
 *   node scripts/check-keepalive-browser.mjs        # writes artifacts/oti5970/
 *
 * What it needs: a stack with this worktree's addons mounted, the mock seeded
 * and the two dev logins (scripts/dev-up.sh does all three for the main
 * checkout; a worktree can use its own compose project, see the ticket).
 *
 *   OTI_WEB_URL   default http://localhost:8169
 *   OTI_MOCK_URL  default http://localhost:8199
 *   OTI_DB        default turnstone_dev
 *
 * HOW "HIDDEN" IS PRODUCED, AND WHAT THAT DOES AND DOES NOT PROVE
 *
 * Playwright cannot make a page hidden: a headless page and a headed page with
 * another tab in front both keep `document.visibilityState === "visible"` (all
 * three approaches were measured — a second tab, `bringToFront`, and CDP
 * `Browser.setWindowBounds({windowState: "minimized"})`). So the page is told it
 * is hidden the way the DOM would tell it: `document.hidden` and
 * `visibilityState` are shadowed with a getter before any module loads, and a
 * real `visibilitychange` event is dispatched on `document`.
 *
 * That exercises the SHIPPED code exactly as the browser would — the handler
 * reads `document.hidden` and nothing else — and everything after it is real:
 * a real Odoo server, a real Turnstone detail read, real JSON-RPC over HTTP.
 * What it does NOT prove is Chromium's own transition (that the browser really
 * fires the event when a tab goes away); that half is covered by the node suite
 * in tests/test_keepalive_design.py, which drives the same handler with the
 * same DOM shape.
 *
 * The evidence is the request log: every JSON-RPC call the page makes, with a
 * timestamp, read from Playwright's own network events rather than from the
 * server's logs. A beat is "a /turnstone/session/get while hidden"; the defect
 * is "none for the whole hidden window"; the wrong fix is "one every 2s or 6s".
 */

import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { chromium } from "playwright";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const OUT = path.join(REPO_ROOT, "artifacts", "oti5970");

const BASE_URL = (process.env.OTI_WEB_URL || "http://localhost:8169").replace(/\/+$/, "");
const MOCK_URL = (process.env.OTI_MOCK_URL || "http://localhost:8199").replace(/\/+$/, "");
const MOCK_TOKEN = process.env.OTI_DEV_MOCK_TOKEN || "dev-local-mock-token";
const DB = process.env.OTI_DB || "turnstone_dev";
const NAV_TIMEOUT = Number(process.env.OTI_SMOKE_TIMEOUT_MS || 90_000);

const LOGIN = {
    login: process.env.OTI_ADMIN_LOGIN || "oti-admin",
    password: process.env.OTI_ADMIN_PASSWORD || "admin",
};

const CHAT_ACTION = "turnstone_integration.action_turnstone_chat";

/** The admin's own plain two-turn conversation (scripts/dev-seed.py). */
const SESSION = { ws: "ws-dev-1", name: "Amsterdam patch window" };

/** 60 s is the documented interval; this is the window two beats have to land in. */
const HIDDEN_WINDOW_MS = Number(process.env.OTI_HIDDEN_WINDOW_MS || 135_000);
const HEARTBEAT_MS = 60_000;

const CHECKS = [];
const SHOTS = [];
let shotSeq = 0;

function check(ok, name, detail) {
    CHECKS.push({ ok: !!ok, name, detail: detail || "" });
    console.log(`${ok ? "ok  " : "FAIL"} ${name}${detail ? ` — ${detail}` : ""}`);
    if (!ok) {
        throw new Error(name + (detail ? `: ${detail}` : ""));
    }
}

function note(name) {
    CHECKS.push({ ok: true, name, detail: "recorded, not asserted" });
    console.log(`note ${name}`);
}

/**
 * Tell the page it is hidden, before any module reads it.
 *
 * `document.hidden` is a getter on Document.prototype; an own property shadows
 * it. Both halves are shadowed because the component reads `document.hidden`
 * while other code may read `visibilityState`, and a page that answered two
 * different things would be a bug in the evidence rather than in the product.
 */
const HIDDEN_SHIM = `
    (() => {
        // The native answers, captured BEFORE anything is shadowed: reading
        // \`document.visibilityState\` from inside these getters would recurse
        // into them (measured: "Maximum call stack size exceeded").
        const nativeState = Object.getOwnPropertyDescriptor(Document.prototype, "visibilityState").get;
        const nativeHidden = Object.getOwnPropertyDescriptor(Document.prototype, "hidden").get;

        let forced = null;   // null = "ask the browser", true/false = ours
        Object.defineProperty(window, "__otiForceHidden", {
            get() { return forced; },
            set(value) { forced = value === null ? null : !!value; },
        });
        const state = () => (forced === null ? nativeState.call(document) : forced ? "hidden" : "visible");
        Object.defineProperty(document, "visibilityState", { get: state, configurable: true });
        Object.defineProperty(document, "hidden", {
            get: () => (forced === null ? nativeHidden.call(document) : forced),
            configurable: true,
        });
    })();
`;

async function shoot(page, name) {
    shotSeq += 1;
    const file = path.join(OUT, `${String(shotSeq).padStart(2, "0")}-${name}.png`);
    await page.screenshot({ path: file });
    SHOTS.push(file);
    return file;
}

/** Every `/turnstone/…` JSON-RPC the page makes, with when and what. */
function watch(page) {
    const calls = [];
    page.on("request", (request) => {
        const url = request.url();
        const at = Date.now();
        const p = url.replace(BASE_URL, "");
        if (!p.startsWith("/turnstone/")) {
            return;
        }
        let params = {};
        try {
            params = JSON.parse(request.postData() || "{}").params || {};
        } catch {
            params = {};
        }
        calls.push({ at, path: p, params });
    });
    return calls;
}

const readsOf = (calls, sessionId) =>
    calls.filter(
        (call) =>
            call.path === "/turnstone/session/get" &&
            (sessionId === undefined || call.params.session_id === sessionId)
    );

async function login(page) {
    await page.goto(`${BASE_URL}/web/login`, { waitUntil: "domcontentloaded" });
    if (await page.locator("select[name=db]").count()) {
        await page.selectOption("select[name=db]", DB);
    }
    await page.fill("input[name=login]", LOGIN.login);
    await page.fill("input[name=password]", LOGIN.password);
    await Promise.all([
        page.waitForURL(/\/odoo/, { timeout: NAV_TIMEOUT }).catch(() => {}),
        page.locator("button[type=submit]").click({ noWaitAfter: true }),
    ]);
    await page.waitForSelector(".o_main_navbar", { timeout: NAV_TIMEOUT });
}

/** Open Agent Chat and land on the seeded conversation. */
async function openChat(page) {
    await page.evaluate((xmlid) => {
        const root = globalThis.odoo?.__WOWL_DEBUG__?.root;
        if (!root?.env?.services?.action?.doAction) {
            throw new Error("the web client's action service is not reachable");
        }
        return root.env.services.action.doAction(xmlid);
    }, CHAT_ACTION);
    await page.waitForSelector(".o_turnstone_chat", { timeout: NAV_TIMEOUT });
    await page.waitForSelector(".o_ts_rail_row", { timeout: NAV_TIMEOUT });

    // Open the named row rather than trusting the restore pointer: a fresh
    // profile restores nothing, and "the conversation is open" has to be a fact
    // before its polling means anything.
    const row = page.locator(".o_ts_rail_row", { hasText: SESSION.name }).first();
    if (await row.count()) {
        await row.click();
    }
    await page.waitForSelector(".o_ts_header", { timeout: NAV_TIMEOUT });
    await page.waitForTimeout(1500);
}

async function main() {
    await mkdir(OUT, { recursive: true });

    const browser = await chromium.launch();
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await context.addInitScript(HIDDEN_SHIM);
    const page = await context.newPage();
    const consoleErrors = [];
    page.on("pageerror", (error) => consoleErrors.push(String(error)));
    page.on("console", (message) => {
        if (message.type() === "error") {
            consoleErrors.push(message.text());
        }
    });

    await login(page);
    await openChat(page);

    // The open conversation's id, read off its own row — the same fact the
    // header's name comes from. The request log is filtered by it, so a sidebar
    // refresh cannot be mistaken for one of the conversation's reads.
    const sessionId = await page.evaluate(() => {
        const el = document.querySelector(".o_ts_rail_row_on[data-session-id]");
        return el ? Number(el.getAttribute("data-session-id")) : null;
    });
    check(!!sessionId, "the seeded conversation is open (its row carries the open class)", `session ${sessionId}`);

    const calls = watch(page);

    // -- 1. visible: the conversation polls ---------------------------------
    await page.waitForTimeout(13_000);
    const visibleReads = readsOf(calls, sessionId);
    const visibleSyncs = visibleReads.filter((call) => call.params.sync);
    check(
        visibleSyncs.length >= 2,
        "a visible conversation still polls every few seconds",
        `${visibleSyncs.length} session/get (sync) calls in 13s`
    );
    const visibleCadence = visibleSyncs.length
        ? (visibleSyncs[visibleSyncs.length - 1].at - visibleSyncs[0].at) / (visibleSyncs.length - 1)
        : 0;
    check(
        visibleCadence > 0 && visibleCadence < 12_000,
        "the visible interval is seconds, not a minute",
        `mean gap ${Math.round(visibleCadence)}ms`
    );
    await shoot(page, "visible-conversation");

    // -- 2. hidden: nothing, then a beat -----------------------------------
    await page.evaluate(() => {
        window.__otiForceHidden = true;
        document.dispatchEvent(new Event("visibilitychange"));
    });
    const hiddenAt = Date.now();
    const hiddenStart = calls.length;
    note("the tab was told it is hidden; watching the wire for " + HIDDEN_WINDOW_MS / 1000 + "s");

    await page.waitForTimeout(HIDDEN_WINDOW_MS);
    const hiddenCalls = calls.slice(hiddenStart);
    const hiddenReads = readsOf(hiddenCalls, sessionId);
    const hiddenSyncs = hiddenReads.filter((call) => call.params.sync);

    check(
        hiddenSyncs.length >= 2,
        "a hidden tab still reads its session — the workstream is kept alive",
        `${hiddenSyncs.length} session/get (sync) calls in ${Math.round(HIDDEN_WINDOW_MS / 1000)}s`
    );
    const gaps = hiddenSyncs.slice(1).map((call, index) => call.at - hiddenSyncs[index].at);
    const shortest = Math.min(...gaps);
    const longest = Math.max(...gaps);
    check(
        shortest >= HEARTBEAT_MS * 0.75,
        "the hidden read is the 60s heartbeat, not the 2s/s poll resumed",
        `shortest gap ${shortest}ms, all gaps ${JSON.stringify(gaps)}`
    );
    check(
        longest <= HEARTBEAT_MS * 1.5,
        "the beat is paced at the minute, not left to drift",
        `longest gap ${longest}ms`
    );

    // The beat is read-only: the only session route it may hit is `get`. An
    // approval, a cancel or a send from a background tab would spend tokens or
    // act for a user who is not looking.
    const WRITE_ROUTES = /^\/turnstone\/session\/(send|cancel|approve|retry|rewind|continue|close|archive)/;
    const writesWhileHidden = hiddenCalls.filter(
        (call) => WRITE_ROUTES.test(call.path) || (call.path === "/turnstone/session/get" && !call.params.sync)
    );
    check(
        writesWhileHidden.length === 0,
        "the hidden tab only ever read — no send, cancel, approve or unsynced read",
        writesWhileHidden.length ? JSON.stringify(writesWhileHidden.map((c) => c.path)) : "none"
    );

    // No UI flash: a beat that applied its payload would rewrite the
    // transcript, and the screenshot would show a different thread.
    await shoot(page, "hidden-after-beats");

    // -- 3. back to visible: an immediate refresh ---------------------------
    const backAt = Date.now();
    const backStart = calls.length;
    await page.evaluate(() => {
        window.__otiForceHidden = false;
        document.dispatchEvent(new Event("visibilitychange"));
    });
    await page.waitForTimeout(3000);
    const backCalls = calls.slice(backStart);
    const firstBack = readsOf(backCalls, sessionId)[0];
    check(
        !!firstBack && firstBack.at - backAt < 3000,
        "coming back refreshes at once rather than waiting out an interval",
        firstBack ? `${firstBack.at - backAt}ms after the tab was shown` : "no read at all"
    );

    // -- 4. close: the beat goes with the conversation ----------------------
    const closeButton = page.locator('.o_ts_head_acts button[title="End this conversation on the server"]').first();
    if (await closeButton.count()) {
        await closeButton.click();
        await page.waitForTimeout(2000);
        const afterCloseStart = calls.length;
        await page.evaluate(() => {
            window.__otiForceHidden = true;
            document.dispatchEvent(new Event("visibilitychange"));
        });
        await page.waitForTimeout(HEARTBEAT_MS + 20_000);
        const afterClose = readsOf(calls.slice(afterCloseStart), sessionId);
        check(
            afterClose.length === 0,
            "no heartbeat against a conversation nobody has open",
            `${afterClose.length} session/get calls in ${Math.round((HEARTBEAT_MS + 20_000) / 1000)}s after closing`
        );
    } else {
        note("the Close control was not found; the after-close beat is covered by tests/test_keepalive_design.py");
    }

    await shoot(page, "after-close");

    check(consoleErrors.length === 0, "no console errors on any step", consoleErrors.join(" | "));

    const beats = hiddenSyncs.map((call) => ({
        at_ms_from_hiding: call.at - hiddenAt,
        path: call.path,
        sync: call.params.sync,
        session_id: call.params.session_id ?? null,
    }));

    const manifest = {
        ticket: "OTI-5970",
        base_url: BASE_URL,
        mock_url: MOCK_URL,
        session: SESSION,
        session_id: sessionId,
        hidden_window_ms: HIDDEN_WINDOW_MS,
        heartbeat_declared_ms: HEARTBEAT_MS,
        beats_while_hidden: beats,
        gaps_ms: gaps,
        checks: CHECKS,
        shots: SHOTS.map((shot) => path.basename(shot)),
        console_errors: consoleErrors,
    };
    await writeFile(path.join(OUT, "manifest.json"), JSON.stringify(manifest, null, 2));

    await browser.close();

    console.log(`\n${SHOTS.length} screenshots and manifest.json in ${OUT}`);
    console.log(
        `beats while hidden: ${beats.map((beat) => `${beat.at_ms_from_hiding}ms`).join(", ")}`
    );
    console.log(`gaps: ${gaps.join("ms, ")}ms`);
}

main().catch(async (error) => {
    console.error(`\nFAILED: ${error.message}`);
    await mkdir(OUT, { recursive: true }).catch(() => {});
    await writeFile(
        path.join(OUT, "manifest.json"),
        JSON.stringify({ ticket: "OTI-5970", error: error.message, checks: CHECKS, shots: SHOTS }, null, 2)
    ).catch(() => {});
    process.exit(1);
});
