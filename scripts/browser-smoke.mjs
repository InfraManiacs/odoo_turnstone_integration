#!/usr/bin/env node
/**
 * browser-smoke — repeatable browser evidence for the Turnstone chat.
 *
 * Drives a real Chromium against the running dev stack (scripts/dev-up.sh,
 * http://localhost:8169), logs in, opens Agent Chat, and writes the screenshot
 * set the owner asked for: the rail and a conversation, at 1440 and 390, in
 * light and dark.
 *
 *   node scripts/browser-smoke.mjs
 *   npm run browser-smoke
 *
 * WHY IT FAILS SO LOUDLY
 * ---------------------------------------------------------------------------
 * This project has already been burned by evidence taken from the wrong
 * revision: a blank screenshot that "looks fine" is worse than an error,
 * because it is a claim nobody can see is false. So every screenshot here is
 * preceded by an assertion about what is on the page (rows rendered, turns
 * rendered, theme actually applied, composer actually hittable), and the run
 * ends non-zero the moment one of them is not true. A screenshot is only ever
 * taken of a page whose content has already been proven present.
 *
 * The three checks that matter most, and what they catch:
 *
 *   - the palette is the CHAT's, never the OS's (OTI-5899, OTI-5928). A dark OS
 *     must still paint a LIGHT chat — `data-bs-theme="light"`, panes
 *     248,247,245 — and dark is reached only by clicking the rail's own theme
 *     control, which is then asserted in its own right. A screenshot of a
 *     "dark" rail that is still 248,247,245 is not a dark screenshot; it is a
 *     light one with the wrong name.
 *   - the rail rendered ROWS. `o_ts_rail_row` count > 0 — an empty rail is an
 *     empty screenshot, and an empty screenshot has no evidence in it.
 *   - a hit-test at the composer's centre returns the composer. A toast, a
 *     modal or a sticky footer over the input is invisible in a diff and
 *     obvious to a person, so it is checked rather than eyeballed.
 *
 * Playwright leaves no room for the hand-rolled CDP client the older KB how-to
 * describes, but it does not remove any of its gotchas — they are all encoded
 * below, with the reason, because each one cost a run to learn:
 *
 *   - boot `/odoo`, wait for `.o_main_navbar`, THEN `doAction(xmlid)`. Never
 *     navigate to `/odoo/action-N` after login: with `--dev=reload` the service
 *     worker can answer `/odoo/offline` while assets rebuild, and the wait
 *     times out on a page that will never mount the action.
 *   - the action is addressed by XML-ID, not by id. `doAction` resolves an
 *     xmlid string itself, which needs no `ir.model.data` read — a non-admin
 *     user (the ordinary seeded login) gets an AccessError looking the id up by
 *     hand, and would work only for the admin.
 *   - a FRESH context per user, never a reused profile: stale session cookies
 *     and a stale `localStorage` pointer from the last run make "the first open
 *     selects nothing" and the Recents ring lie.
 *   - the OS decides NOTHING about the chat's palette. Odoo 19 has no user
 *     theme at all (`$enable-dark-mode: false`, `ir.http.color_scheme()`
 *     returns `light`, nothing writes `data-bs-theme`), so the chat reads
 *     `res.users.turnstone_chat_theme` — light by default, written by the
 *     rail's control — and reaches the DOM as `data-bs-theme` on the chat root.
 *     This file therefore emulates a DARK OS on purpose and asserts the chat is
 *     light anyway: "dark desktop, dark chat inside it" was the defect OTI-5899
 *     removed. Emulating `prefers-color-scheme` and expecting the palette to
 *     follow is the stale assertion OTI-5928 replaced here (it predates the
 *     fix and encodes the opposite of the shipped contract).
 */

import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

import { chromium } from "playwright";

// ---------------------------------------------------------------------------
// Configuration — every value can be overridden, none of them is a secret.
// ---------------------------------------------------------------------------

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

const BASE_URL = (process.env.OTI_WEB_URL || "http://localhost:8169").replace(/\/+$/, "");
const DB = process.env.OTI_DB || "turnstone_dev";

/** How long to wait for the client to boot. A cold asset build on --dev=reload is slow. */
const NAV_TIMEOUT = Number(process.env.OTI_SMOKE_TIMEOUT_MS || 90_000);

/** The client action, addressed the way `doAction` wants it. */
const CHAT_ACTION = "turnstone_integration.action_turnstone_chat";

/**
 * The conversation opened for the "conversation" surface, per user.
 *
 * Per user is forced, not stylistic: record rules mean `oti-user` cannot see a
 * single one of `oti-admin`'s sessions, so one shared name would only ever
 * work for one of the two logins. The pairing below is from
 * `scripts/dev-seed.py`, and the ordinary user gets the richer of the two — a
 * six-turn multi-tool run is better evidence that the conversation view renders
 * than a two-turn exchange is.
 */

/** The two seeded logins (scripts/dev-seed.py); the dev stack prints the same pair. */
const USERS = {
    admin: {
        login: process.env.OTI_ADMIN_LOGIN || "oti-admin",
        password: process.env.OTI_ADMIN_PASSWORD || "admin",
        label: "admin",
        name: "admin",
        conversation: process.env.OTI_ADMIN_CONVERSATION || "Amsterdam patch window",
    },
    user: {
        login: process.env.OTI_USER_LOGIN || "oti-user",
        password: process.env.OTI_USER_PASSWORD || "user",
        label: "ordinary user",
        name: "oti-user",
        conversation: process.env.OTI_USER_CONVERSATION || "Crash-looping pods and a new vendor",
    },
};

/**
 * The two widths the owner asked for, and the height each one really has.
 * 390x844 is an iPhone 12/13/14 logical viewport — the narrowest case the
 * stylesheet's 760px phone breakpoint is meant to handle. 1440 is the desktop
 * width the rail's 400px column was designed against.
 */
const VIEWPORTS = [
    { name: "1440", width: 1440, height: 900 },
    { name: "390", width: 390, height: 844 },
];

/** The colour each theme paints `.o_ts_rail`/`.o_ts_main` with (from the SCSS tokens). */
const THEME_FIELD = { light: "rgb(248, 247, 245)", dark: "rgb(15, 15, 16)" };

/**
 * The two palettes the run proves, always in this order: light first, because
 * that is the state a page lands in, so the dark step is always a real switch.
 */
const THEMES = ["light", "dark"];

/**
 * How long a control may take to change the page. A theme switch is one RPC to
 * the same host, so this is generous by an order of magnitude — it is only
 * there so a control that does nothing fails in seconds with a sentence instead
 * of hanging for the asset-build timeout.
 */
const INTERACTION_TIMEOUT = 15_000;

/**
 * The stylesheet's phone breakpoint (`@media (max-width: 760px)`), where the
 * rail and the thread stop sharing the screen and the root's `o_ts_conv_open` /
 * `o_ts_conv_list` class starts hiding one of them. Kept here because the
 * harness has to know which pane a width really draws — at or below this, only
 * one is on screen, so a check on "the visible pane" has one answer.
 */
const PHONE_BREAKPOINT = 760;

const SELECTORS = {
    loginField: "input[name=login]",
    passwordField: "input[name=password]",
    loginSubmit: "button[type=submit]",
    navbar: ".o_main_navbar",
    chatRoot: ".o_turnstone_chat",
    rail: ".o_ts_rail",
    railTheme: ".o_ts_rail_theme",
    railRow: ".o_ts_rail_row",
    railRowOn: ".o_ts_rail_row_on",
    railName: ".o_ts_rail_name",
    railOpen: ".o_ts_rail_open",
    main: ".o_ts_main",
    turn: ".o_ts_turn",
    headName: ".o_ts_head_name",
    composer: ".o_ts_composer",
    composerInput: ".o_ts_pill_input",
    phoneBack: ".o_ts_phone_back",
};

// ---------------------------------------------------------------------------
// Failures
// ---------------------------------------------------------------------------

/** A check that did not hold. Carries what the page actually showed. */
class SmokeError extends Error {
    constructor(message, detail) {
        super(message);
        this.name = "SmokeError";
        this.detail = detail;
    }
}

function fail(message, detail) {
    throw new SmokeError(message, detail);
}

/** Assert something, and mean it: the message says what was expected and what was seen. */
function check(condition, message, detail) {
    if (!condition) {
        fail(message, detail);
    }
}

// ---------------------------------------------------------------------------
// The run
// ---------------------------------------------------------------------------

class Smoke {
    constructor(runDir) {
        this.runDir = runDir;
        this.shots = [];
        this.checks = [];
        this.browser = null;
    }

    // -- reporting ----------------------------------------------------------

    log(line = "") {
        process.stdout.write(`${line}\n`);
    }

    /** Record a passed assertion so the summary states what was proven, not what was run. */
    passed(name, note = "") {
        this.checks.push({ name, note, ok: true });
        this.log(`    ok    ${name}${note ? ` — ${note}` : ""}`);
    }

    // -- lifecycle ----------------------------------------------------------

    async launch() {
        this.browser = await chromium.launch({ headless: !process.env.OTI_HEADED });
    }

    async close() {
        await this.browser?.close();
        this.browser = null;
    }

    /**
     * A fresh browser context, logged in and sitting on the chat action.
     *
     * The context is closed by the caller; nothing is shared between users or
     * between runs, which is the point (see the header on stale profiles).
     */
    async signIn(user, viewport) {
        const context = await this.browser.newContext({
            viewport: { width: viewport.width, height: viewport.height },
            // Odoo is the only origin this run talks to; nothing else is reachable.
            deviceScaleFactor: 1,
            locale: "en-US",
            timezoneId: "America/New_York",
            // A DARK operating system, deliberately. The chat's palette must
            // ignore it (OTI-5899): light is the default whatever the desktop
            // says, and dark only happens when the user clicks the rail's theme
            // control. Running the whole set on a dark-OS browser is what makes
            // every light screenshot below a proof of that, not a coincidence
            // of the harness's own environment.
            colorScheme: "dark",
        });
        const page = await context.newPage();

        const console_ = [];
        page.on("console", (m) => {
            if (m.type() === "error") {
                console_.push(m.text());
            }
        });
        page.on("pageerror", (e) => console_.push(`pageerror: ${e.message}`));

        await this.openLogin(page);

        await page.fill(SELECTORS.loginField, user.login);
        await page.fill(SELECTORS.passwordField, user.password);
        // `noWaitAfter` is not a shortcut: the default makes `click` wait for
        // "scheduled navigations" to settle, and a cold `--dev=reload` asset
        // build on this stack takes tens of seconds to settle — so the click
        // itself times out and reports a login failure that is only a slow
        // first asset load. The URL wait below is the real signal.
        await page.click(SELECTORS.loginSubmit, { noWaitAfter: true });

        // Two things can happen next, and they are both immediate: a redirect to
        // /odoo, or the form coming back with an error banner. Racing them is
        // what turns "wrong password" into a sentence about the password instead
        // of a 90-second timeout that looks like a stack problem.
        const outcome = await Promise.race([
            page
                .waitForURL((url) => url.pathname.startsWith("/odoo"), { timeout: NAV_TIMEOUT })
                .then(() => "redirected")
                .catch(() => null),
            page
                .waitForSelector(".alert, .o_login_error, .modal-dialog", { timeout: NAV_TIMEOUT })
                .then(() => "refused")
                .catch(() => null),
        ]);

        if (outcome === "refused") {
            const shown = (await page.locator(".alert, .o_login_error").allInnerTexts().catch(() => []))
                .join(" ")
                .trim();
            fail(
                `login as "${user.login}" was refused — the form came back saying "${shown || "an error"}"`,
                { url: page.url(), shown: shown || null, hint: "check OTI_ADMIN_PASSWORD / OTI_USER_PASSWORD against scripts/dev-up.sh's printed block" }
            );
        }
        check(
            outcome === "redirected",
            `login as "${user.login}" neither redirected nor showed an error within ${NAV_TIMEOUT}ms — the app is not answering`,
            { url: page.url(), hint: "is the dev stack up and finished booting? scripts/dev-up.sh --status" }
        );

        // The dark-OS emulation is the premise of every theme assertion below,
        // so prove it is actually in force before anything is concluded from
        // it. A `newContext({colorScheme})` that silently did nothing would
        // make "the chat is light" trivially true and the whole check vacuous.
        check(
            await page.evaluate(() => matchMedia("(prefers-color-scheme: dark)").matches),
            `the browser context did not take colorScheme: dark as "${user.login}" — prefers-color-scheme does not report dark`,
            { hint: "the theme checks below are only meaningful on a dark-OS context" }
        );

        // A non-internal user lands on /web/login_successful and NEVER gets a
        // navbar, so this wait is also the assertion that the login can reach
        // the web client at all. It is deliberately the loudest one: without it
        // every later selector times out and the cause is 40 lines away.
        try {
            await page.waitForSelector(SELECTORS.navbar, { timeout: NAV_TIMEOUT });
        } catch {
            const body = (await page.locator("body").innerText().catch(() => "")).slice(0, 200);
            fail(
                `login as "${user.login}" did not reach the Odoo web client — expected a navbar at /odoo, landed on ${page.url()}`,
                {
                    reason:
                        "a user that is not internal (no base.group_user) authenticates fine over JSON-RPC but is bounced to /web/login_successful, so the chat UI is unreachable",
                    body,
                }
            );
        }

        await page.evaluate((xmlid) => {
            const root = globalThis.odoo?.__WOWL_DEBUG__?.root;
            if (!root?.env?.services?.action?.doAction) {
                throw new Error("odoo.__WOWL_DEBUG__.root.env.services.action.doAction is not available");
            }
            return root.env.services.action.doAction(xmlid);
        }, CHAT_ACTION);

        try {
            await page.waitForSelector(SELECTORS.chatRoot, { timeout: NAV_TIMEOUT });
            await page.waitForSelector(SELECTORS.railRow, { timeout: NAV_TIMEOUT });
        } catch {
            const body = (await page.locator("body").innerText().catch(() => "")).slice(0, 400);
            fail(
                `the chat action did not render rail rows as "${user.login}"`,
                { expected: `${SELECTORS.chatRoot} and ${SELECTORS.railRow}`, url: page.url(), body, console_ }
            );
        }

        // The client opens a session restore; let it settle before asserting on
        // pane classes, or a phone shot is taken mid-swap.
        await page.waitForTimeout(500);

        return { context, page, console_ };
    }

    async openLogin(page) {
        // The first thing that can go wrong is that there is no app to talk to,
        // and Playwright's own "net::ERR_CONNECTION_REFUSED" tells a reader
        // nothing about what to do. This is the single most common way this
        // script fails, so it gets a sentence naming the fix.
        let response;
        try {
            response = await page.goto(`${BASE_URL}/web/login`, { waitUntil: "domcontentloaded" });
        } catch (error) {
            fail(
                `nothing is answering at ${BASE_URL} — ${BASE_URL}/web/login failed: ${error.message.split("\n")[0]}`,
                {
                    hint: "start the dev stack with scripts/dev-up.sh, or point OTI_WEB_URL at the right port",
                }
            );
        }
        if (!response) {
            fail(`no response from ${BASE_URL}/web/login`, {
                hint: "start the dev stack with scripts/dev-up.sh",
            });
        }
        check(
            response.status() === 200,
            `GET /web/login answered ${response.status()}, expected 200`,
            { url: page.url() }
        );
        // The database selector only appears when the host serves more than one
        // database; when it does, this run must pick one rather than guess.
        if (await page.locator("select[name=db]").count()) {
            await page.selectOption("select[name=db]", DB);
        }
        await page.waitForSelector(SELECTORS.loginField, { timeout: NAV_TIMEOUT });

        // A 200 with a login form is not proof this is Odoo: something else may
        // be listening on the port. The password field and the reset-password
        // link together are Odoo's login, and nothing else on a dev machine is.
        check(
            (await page.locator(SELECTORS.passwordField).count()) === 1,
            `${BASE_URL} answers with something that is not Odoo's login page`,
            { url: page.url(), hint: "check OTI_WEB_URL — is this really the dev stack's port?" }
        );

        this.passed(
            `reached ${BASE_URL}`,
            `login form at /web/login, status 200`
        );
    }

    // -- theme --------------------------------------------------------------

    /**
     * What the page's palette actually is, right now, read from the product.
     *
     * Three signals, because a theme claim needs more than one: the attribute
     * the component sets (`data-bs-theme` on the chat root — the user's stored
     * preference), the OS's own answer (which must not decide anything), and
     * the computed background of both panes, which comes from the `--ts-*`
     * tokens. The attribute alone can lie: a component that renders the wrong
     * palette still wears the right name.
     */
    async readTheme(page) {
        return page.evaluate(
            ({ rootSel, railSel, mainSel }) => {
                const read = (sel) => {
                    const el = document.querySelector(sel);
                    return el ? getComputedStyle(el).backgroundColor : null;
                };
                const root = document.querySelector(rootSel);
                return {
                    attr: root ? root.getAttribute("data-bs-theme") : null,
                    rail: read(railSel),
                    main: read(mainSel),
                    osDark: matchMedia("(prefers-color-scheme: dark)").matches,
                };
            },
            { rootSel: SELECTORS.chatRoot, railSel: SELECTORS.rail, mainSel: SELECTORS.main }
        );
    }

    /**
     * Assert the page is painting `theme`, on the product's own signal.
     *
     * The attribute is the contract (`.o_turnstone_chat[data-bs-theme="dark"]`
     * is what the stylesheet keys on), and the background is the result. Both
     * are asserted because either alone is a claim: the attribute without the
     * palette is a mislabelled screenshot, and a palette without the attribute
     * means something is repainting the chat that is not its own theme switch.
     */
    async assertTheme(page, theme, where) {
        const expected = THEME_FIELD[theme];
        const seen = await this.readTheme(page);

        // On a phone only one pane is drawn; assert on whichever is visible.
        // Above the breakpoint both are, and they share the same `--ts-field`,
        // so the rail is the reference there.
        const railVisible = await page.locator(SELECTORS.rail).isVisible();
        const mainVisible = await page.locator(SELECTORS.main).isVisible();
        const target = railVisible ? "rail" : mainVisible ? "main" : null;
        check(
            target !== null,
            `neither pane is visible at ${where}, so the theme cannot be checked`,
            seen
        );

        check(
            seen.attr === theme,
            `${where}: the chat root's data-bs-theme is ${JSON.stringify(seen.attr)}, expected "${theme}" — that attribute is the whole theme switch (the stylesheet keys its dark tokens on it)`,
            { ...seen, hint: 'the chat root must carry data-bs-theme="light" or "dark"; the OS never writes it' }
        );
        check(
            seen[target] === expected,
            `${where}: ${theme} theme was not painted — ${target} background is ${seen[target]}, expected ${expected}`,
            { ...seen, hint: "the palette comes from the chat's --ts-* tokens under [data-bs-theme], never from prefers-color-scheme" }
        );

        return seen;
    }

    /**
     * The start-up half of the contract: a dark OS must not theme the chat.
     *
     * This runs on the page a person actually lands on, before anything else
     * touches it, and its premise is proven first — the context really is
     * emulating `prefers-color-scheme: dark`. On such a page the chat must be
     * LIGHT: that is the whole of OTI-5899. Before it, a user on a dark desktop
     * got a dark chat sitting inside light Odoo, which is a preference Odoo 19
     * does not even have.
     *
     * A stored preference of `dark` — left behind by an earlier run that was
     * killed before it restored `light` — is a dirty database, not a product
     * defect, so the check does not fail on it. It also must not SKIP on it: an
     * assertion that quietly does not run is the failure mode this ticket is
     * about, in miniature. So the theme is first driven back to light through
     * the rail's control, exactly as a person would put it back, and the
     * dark-OS assertion then runs unconditionally on the result.
     */
    async assertDarkOsDoesNotTheme(page, user) {
        const where = `landing page, ${user.login}`;
        let seen = await this.readTheme(page);
        check(
            seen.osDark,
            `the browser context is not emulating a dark OS as "${user.login}", so "a dark OS does not theme the chat" cannot be checked`,
            { seen, hint: "signIn must open the context with colorScheme: 'dark'" }
        );

        if (seen.attr !== "light") {
            this.log(
                `    note  the stored preference for ${user.login} was ${JSON.stringify(seen.attr)} — left by an earlier run; putting it back to light first`
            );
            await this.selectTheme(page, "light", where);
            seen = await this.readTheme(page);
        }

        check(
            seen.attr === "light",
            `${where}: the chat is ${JSON.stringify(seen.attr)} on a dark-OS page, expected "light" — light is the default whatever the desktop says`,
            { seen, hint: "OTI-5899: the palette is the user's stored preference, not the OS's" }
        );
        check(
            seen.rail === THEME_FIELD.light || seen.main === THEME_FIELD.light,
            `${where}: a dark OS themed the chat: prefers-color-scheme is dark and data-bs-theme says "light", but the panes are rail ${seen.rail} / main ${seen.main}, expected ${THEME_FIELD.light}`,
            { seen, hint: "something is reading prefers-color-scheme again — OTI-5899 removed exactly that" }
        );

        this.passed(
            `a dark OS leaves the chat light (${user.login})`,
            `prefers-color-scheme: dark, data-bs-theme="light", rail ${seen.rail}`
        );
    }

    /**
     * Put the chat in `theme` the way a person does — through the rail's control.
     *
     * `emulateMedia` is deliberately NOT how the theme is chosen any more: the
     * OS decides nothing (OTI-5899), so emulating it would only produce a
     * screenshot of the light theme labelled dark. `.o_ts_rail_theme` is the
     * real path — it calls `toggleTheme()`, which moves the attribute and then
     * writes `res.users.turnstone_chat_theme` on the server.
     *
     * The control is a toggle, not a switch with a target, so "make it dark"
     * means "click once if it is light". The attribute is waited on rather than
     * slept on, and re-read after the RPC has had time to answer: `toggleTheme`
     * is optimistic on the attribute and reverts it if the server refuses, so a
     * single read straight after the click would believe a write that failed.
     * That revert is exactly the defect the click proves against.
     */
    async selectTheme(page, theme, where) {
        const control = page.locator(SELECTORS.railTheme);
        check(
            (await control.count()) === 1,
            `${where}: expected exactly one theme control (${SELECTORS.railTheme}), found ${await control.count()} — a person has no way to choose a palette without it`
        );
        check(
            await control.isVisible(),
            `${where}: the theme control is not visible — the rail is hidden, so the theme cannot be chosen on this surface`
        );

        const before = (await this.readTheme(page)).attr;
        if (before === theme) {
            await this.assertTheme(page, theme, where);
            this.passed(`theme ${theme} at ${where}`, `already ${theme} (data-bs-theme="${theme}")`);
            return;
        }

        await control.click();
        const moved = await page
            .waitForSelector(`${SELECTORS.chatRoot}[data-bs-theme="${theme}"]`, {
                timeout: INTERACTION_TIMEOUT,
            })
            .then(() => true)
            .catch(() => false);
        check(
            moved,
            `${where}: clicking ${SELECTORS.railTheme} did not move the chat root to data-bs-theme="${theme}" (it was "${before}") within ${INTERACTION_TIMEOUT}ms`,
            { hint: "the rail's theme control is the only way a palette is chosen; emulateMedia is not" }
        );

        // Let the write land and any revert show up, then assert the result.
        // `toggleTheme` is optimistic on the attribute and puts it back when
        // /turnstone/chat/theme refuses, so a read taken the same frame as the
        // click would believe a preference the server never accepted.
        await page.waitForTimeout(700);
        const after = await this.assertTheme(page, theme, where);
        check(
            after.attr === theme,
            `${where}: the chat root went back to data-bs-theme="${after.attr}" after the switch to "${theme}" — the server refused the preference write`,
            { hint: "toggleTheme reverts the attribute when /turnstone/chat/theme answers with an error" }
        );

        this.passed(
            `theme ${theme} at ${where}`,
            `clicked the rail control from "${before}" to "${after.attr}", panes ${THEME_FIELD[theme]}`
        );
    }

    /**
     * Choose a theme while a conversation is open, on either width.
     *
     * Above the breakpoint the rail and the thread are side by side, so the
     * control is simply there. On a phone the conversation IS the screen and
     * the rail — with the control in it — is `display: none`, so the panes have
     * to be swapped: `.o_ts_phone_back` to the list (which changes nothing about
     * the session; it keeps polling), click the control, and open the same row
     * again. That is the path a person takes, driven rather than dodged.
     */
    async chooseThemeWithConversationOpen(page, viewport, theme, conversation) {
        const where = `${viewport.name}px`;
        if (await page.locator(SELECTORS.railTheme).isVisible()) {
            await this.selectTheme(page, theme, `${where}, conversation open`);
            return;
        }

        await page.locator(SELECTORS.phoneBack).click();
        await page.waitForSelector(SELECTORS.railTheme, {
            state: "visible",
            timeout: INTERACTION_TIMEOUT,
        });
        await this.selectTheme(page, theme, `${where}, list pane`);

        await page
            .locator(SELECTORS.railRow)
            .filter({ hasText: conversation })
            .first()
            .locator(SELECTORS.railOpen)
            .click();
        await page.waitForSelector(SELECTORS.turn, { timeout: NAV_TIMEOUT });
        await page.waitForTimeout(300);
    }

    // -- screenshots --------------------------------------------------------

    /**
     * Take one screenshot, and refuse to file a blank one.
     *
     * `page.screenshot` happily writes an all-white PNG of a crashed renderer,
     * and that PNG reviews as "fine" for as long as nobody opens it. The check
     * is on the file the person will look at, not on the DOM: PNG bytes above a
     * floor, which no blank or flat-colour frame reaches.
     */
    async shoot(page, name, { label }) {
        // A name is written once per run. Without this, two users sharing a
        // filename silently leave one set of files where sixteen were expected:
        // the run reports sixteen screenshots, the folder holds eight, and the
        // ones that survived are not the ones the summary described. That is
        // the same class of defect as a mislabelled screenshot.
        check(
            !this.shots.some((s) => s.name === name),
            `screenshot name "${name}" was already used in this run — the later one would overwrite it`,
            { taken: this.shots.map((s) => s.name) }
        );

        const file = path.join(this.runDir, `${name}.png`);
        const buffer = await page.screenshot({ path: file, fullPage: false });

        const floor = 5_000;
        check(
            buffer.length > floor,
            `screenshot ${name}.png is ${buffer.length} bytes — that is a blank or flat frame, not evidence`,
            { file, hint: "the page rendered nothing; the DOM assertions above should have caught this first" }
        );

        this.shots.push({ name, file, bytes: buffer.length, label });
        this.log(`    shot  ${name}.png  (${(buffer.length / 1024).toFixed(0)} kB)  ${label}`);
        return buffer;
    }

    // -- surfaces -----------------------------------------------------------

    /**
     * The rail surface: assert the listing really rendered, then shoot it.
     *
     * Runs once per (viewport, theme). At 390 the rail is only on screen while
     * no conversation is open, which is what `openChat` guarantees before this
     * is called — if a conversation were open, `.o_ts_conv_open` hides the rail
     * and this would screenshot the conversation under the rail's file name.
     */
    async captureRail(page, viewport, theme, user) {
        const rows = await page.locator(SELECTORS.railRow).count();
        check(rows > 0, `the rail rendered 0 rows at ${viewport.name}px ${theme}`, {
            hint: "no rows means an empty listing — the screenshot would show an empty rail and prove nothing",
        });

        const names = await page.locator(SELECTORS.railName).allInnerTexts();
        check(
            names.filter((n) => n.trim()).length > 0,
            `rail rows exist but none has a name at ${viewport.name}px ${theme}`
        );

        const groups = await page.locator(".o_ts_rail_group_name").allInnerTexts();
        check(
            groups.length > 0,
            `the rail rendered ${rows} rows but no section headings at ${viewport.name}px ${theme}`
        );

        await this.shoot(page, `${user.name}-rail-${viewport.name}-${theme}`, {
            label: `rail · ${viewport.name}px · ${theme} · ${rows} rows in ${groups.length} groups`,
        });

        this.passed(
            `rail rendered at ${viewport.name}px ${theme}`,
            `${rows} rows, ${groups.length} sections (${groups.join(", ")})`
        );
    }

    /**
     * Open the seeded conversation, once, and leave it open.
     *
     * Clicks the row's own `.o_ts_rail_open` button rather than the row div:
     * that button is the keyboard control and the thing a person actually
     * activates, so the harness exercises the same path a user does. At 390
     * this also flips the root to `o_ts_conv_open` — the phone's "the thread is
     * the screen" state — which is a different layout, not a different page.
     */
    async openConversation(page, viewport, conversation) {
        const row = page
            .locator(SELECTORS.railRow)
            .filter({ hasText: conversation })
            .first();

        check(
            (await row.count()) > 0,
            `no rail row named "${conversation}" — the seeded conversation is missing`,
            { hint: "re-seed with scripts/dev-up.sh --reseed; the seed is what creates it" }
        );

        await row.locator(SELECTORS.railOpen).click();

        try {
            await page.waitForSelector(SELECTORS.turn, { timeout: NAV_TIMEOUT });
        } catch {
            fail(
                `"${conversation}" opened but rendered no turns`,
                { url: page.url(), hint: "an empty transcript is an empty screenshot" }
            );
        }

        // The open session must be the one clicked; otherwise the assertions
        // below would pass against a different conversation than the file name.
        const openName = await page.locator(`${SELECTORS.railRowOn} ${SELECTORS.railName}`).first().innerText().catch(() => null);
        check(
            openName === null || openName.trim() === conversation,
            `the open row is "${openName}", expected "${conversation}"`,
            { hint: "the rail row did not become the active one" }
        );

        await page.waitForTimeout(300);
    }

    /**
     * The conversation surface: assert turns rendered, then shoot it.
     *
     * Also re-asserts which pane is showing, because a 390 conversation shot
     * that silently captured the list would be the exact failure mode the root
     * class exists to prevent.
     */
    async captureConversation(page, viewport, theme, user) {
        const conversation = user.conversation;
        const turns = await page.locator(SELECTORS.turn).count();
        check(turns > 0, `the conversation rendered 0 turns at ${viewport.name}px ${theme}`);

        const rootClass = await page.locator(SELECTORS.chatRoot).getAttribute("class");
        check(
            rootClass.includes("o_ts_conv_open"),
            `the root is "${rootClass}" at ${viewport.name}px — the conversation pane is not the one showing`,
            { hint: "o_ts_conv_open is set by a real open; o_ts_conv_list means the list is what would be screenshotted" }
        );

        check(
            await page.locator(SELECTORS.main).isVisible(),
            `the conversation pane is not visible at ${viewport.name}px ${theme}`
        );

        // The rail is display:none while a phone shows the thread, and it is
        // also where the theme control lives. `chooseThemeWithConversationOpen`
        // walks that path through the real control; above the breakpoint it is
        // just a click.
        await this.chooseThemeWithConversationOpen(page, viewport, theme, conversation);

        const head = await page.locator(SELECTORS.headName).first().innerText().catch(() => "");
        check(
            head.trim() === conversation,
            `the open conversation's header says "${head.trim()}", expected "${conversation}"`
        );

        await this.shoot(page, `${user.name}-conversation-${viewport.name}-${theme}`, {
            label: `conversation · ${viewport.name}px · ${theme} · ${turns} turns`,
        });

        this.passed(
            `conversation rendered at ${viewport.name}px ${theme}`,
            `${turns} turns, header "${head.trim()}"`
        );
    }

    /**
     * The composer hit-test: is the thing a person must type into reachable?
     *
     * `elementFromPoint` at the composer input's centre answers exactly "what
     * would a click land on". It catches the class of defect no screenshot
     * diff shows: a toast, an overlay, a menu or a scrim parked over the input.
     * The centre of the *input*, not of the footer, because the footer has
     * padding a decoration could sit on harmlessly.
     */
    async assertComposerReachable(page, viewport, theme) {
        const input = page.locator(SELECTORS.composerInput);
        check(
            (await input.count()) === 1,
            `expected exactly one composer input at ${viewport.name}px ${theme}, found ${await input.count()}`
        );

        const box = await input.boundingBox();
        check(box !== null, `the composer input has no layout box at ${viewport.name}px ${theme}`);

        const viewport_ = page.viewportSize();
        check(
            box.y >= 0 && box.y + box.height <= viewport_.height + 0.5,
            `the composer sits outside the viewport at ${viewport.name}px (y=${box.y.toFixed(1)}, bottom=${(box.y + box.height).toFixed(1)}, height=${viewport_.height})`,
            { hint: "a composer below the fold is not on screen, and its screenshot would not show it" }
        );

        const centre = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
        const hit = await page.evaluate(
            ({ x, y, composerSel }) => {
                const el = document.elementFromPoint(x, y);
                if (!el) {
                    return { found: false };
                }
                return {
                    found: true,
                    tag: el.tagName,
                    className: typeof el.className === "string" ? el.className : "",
                    inComposer: Boolean(el.closest(composerSel)),
                    // What is on top, described the way a person would see it.
                    text: (el.closest("[class]")?.className || "").toString().slice(0, 80),
                };
            },
            { ...centre, composerSel: SELECTORS.composer }
        );

        check(
            hit.found && hit.inComposer,
            `something is covering the composer at ${viewport.name}px ${theme}: the hit-test at its centre returned ${hit.found ? `<${hit.tag.toLowerCase()} class="${hit.className}">` : "nothing"}`,
            { centre, hit, hint: "expected the composer, or something inside it" }
        );

        this.passed(
            `composer reachable at ${viewport.name}px ${theme}`,
            `hit-test at (${Math.round(centre.x)}, ${Math.round(centre.y)}) returned <${hit.tag.toLowerCase()} class="${hit.className}">`
        );
    }

    // -- the run ------------------------------------------------------------

    /**
     * One user, one viewport: both surfaces, both themes, every assertion.
     *
     * The order matters. The rail shot has to happen while no conversation is
     * open (at 390 the open state hides the rail), so the conversation is
     * opened once, after the rail shots, and every later step keeps it open.
     */
    async captureUserAtViewport(user, viewport) {
        this.log(`  ${user.label} · ${viewport.name}px`);
        const { context, page, console_ } = await this.signIn(user, viewport);

        try {
            // First, before anything is clicked: a dark OS on the page a person
            // lands on must leave the chat light. This is the shipped contract,
            // and the thing the old `emulateMedia` assertion had backwards.
            await this.assertDarkOsDoesNotTheme(page, user);

            // The run leaves each user on `light` (the default the database
            // holds), so a second run starts where the first one did.
            for (const theme of THEMES) {
                await this.selectTheme(page, theme, `${viewport.name}px, rail`);
                await this.captureRail(page, viewport, theme, user);
            }
            await this.selectTheme(page, "light", `${viewport.name}px, rail`);

            await this.openConversation(page, viewport, user.conversation);

            for (const theme of THEMES) {
                await this.captureConversation(page, viewport, theme, user);
                await this.assertComposerReachable(page, viewport, theme);
            }

            // Leave the stored preference at its default, so the next run — and
            // a person who opens the chat afterwards — finds the chat light.
            await this.chooseThemeWithConversationOpen(page, viewport, "light", user.conversation);

            // Nothing above may leave a page error behind: an error in the
            // console is a component that failed to render something, which is
            // exactly what a photo of the rest of the page would hide.
            check(
                console_.length === 0,
                `${console_.length} console error(s) during the run as ${user.login} at ${viewport.name}px`,
                { errors: console_.slice(0, 5) }
            );
        } finally {
            await context.close();
        }
    }

    async run() {
        await this.launch();
        try {
            // Both seeded logins are driven: the admin sees every session and
            // the ordinary user only its own, and "the rail renders" means
            // nothing unless it renders for the person who is not the admin.
            for (const user of [USERS.admin, USERS.user]) {
                for (const viewport of VIEWPORTS) {
                    await this.captureUserAtViewport(user, viewport);
                }
            }
        } finally {
            await this.close();
        }
    }
}

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

/** `artifacts/browser-smoke/<timestamp>/` — local time, filename-safe, sortable. */
function runDirectory() {
    const stamp = new Date()
        .toISOString()
        .replace(/\.\d+Z$/, "Z")
        .replace(/:/g, "-");
    return path.join(REPO_ROOT, "artifacts", "browser-smoke", stamp);
}

async function main() {
    const runDir = runDirectory();
    await mkdir(runDir, { recursive: true });

    const smoke = new Smoke(runDir);

    smoke.log("");
    smoke.log(`browser-smoke  ${BASE_URL}  db=${DB}`);
    smoke.log(`  out   ${path.relative(process.cwd(), runDir) || runDir}`);
    smoke.log("");

    const startedAt = Date.now();
    let failure = null;
    try {
        await smoke.run();
    } catch (error) {
        failure = error;
    }

    // A manifest is written either way: a failed run has to be as traceable as
    // a passing one, or someone finds a folder of PNGs and assumes it passed.
    const summary = {
        ok: !failure,
        url: BASE_URL,
        db: DB,
        startedAt: new Date(startedAt).toISOString(),
        durationMs: Date.now() - startedAt,
        checks: smoke.checks,
        screenshots: smoke.shots.map((s) => ({ name: `${s.name}.png`, bytes: s.bytes, label: s.label })),
        error: failure
            ? { name: failure.name, message: failure.message, detail: failure.detail ?? null }
            : null,
    };
    await writeFile(path.join(runDir, "manifest.json"), `${JSON.stringify(summary, null, 2)}\n`);

    if (failure) {
        smoke.log("");
        smoke.log(`FAILED  ${failure.message}`);
        if (failure.detail) {
            smoke.log("");
            smoke.log("  what the page actually had:");
            for (const line of JSON.stringify(failure.detail, null, 2).split("\n")) {
                smoke.log(`    ${line}`);
            }
        }
        smoke.log("");
        smoke.log(`  ${smoke.checks.length} check(s) passed before this failure.`);
        smoke.log(`  partial evidence (do not trust it): ${path.relative(process.cwd(), runDir) || runDir}`);
        smoke.log("");
        process.exitCode = 1;
        return;
    }

    smoke.log("");
    smoke.log(`PASS  ${smoke.checks.length} checks, ${smoke.shots.length} screenshots`);
    smoke.log(`  ${runDir}`);
    smoke.log("");
}

await main();
