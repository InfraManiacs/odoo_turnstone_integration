/** @odoo-module **/

import { Component, onWillStart, onWillUnmount, useRef, useState, useEffect } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { rpc } from "@web/core/network/rpc";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";
import { user } from "@web/core/user";
import { browser } from "@web/core/browser/browser";
import { renderMarkdown } from "@turnstone_integration/js/markdown";
import { RailMixin, glyphInitial } from "@turnstone_integration/js/turnstone_rail";
import {
    positiveInt,
    readStoredSession,
    rememberOpenSession,
} from "@turnstone_integration/js/turnstone_local_state";

/**
 * What to tell the user when a send does not complete.
 *
 * `rpc()` does not return a body for a call that never finished: it *rejects*,
 * with a `ConnectionLostError` (dropped connection, non-JSON answer) or an
 * `RPCError` (a JSON-RPC error body: an uncaught server exception, an expired
 * session). Both carry something worth showing, so use the most specific part
 * each one has rather than one vague sentence for every failure.
 *
 * Deliberately silent about where the text went: `failedSend` knows whether it
 * went back into the open composer or was held for another session, and says so.
 */
function sendFailureMessage(error) {
    if (error && error.url) {
        // ConnectionLostError: no response at all, which does not say whether
        // the server acted on the request, so do not claim it did or did not.
        return _t("The connection to the server was lost, so this message may not have been sent.");
    }
    // RPCError: `data.message` is the server's own text ("Session expired");
    // `message` is the JSON-RPC short form. `data.debug` is a full traceback
    // and must never be shown to a user.
    const detail = (error && error.data && error.data.message) || (error && error.message);
    return detail
        ? _t("The message could not be sent (%s).", detail)
        : _t("The message could not be sent.");
}

/**
 * What to tell the user when Stop does not go through.
 *
 * Stop's failure used to be the one place the product printed a machine's
 * answer verbatim: `HTTP 501 … {"owner":"unclaimed","detail":"Route is
 * declared so the path shape is fixed; unclaimed implements it."}` (measured
 * in OTI-5947 §3.7), and on a real server `Turnstone returned HTTP <code> for
 * <path>: <body>`. That is the server's account of a request, not an answer to
 * the person who pressed Stop — and `web.NotificationWowl` renders exactly one
 * string with no detail region to fold it behind, so the raw text is kept out
 * of the toast entirely.
 *
 * What stays is the one part a person can usefully repeat — the HTTP status —
 * and the admission that matters: a request that failed, or whose answer was
 * lost, says nothing about whether Turnstone acted on it. So the sentence must
 * not claim the agent stopped; it says it may still be working and what to do.
 * The full raw text goes to the console instead (`failedStop`).
 */
function stopFailureMessage(raw) {
    const text = typeof raw === "string" ? raw : "";
    const status = /\bHTTP (\d{3})\b/.exec(text);
    return status
        ? _t(
              "The agent could not be stopped (HTTP %(status)s). It may still be working — try again.",
              { status: status[1] }
          )
        : _t("The agent could not be stopped. It may still be working — try again.");
}

/**
 * The most specific text a rejected `rpc()` call can offer, or "".
 *
 * A call that never finished does not return a body — it rejects — with a
 * `ConnectionLostError` (no response at all) or an `RPCError` (a JSON-RPC
 * error body). Only the second has anything to say, and its `data.debug` is a
 * full traceback that must never reach a user.
 */
function rpcFailureDetail(error) {
    if (error && error.url) {
        return "";
    }
    return (error && error.data && error.data.message) || (error && error.message) || "";
}

/**
 * The states in which a turn can be in flight — THE list, in one place.
 *
 * Stop used to hang off one string: `state.session.state === 'thinking'` in
 * the template. That made the one control a person needs on a runaway agent
 * vanish in every state that was not exactly that label — a session parked on
 * an approval, and any state the server grew that `_map_state` had not learned
 * yet (OTI-5947 §3.6). This set plus `SETTLED_STATES` below is the single
 * answer; `agentIsWorking` is its only reader.
 *
 * It is deliberately a superset of what Odoo's selection can carry today:
 * `running` currently collapses to `thinking` server-side (`_map_state`), so
 * listing it here costs nothing and means the day that map learns to say
 * `running`, the client already draws Stop for it rather than waiting for a
 * second UI ticket.
 */
const WORKING_STATES = new Set(["thinking", "running", "attention", "busy", "working"]);

/**
 * The states in which no turn can be in flight, whatever else the payload says.
 *
 * These outrank every other signal, and the reason is measured rather than
 * assumed: `activity` is not cleared by every writer. The mock leaves
 * `"Reading invoice lines"` on a session whose state it has just flipped to
 * `idle` after a send (`state.send_turn`), and Odoo's own sync only writes
 * `activity` when a response carries the key (`_detail_vals`). So an `idle`
 * session holding an activity string left over from its last turn is a real
 * shape — and a Stop button beside a header reading "Ready" would be the
 * mirror image of the bug this ticket fixes: an affordance that is not true.
 * `draft` has no workstream yet, `closed` is terminal, and `error` means the
 * last turn has already ended (Retry is the action there).
 */
const SETTLED_STATES = new Set([
    "draft",
    "idle",
    "error",
    "closed",
    "complete",
    "completed",
]);

/**
 * Is the agent working right now? THE predicate — one place, every reader.
 *
 * Both Stop buttons (header and composer), the transcript's in-flow working
 * line and every acknowledgement ask this and nothing else, so the controls and
 * the words cannot disagree about whether a turn is in flight. It takes the
 * session rather than reading `this`, so it can be driven directly by a test
 * (`tests/test_stop_availability.py` extracts and runs this exact function).
 *
 * The order is the whole argument:
 *
 * 1. **a settled state means nothing is in flight**, whatever else the payload
 *    carries — see `SETTLED_STATES` for the measured reason;
 * 2. **a known working state means something is** (`thinking`, `running`,
 *    `attention` for a turn parked on an approval, and the spellings a future
 *    server may use);
 * 3. **anything left is a state this client has not learned**, and there the
 *    server's own `activity` text ("Reading invoice lines") is the evidence
 *    that something is happening now. `activity_state` is an opaque hint —
 *    Odoo's schema declares it as a bare string with no enum (OTI-5947 §1.1) —
 *    so it may add Stop but never remove it. An unfamiliar state carrying
 *    neither is treated as settled: a Stop button over nothing is worse than
 *    none, because it invites a click that cannot do what it says.
 */
function agentIsWorking(session) {
    if (!session) {
        return false;
    }
    const state = String(session.state || "").trim().toLowerCase();
    if (SETTLED_STATES.has(state)) {
        return false;
    }
    if (WORKING_STATES.has(state)) {
        return true;
    }
    const hint = String(session.activity_state || "").trim().toLowerCase();
    return Boolean(String(session.activity || "").trim()) || WORKING_STATES.has(hint);
}

/**
 * Turnstone chat client.
 *
 * Talks only to this module's Odoo controllers, never to Turnstone directly —
 * the API token stays server-side (see controllers/main.py).
 *
 * State lives in Turnstone, not here. Every action round-trips and replaces the
 * local session object with whatever the server returned, so a reply that was
 * rewound or a tool that was denied shows up correctly rather than being merged
 * into a stale local copy.
 */
export class TurnstoneChat extends RailMixin(Component) {
    static template = "turnstone_integration.TurnstoneChat";
    static props = { action: { type: Object, optional: true }, "*": true };

    setup() {
        super.setup();
        this.notification = useService("notification");
        this.action = useService("action");

        this.state = useState({
            loading: true,
            error: null,
            connections: [],
            sessions: [],
            session: null,
            draft: "",
            sending: false,
            showNewForm: false,
            catalog: { skills: [], personas: [], models: [] },
            newSession: { connection_id: null, name: "", skill: "", persona: "", kind: "interactive", model: "" },
            showTools: true,
            children: [],
            showChildren: false,
            // The last send this component made itself, for as long as nothing
            // has replaced it: `{ id, text, deferred, delivered, at }`.
            //
            // Why here and not from the payload: a send that is REFUSED
            // (`queue_full`, `attachments_busy`) raises on the server and comes
            // back as an error, so the refreshing session says
            // `has_queued_message: false` and "nothing waiting behind the turn"
            // reads as "my message went through". What actually happened is
            // "the server would not take it and the text is back in your box"
            // (`failedSend`). This record is the one fact the server cannot
            // give the browser here: WHICH message this browser just sent, and
            // whether the server took it. It is only ever drawn while
            // `has_queued_message` is true and in memory only, i.e. only while
            // it can be true — see `queuedMessage`.
            lastSend: null,
            // A drain this component witnessed: `{ sessionId, deferred, text,
            // seen }`. Drawn for one moment instead of the strip, so the wait
            // ends in a sentence ("delivered") rather than by the strip silently
            // vanishing. In memory on purpose: a reload that never saw the drain
            // says nothing.
            lastQueueDrain: null,
            // Which folded tool runs are open, by run key. Collapsed by default:
            // the whole point of the redesign is that a conversation reads as
            // prose, and the machinery is available rather than in the way.
            openRuns: {},
            // The approval action surface. Closed by default — the in-flow line
            // in the thread is what says a decision is waiting, and the mockup
            // draws that line, not the sheet, as the resting state.
            approvalOpen: false,
            // Which pane a phone is showing: "list" or "conversation". At
            // <=760px the rail and the thread are one screen each, so this IS
            // the navigation between them (the CSS below the phone breakpoint
            // is the only thing that reads it; on a wide screen both panes are
            // side by side and this changes nothing).
            //
            // Component state, for the same reason `openRuns` is: the session
            // is polled every ~2s and the transcript re-renders from the
            // server's copy, so anything the browser owns — a checkbox, a
            // <details>, a CSS :target — would be reset under the reader. A
            // pane the user opened must survive every poll, not one.
            phonePane: "list",
            agents: [],
            mode: "agent",          // "agent" picker, or "custom" full form
            attachments: [],
            uploading: false,
            // Names the action currently in flight, so its button can lock and
            // spin. Without this a slow approve invites a second click, and the
            // second one carries a cycle_id the server has already consumed.
            busy: null,
            adoptWsId: "",
            isManager: false,
            // The chat's own palette: "light" or "dark", from the user's stored
            // preference (`res.users.turnstone_chat_theme`) and changed by the
            // rail's switch. Light until bootstrap answers, so the first paint
            // is never dark by accident — Odoo is light, and the chat matches
            // the chrome around it.
            //
            // NOT read from `prefers-color-scheme`: Odoo 19 has no user theme
            // setting to inherit (see static/src/scss/turnstone_chat.scss and
            // models/res_users.py), and reading the operating system was the
            // bug — a dark desktop painted a dark chat inside light Odoo.
            chatTheme: "light",
            themeBusy: false,
            // Which act of a continuation is in flight, or null when none is.
            // `{ sessionId, step }` — the step is the line of text and the id
            // says which conversation it is about. Both belong in one field:
            // the status is one line about one row, and an id that can drift
            // from its text would draw "Restoring…" on a conversation nobody
            // is restoring. Set by `sendContinuing()` the moment Send is
            // pressed and cleared on every exit, so it can never outlive the
            // request it describes.
            continuing: null,
            // What the last continuation on THIS conversation did, for the
            // notice that says whether the agent was given the whole thread or
            // a summary of it. `{ sessionId, path, condensed, reason, fromName }`
            // — scoped to a row, because it is a fact about one conversation and
            // must not follow the user into another. `fromName` is the name of
            // the conversation the user was in when they pressed Send, recorded
            // before a revive navigates away from it.
            lastContinuation: null,
        });

        // Rendered markdown is cached per message id + body so a poll that
        // changes nothing does not re-parse the whole transcript every 2s.
        this._mdCache = new Map();

        // The grouped transcript for the last body list seen, so a 2s poll that
        // changes nothing does not rebuild (or re-key) the whole conversation.
        // Rebuilding is cheap; re-keying is not — a new run key every poll would
        // close every panel the user had opened.
        this._blocks = null;
        this._blocksSig = null;

        // localStorage is the only place this survives a reload, and it is
        // namespaced by the signed-in user (see `storageKey` in
        // turnstone_local_state.js, which owns the format).
        this.storage = browser.localStorage;
        this.uid = user.userId;

        this.threadRef = useRef("thread");
        this.pollHandle = null;
        // The keepalive is its OWN timer, deliberately not `pollHandle` and not
        // a resumed poll: a hidden tab must stay off the 2s loop (no transcript
        // replace, no token spend, nothing to re-render) while the workstream
        // is still touched often enough never to idle out. Decision 004: one
        // cheap read a minute, and the 2s poll stays stopped.
        this.heartbeatHandle = null;
        this.heartbeatInterval = 60000;  // 60s, well inside the 120 min idle window
        // Set by `onWillUnmount`, and checked at BOTH places that arm a timer
        // for this pane (`maybePoll()` and `startHeartbeat()`) before either
        // one calls `setTimeout`. Why a flag rather than trusting the two
        // `clearTimeout`s: `heartbeat()` sets `heartbeatHandle = null` at its
        // ENTRY and re-arms in its own `finally`, so while a beat's GET is in
        // flight there is no armed timer to clear — teardown then clears
        // nothing, and the in-flight `finally` re-arms a component that no
        // longer has a DOM, a state worth reading, or a user. 60s later that
        // beat's GET would fire, and its own `finally` would re-arm again: a
        // one-GET-a-minute loop against a session nobody is viewing, from a
        // tab that is not even hidden on purpose (OTI-6008; reproduced in a
        // real browser by `artifacts/oti6004/teardown-race-probe.mjs`).
        //
        // The same interleaving exists on the visible side — a `tick()` whose
        // sync is in flight when the pane unmounts also reaches its `finally`
        // and calls `maybePoll()` — so the flag guards that timer as well.
        // "No timer may outlive the component" is one fact, checked at the
        // two arming sites rather than at each of the fifteen stopping ones.
        this._destroyed = false;
        this.pollInterval = 2000;   // while a turn is in flight
        this.idleInterval = 6000;   // while idle, so external changes still show
        this.inFlight = false;
        this.consecutiveFailures = 0;
        // Where the tab actually IS, not where it was the last time a change
        // was announced: a pane that mounts in a background tab (a link opened
        // behind the current page) never sees a `visibilitychange`, and
        // assuming visible would start the 2s poll in the one place it must
        // not run.
        this.hidden = document.hidden;
        // Where "back" goes, so descending into a subagent and returning is one
        // click rather than hunting the parent in the sidebar.
        this.navStack = [];
        // Failed sends whose session was no longer open when the failure landed
        // (see restoreDraft / pickUpPendingDraft).
        this._pendingDrafts = new Map();
        // Closes the stop-failure notice currently on screen, or null. The
        // stylesheet centres that notice on the viewport midline, which is clear
        // of the header and the composer for ONE notice; closing the previous
        // one on the way in is what keeps it one (see `failedStop`).
        this._stopFailureClose = null;

        // A background tab should not keep polling, but coming back to it
        // should feel instant rather than waiting out the next interval — and
        // going away must not let the workstream idle out, so the poll is
        // swapped for the keepalive rather than stopped outright.
        this.onVisibility = () => {
            this.hidden = document.hidden;
            if (this.hidden) {
                this.stopPolling();
                this.startHeartbeat();
            } else {
                this.stopHeartbeat();
                this.stopPolling();
                this.tick();
            }
        };
        document.addEventListener("visibilitychange", this.onVisibility);

        // A closing tab takes the pane down without unmounting it in every
        // browser, so this is the one teardown signal `onWillUnmount` may not
        // get: `pagehide` fires on a close and on a navigation away. Nothing
        // may keep touching a workstream on behalf of a tab that is gone, so the
        // beat stops here.
        //
        // `browser.addEventListener` rather than `window.addEventListener`: it
        // IS `window`'s, bound, and it is the seam Odoo provides so a component
        // that binds to the window can be driven in a test without one. Same
        // reason `this.storage = browser.localStorage` above.
        //
        // `persisted` distinguishes the two kinds of leaving. True means the
        // page went into the back/forward cache: its timers are SUSPENDED, not
        // destroyed, and they resume on restore — so the heartbeat is left
        // alone and keeps working when the user presses Back. Stopping it there
        // would quietly reintroduce the idle timeout this ticket exists to
        // remove, in the one path where no action ever re-arms it.
        this.onPageHide = (event) => {
            if (!event.persisted) {
                this.stopHeartbeat();
            }
        };
        browser.addEventListener("pagehide", this.onPageHide);

        onWillStart(async () => {
            await this.bootstrap();
            // Keep the sidebar live even before a session is opened, so a job
            // that starts elsewhere shows up without a manual reload.
            this.maybePoll();
            // An explicit request wins (the Sessions list, an agent form): the
            // user is jumping somewhere on purpose. Otherwise reopen what this
            // user was last looking at, so Agent Chat does not greet them with
            // an empty screen and a pile of identically named rows.
            const requested = this.props.action?.params?.session_id;
            if (requested) {
                await this.openSession(requested);
            } else {
                await this.restoreSession();
            }
        });

        onWillUnmount(() => {
            // First, before the clears: a beat whose GET is already in flight
            // is not holding an armed timer, so `stopHeartbeat()` cannot see
            // it. The flag is what that in-flight `finally` reads before it
            // re-arms — see `startHeartbeat()` and `_destroyed` in `setup()`.
            this._destroyed = true;
            this.stopPolling();
            this.stopHeartbeat();
            document.removeEventListener("visibilitychange", this.onVisibility);
            browser.removeEventListener("pagehide", this.onPageHide);
            if (this._drainTimer) {
                clearTimeout(this._drainTimer);
                this._drainTimer = null;
            }
        });

        // Keep the newest turn in view, but only when the transcript actually
        // grew — otherwise every poll yanks the scroll position back down while
        // someone is reading earlier output.
        // Scroll on new turns AND when the last turn grows — an agent's final
        // message arrives in one poll as a large block, which would otherwise
        // land below the fold.
        useEffect(
            (count, lastLen, state) => {
                const sig = `${count}:${lastLen}:${state}`;
                if (sig !== this._lastSig) {
                    this._lastSig = sig;
                    this.scrollToBottom();
                }
            },
            () => {
                const msgs = this.threadMessages;
                return [
                    msgs.length,
                    msgs.length ? (msgs[msgs.length - 1].body || "").length : 0,
                    this.state.session?.state ?? "",
                ];
            }
        );
    }

    // -- data ----------------------------------------------------------------

    async bootstrap() {
        const res = await rpc("/turnstone/bootstrap", {});
        if (res.error) {
            this.state.error = res.error;
            this.state.loading = false;
            return;
        }
        this.state.connections = res.connections || [];
        this.state.agents = res.agents || [];
        // With no saved agents there is nothing to pick, so go straight to the
        // full form rather than showing an empty chooser.
        this.state.mode = this.state.agents.length ? "agent" : "custom";
        this.state.sessions = res.sessions || [];
        this.syncRailGroups(res);
        this.state.showTools = res.show_tool_calls !== false;
        this.state.isManager = !!res.is_manager;
        // Applied before the first transcript renders, and re-applied on every
        // bootstrap: the attribute lives on the chat root, so the token blocks
        // in the stylesheet take over from the moment it is set.
        this.state.chatTheme = res.chat_theme === "dark" ? "dark" : "light";
        this.idleInterval = Math.max(this.pollInterval * 3, 5000);
        this.pollInterval = res.poll_interval || 2000;
        this.state.newSession.connection_id =
            (this.state.connections.find((c) => c.is_default) || this.state.connections[0])?.id ??
            null;
        this.state.loading = false;
    }

    async openSession(sessionId, { push = false, silent = false, show = true } = {}) {
        if (push && this.state.session && this.state.session.id !== sessionId) {
            this.navStack.push({ id: this.state.session.id, name: this.state.session.name });
        }
        // Opening a conversation is what "open" means on a phone: the panes
        // swap here, before the round-trip, so the sheet is already gone and
        // the tap feels answered. A restore the user did not ask for passes
        // `show: false` and leaves the list on screen — landing on a phone
        // with yesterday's thread over the list would hide the thing the
        // person came to do.
        if (show) {
            this.state.phonePane = "conversation";
        }
        this.stopPolling();
        const res = await rpc("/turnstone/session/get", { session_id: sessionId, sync: true });
        if (res.error) {
            if (silent) {
                // A restore the user did not ask for must not toast: the
                // caller decides what to do next.
                return false;
            }
            this.fail(res.error);
            return false;
        }
        this.state.session = res.session;
        this.loadChildren();
        await this.loadAttachments();
        this.maybePoll();
        // One call: the pointer and the top of the Recents ring are the same
        // fact, so `openSession` does not remember the session twice.
        this.rememberSession();
        this.pickUpPendingDraft(this.state.session.id);
        // A send made in another tab (or a drain that happened while this one
        // was away) is not this component's to narrate: drop the record so the
        // strip cannot claim text that was never typed here.
        if (this.state.lastSend && this.state.lastSend.sessionId !== this.state.session.id) {
            this.state.lastSend = null;
        }
        return true;
    }

    // -- what this browser remembers --------------------------------------

    /**
     * Remember the open session, so reopening Agent Chat (a reload, or the
     * menu) lands on the same conversation instead of a blank screen.
     *
     * The pointer and the Recents ring are one write (see
     * `rememberOpenSession`): the session being restored and the top of the
     * Recents list are the same fact, and storing them separately is how they
     * drift. The configured agent is stored next to the session because it is
     * the fallback key: every session of one agent is filed under that agent's
     * name (see `session_new_from_agent`), so once the stored row is gone the
     * conversation the user meant is the newest session of that same agent.
     *
     * This runs on every `tick()` — that is, every 2 seconds — so the write has
     * to be a no-op when nothing changed. `rememberOpenSession` answers
     * `changed: false` for exactly that case and touches no storage; a ring
     * that restamped itself every poll would also re-render the Recents section
     * every two seconds, which is the thinking-panel bug again.
     */
    rememberSession() {
        const s = this.state.session;
        if (!s) {
            return;
        }
        const { recents, changed } = rememberOpenSession(this.uid, this.storage, {
            sessionId: s.id,
            agentId: positiveInt(s.agent_id),
            agentName: s.agent_name || null,
            connectionId: positiveInt(s.connection_id),
        });
        if (!changed) {
            return; // polling this same session again: nothing to write
        }
        // The rail draws its Recents section from this, so it has to hear about
        // the new entry. Assigned whole (not in place) so OWL sees the change;
        // `rail.recents` is its own `useState`, apart from the polled state, so
        // this write can never reset a field the 2s poll owns.
        this.rail.recents = recents;
    }

    /**
     * Forget the remembered session — there is no longer one to reopen.
     *
     * The ring is kept: closing a conversation means "do not reopen this on the
     * next load", not "pretend I never had it". A closed session keeps its
     * transcript and is only hidden from the list, so Recents is still the
     * right place to find it.
     */
    forgetSession() {
        const { recents } = rememberOpenSession(this.uid, this.storage, null);
        this.rail.recents = recents;
    }

    /**
     * Reopen what this user was last looking at, on mount.
     *
     * Resolution order, worst case last:
     *   1. the stored session, if the server still has it (a closed session
     *      too — it keeps its transcript, it is only hidden from the sidebar);
     *   2. the newest listed session with the remembered agent;
     *   3. the newest listed session at all;
     *   4. the empty state.
     *
     * The stored id is dropped in favour of whatever step 2 finds, so the next
     * reload starts from there. Nothing on this path toasts or reports an
     * error: a stored id that no longer exists is expected (the row was
     * deleted, or the server's mirror was rebuilt), not something the user has
     * to dismiss before they can chat. A transient failure lands them on the
     * newest session of the same agent rather than an empty screen, which is
     * the better of the two — the pointer is a convenience, not data.
     */
    async restoreSession() {
        if (this.state.error) {
            return; // bootstrap already failed and said so; do not pile on
        }
        const stored = readStoredSession(this.uid, this.storage);
        if (!stored) {
            return;
        }
        if (await this.openSession(stored.sessionId, { silent: true, show: false })) {
            return;
        }
        const fallback = this.fallbackSession(stored);
        if (!fallback) {
            this.forgetSession();
            return;
        }
        // Opening the fallback remembers it, replacing the pointer that failed.
        if (!(await this.openSession(fallback.id, { silent: true, show: false }))) {
            this.forgetSession();
        }
    }

    /**
     * The session to reopen when the remembered one is gone.
     *
     * Candidates come only from this user's listing, which the server already
     * limits by record rules: nothing here can reach another user's session.
     * Subagents are skipped — the row nested under its parent is not what
     * "reopen my chat" means — and a session with a workstream beats a draft,
     * because a draft has no conversation to restore.
     */
    fallbackSession(stored) {
        const rows = (this.state.sessions || []).filter((s) => !s.parent_ws_id);
        const named = stored.agentName || stored.agentId
            ? rows.filter(
                  (s) =>
                      (stored.agentId && s.agent_id === stored.agentId) ||
                      (stored.agentName && s.name === stored.agentName)
              )
            : [];
        const pool = named.length ? named : rows;
        return pool.find((s) => s.ws_id) || pool[0] || null;
    }

    /**
     * Subagents, read off the synced session rather than fetched separately.
     *
     * They are persisted server-side during sync precisely because Turnstone's
     * live feed drops a child once it finishes — fetching live here would make
     * the panel count up and then empty itself.
     */
    loadChildren() {
        const s = this.state.session;
        this.state.children = (s && s.subagents) || [];
        if (this.state.children.length) {
            this.state.showChildren = true;
        }
    }

    /**
     * Keep the view live for as long as it is open.
     *
     * Polling only while the agent is "thinking" is not enough: an approval can
     * land, a subagent can finish, a scheduled job can move, or someone can
     * steer the same session from the Turnstone console — all while this session
     * reads as idle. So the loop runs continuously and only changes pace.
     *
     * Turnstone does expose SSE, but the API token must stay server-side, so
     * streaming would mean holding an Odoo worker open per viewer. Adaptive
     * polling through the existing proxy is the honest trade here.
     */
    pollDelay() {
        const s = this.state.session;
        if (!s) {
            return this.idleInterval;
        }
        if (s.state === "thinking") {
            return this.pollInterval;        // mid-turn: keep up with output
        }
        if (s.state === "attention") {
            return this.pollInterval * 2;    // someone is being waited on
        }
        if (s.state === "closed") {
            return 0;                        // nothing more will happen
        }
        return this.idleInterval;            // idle, but still watch for changes
    }

    maybePoll() {
        if (this._destroyed) {
            // The pane is gone. A `tick()` whose sync was in flight when it
            // unmounted reaches here from its own `finally`, and arming the
            // poll now would be the same post-teardown timer the beat's case
            // is: nothing to render into, nothing to watch.
            return;
        }
        // The visible loop only: `maybePoll()` runs after every action, and a
        // keepalive whose timer was re-armed on each one would let the interval
        // slip further and further apart — the beat's rate must be the interval,
        // not the interval plus whatever happened before it. `stopPolling()` is
        // the one that stops both timers ("nothing is watching any more").
        this.clearPollHandle();
        if (this.hidden) {
            // The visible loop stays stopped, and the keepalive takes over: a
            // tab nobody is looking at must still touch the workstream (or it
            // idles out and the next read 404s) but must not run the 2s poll.
            this.startHeartbeat();
            return;  // resumed by the visibilitychange handler
        }
        this.stopHeartbeat();
        const delay = this.pollDelay();
        if (!delay) {
            return;
        }
        this.pollHandle = setTimeout(() => this.tick(), delay);
    }

    async tick() {
        if (this.hidden) {
            return this.maybePoll();
        }
        if (!this.state.session) {
            // No session open: keep the sidebar current, so work started
            // elsewhere (a schedule, another tab) appears on its own.
            await this.refreshSidebar();
            // The remembered session is usually already open. When it is not,
            // it is because a restore found nothing and the empty state was
            // shown deliberately — so do not keep retrying it on every tick.
            return this.maybePoll();
        }
        if (this.inFlight) {
            // A slow sync must not stack requests behind itself.
            return this.maybePoll();
        }
        this.inFlight = true;
        try {
            const res = await rpc("/turnstone/session/get", {
                session_id: this.state.session.id,
                sync: true,
            });
            if (res.error) {
                this.consecutiveFailures++;
                // Transient server or network trouble should not clear the
                // conversation or spam a toast on every tick.
                if (this.consecutiveFailures >= 3) {
                    this.fail(res.error);
                    this.consecutiveFailures = 0;
                }
                return;
            }
            this.consecutiveFailures = 0;
            this.observeQueue(this.state.session, res.session);
            this.state.session = res.session;
            this.loadChildren();
            this.rememberSession();
            await this.refreshSidebar();
        } finally {
            this.inFlight = false;
            this.maybePoll();
        }
    }

    /**
     * Notice that the queue drained, so the wait can end in a sentence.
     *
     * Called with the payload the poll just replaced, and the one that replaced
     * it, for the SAME conversation. The flag is the drain: the sync clears it
     * only on positive evidence that no turn is in flight
     * (`_queue_vals` / `_state_in_flight` — `idle`, `error`, `closed`, `draft`,
     * or an `ok` send). Nothing here decides that; it only observes it, so a
     * stuck badge is still impossible — the strip is drawn from the flag, and
     * this note is drawn instead of it.
     *
     * "Did the message arrive?" cannot be answered by the API (§4 of
     * `architecture/queued-message-state.md`), so the one check that IS
     * possible is made: is the text in the transcript now? When it is, say so —
     * that is real evidence the merge happened. When it is not, say that it is
     * not, rather than claiming delivery. A merged interjection is found by its
     * words being a substring of the merged row, not by an id, because the
     * merged row's id is not the one the sender holds.
     */
    observeQueue(before, after) {
        if (!before || !after || before.id !== after.id) {
            return;
        }
        if (!before.has_queued_message || after.has_queued_message) {
            return;
        }
        const last = this.state.lastSend;
        const own =
            last && last.sessionId === after.id && last.queued ? last.text : "";
        const needle = (own || "").slice(0, 64).trim();
        const seen = !!needle &&
            (after.messages || []).some(
                (m) => m.role === "user" && (m.body || "").includes(needle)
            );
        this.state.lastQueueDrain = {
            sessionId: after.id,
            deferred: !!before.queued_deferred,
            text: own,
            seen,
        };
        // A confirmation is worth a moment, not a permanent line: left alone it
        // would be the stuck badge this ticket exists to avoid, one slot over,
        // and it would hide the composer's own hints forever. Cleared on a
        // timer, on the next send (`send()`), and on unmount.
        if (this._drainTimer) {
            clearTimeout(this._drainTimer);
        }
        this._drainTimer = setTimeout(() => {
            this._drainTimer = null;
            this.state.lastQueueDrain = null;
        }, 20000);
        // The strip and the note are two halves of one answer; keeping the send
        // record after the drain is how a REFUSED follow-up's text gets redrawn
        // under a new queue (see `queuedMessage`).
        if (last && last.sessionId === after.id) {
            this.state.lastSend = null;
        }
    }

    /** Stop the visible poll's timer ONLY — the keepalive has its own. */
    clearPollHandle() {
        if (this.pollHandle) {
            clearTimeout(this.pollHandle);
            this.pollHandle = null;
        }
    }

    /**
     * Stop watching this conversation — the poll AND the keepalive.
     *
     * One call, both timers, because "nothing is watching any more" is one
     * fact: two ways to say it is how one of the two gets forgotten, and a
     * keepalive against a session nobody is looking at is exactly what decision
     * 004 forbids. Fifteen places stop the poll; none of them has to know about
     * the heartbeat. `maybePoll()` is the caller that re-arms it straight
     * afterwards, when the tab is hidden — and it clears only the poll handle,
     * so a beat already running is not restarted.
     */
    stopPolling() {
        this.clearPollHandle();
        this.stopHeartbeat();
    }

    /**
     * Keep the workstream alive while the tab is hidden — one cheap read a minute.
     *
     * Why this exists at all: `visibilitychange` used to stop the poll outright
     * and `tick()` returns immediately while hidden, so a backgrounded chat
     * touched the workstream never. It idled past Turnstone's workstream idle
     * window (and any proxy's) and the next read answered 404 — the same 404
     * `_record_remote_gone` treats as a statement about the session. Decision
     * 004 keeps the connection alive with a slow read-only beat instead of
     * resuming the 2s poll, so a hidden tab costs one GET a minute and **no
     * model tokens**: nothing is sent, cancelled or approved.
     *
     * Its own timer — never `pollHandle` — because the two facts are different:
     * "show me what changed" (the poll, which renders) and "prove I am still
     * here" (the beat, which must not). Two timers is what lets the poll stay
     * stopped while the beat runs; one shared handle would make stopping the
     * poll stop the keepalive, which is the original bug.
     */
    startHeartbeat() {
        if (this._destroyed) {
            // A beat that was mid-flight when the pane was torn down lands
            // here from its own `finally` — the one caller `stopHeartbeat()`
            // cannot cover, because an in-flight beat holds no armed timer.
            // Re-arming now is a keepalive for a component that no longer
            // exists: a GET a minute, forever, against a session nobody is
            // looking at (OTI-6008).
            return;
        }
        const s = this.state.session;
        if (!this.hidden || !s || s.state === "closed") {
            // Visible: the poll owns the traffic. No session: nothing to keep
            // alive. Closed: nothing more will happen (`pollDelay()` says the
            // same thing about the poll).
            this.stopHeartbeat();
            return;
        }
        if (this.heartbeatHandle) {
            // One timer, never restarted: `maybePoll()` runs after every action
            // and every poll, so re-arming here would let a busy second delay
            // the beat indefinitely — the rate must be the interval, not the
            // interval plus whatever happened before it.
            return;
        }
        this.heartbeatHandle = setTimeout(() => this.heartbeat(), this.heartbeatInterval);
    }

    /** One keepalive beat: read the session, touch nothing else. */
    async heartbeat() {
        this.heartbeatHandle = null;
        const open = this.state.session;
        if (!open) {
            return;  // closed while the beat was in flight
        }
        try {
            const res = await rpc("/turnstone/session/get", {
                session_id: open.id,
                // `sync: true` is the point: only a syncing read actually asks
                // Turnstone for the detail, which is the request that keeps the
                // workstream from idling out. A read of the local mirror would
                // be a no-op on the wire and keep nothing alive.
                sync: true,
            });
            // The response is read for its ERROR and otherwise DROPPED. This is
            // the whole design, not an omission:
            //
            // * the beat exists to touch the workstream, not to refresh the
            //   view — the user is not looking at it;
            // * `res.session` is a full detail with the transcript in it, and
            //   replacing the session with it rewrites `threadMessages`, which
            //   is the scroll effect's key. A hidden tab would then come back
            //   scrolled to the bottom of a conversation the reader had
            //   scrolled up in (decision 004's gotcha);
            // * even the header is not worth writing: `state` is in that same
            //   scroll signature, and a beat that happens to see the turn
            //   finish would fire the effect from a tab nobody is watching.
            //   The next visible `tick()` replaces the entire payload properly,
            //   within one poll interval of the user coming back.
            if (res.error) {
                return;
            }
        } catch (error) {
            // A beat that fails says nothing to the user: it is not a request
            // they made, and a toast every minute from a background tab is
            // worse than the idle timeout it is preventing. The next beat
            // tries again; the visible poll narrates a real outage when the
            // user comes back.
        } finally {
            // Re-arm only while the tab is still hidden. On return the
            // visibilitychange handler has already stopped the beat and started
            // the poll, and this must not restart it behind that decision.
            if (this.hidden) {
                this.startHeartbeat();
            }
        }
    }

    stopHeartbeat() {
        if (this.heartbeatHandle) {
            clearTimeout(this.heartbeatHandle);
            this.heartbeatHandle = null;
        }
    }

    async refreshSidebar() {
        const res = await rpc("/turnstone/bootstrap", {
            current_session_id: this.state.session?.id,
        });
        if (!res.error) {
            this.state.sessions = res.sessions || [];
            this.syncRailGroups(res);
        }
    }

    /**
     * Sidebar rows, with subagents nested under the parent they belong to.
     *
     * A subagent opened from the panel is a session like any other, but showing
     * it as a flat peer of its own parent loses the only thing that explains
     * why it exists.
     */
    get sessionTree() {
        const rows = this.state.sessions || [];
        const byWs = new Map(rows.filter((r) => r.ws_id).map((r) => [r.ws_id, r]));
        const kids = new Map();
        const roots = [];
        for (const r of rows) {
            if (r.parent_ws_id && byWs.has(r.parent_ws_id)) {
                if (!kids.has(r.parent_ws_id)) {
                    kids.set(r.parent_ws_id, []);
                }
                kids.get(r.parent_ws_id).push(r);
            } else {
                roots.push(r);
            }
        }
        const out = [];
        const walk = (row, depth) => {
            out.push({ ...row, depth });
            for (const k of kids.get(row.ws_id) || []) {
                walk(k, depth + 1);
            }
        };
        roots.forEach((r) => walk(r, 0));
        return out;
    }

    /** Choosing from the sidebar is a jump, not a descent. */
    async pickSession(sessionId) {
        this.navStack = [];
        await this.openSession(sessionId);
    }

    // -- the phone's two panes -------------------------------------------

    /**
     * The phone's back control: from the conversation to the list.
     *
     * Deliberately NOT `goBack()`, which walks the subagent nav stack back to a
     * parent conversation, and NOT `Close`, which ends the session on the
     * server. A phone needs a way out of the thread that changes nothing about
     * it: the session stays open, keeps polling, and is exactly where it was
     * when the list is tapped back into it.
     *
     * Also not `openSession()` again: returning to the list must not re-fetch,
     * re-sync or move the open session, or "back" would be a reload.
     */
    showList() {
        this.state.phonePane = "list";
    }

    /**
     * The class on the root that says which phone pane is showing.
     *
     * One class, not a class per pane: the stylesheet's phone block is the only
     * place that decides what it means, so a wide screen and a phone share one
     * DOM tree and one template. Above the breakpoint the class is inert —
     * both panes are side by side there, as they always were.
     *
     * The conversation is only ever "showing" when there is one to show. That
     * is what keeps a phone out of a dead end: the empty pane has no back
     * control (it has no session header), so `phonePane` alone must never be
     * able to hide the list behind nothing. A closed session, a failed open
     * and the very first render all fall back to the list for free.
     */
    get phonePaneClass() {
        const showing = this.state.phonePane === "conversation" && !!this.state.session;
        return showing ? "o_ts_conv_open" : "o_ts_conv_list";
    }

    /** Back to the session we came from, or to this one's parent. */
    async goBack() {
        const target = this.backTarget;
        if (!target) {
            return;
        }
        this.navStack.pop();
        await this.openSession(target.id, { push: false });
    }

    // -- the chat's own palette -------------------------------------------

    /**
     * `data-bs-theme` for the chat root.
     *
     * The stylesheet declares the light tokens unconditionally and the dark
     * ones under `[data-bs-theme="dark"]`, so the whole switch is this one
     * attribute — there is no per-rule colour to change, and a token the dark
     * palette forgets cannot fall back to a light value.
     *
     * Set on `.o_turnstone_chat` itself, never on `html`: this module's palette
     * must not repaint Odoo's chrome around the chat, and an ancestor attribute
     * would also be picked up by anything else in the backend that honours it.
     */
    get chatThemeAttr() {
        return this.state.chatTheme === "dark" ? "dark" : "light";
    }

    /**
     * Switch the chat between light and dark, for this user, on the server.
     *
     * The attribute moves first, so the click is answered on the same frame —
     * a palette that waits for a round-trip feels broken. If the write fails the
     * attribute goes back and the server's own words are shown: a preference
     * that only existed until the next reload would be worse than no switch.
     *
     * Deliberately not optimistic about the *stored* value: `state.chatTheme`
     * follows the server's answer, so two tabs cannot disagree about what the
     * next reload will show.
     */
    async toggleTheme() {
        if (this.state.themeBusy) {
            return;
        }
        const before = this.state.chatTheme;
        const next = before === "dark" ? "light" : "dark";
        this.state.themeBusy = true;
        this.state.chatTheme = next;
        try {
            const res = await rpc("/turnstone/chat/theme", { theme: next });
            if (res && res.error) {
                this.state.chatTheme = before;
                this.notification.add(res.error, {
                    type: "danger",
                    title: _t("Turnstone"),
                });
                return;
            }
            this.state.chatTheme = res && res.theme === "dark" ? "dark" : "light";
        } catch (error) {
            this.state.chatTheme = before;
            const detail =
                (error && error.data && error.data.message) || (error && error.message);
            this.notification.add(
                detail
                    ? _t("The theme could not be saved (%(detail)s).", { detail })
                    : _t("The theme could not be saved."),
                { type: "danger", title: _t("Turnstone") }
            );
        } finally {
            this.state.themeBusy = false;
        }
    }

    get backTarget() {
        if (this.navStack.length) {
            return this.navStack[this.navStack.length - 1];
        }
        const s = this.state.session;
        if (s && s.parent_session_id) {
            return { id: s.parent_session_id, name: s.parent_name };
        }
        return null;
    }

    /**
     * Is the agent working right now? THE predicate — one place, every reader.
     *
     * Both Stop buttons (header and composer) and the in-flow "working" line
     * ask this and nothing else, so the controls and the transcript cannot
     * disagree about whether a turn is in flight.
     *
     * The order is the whole argument, and it is the same wherever it is
     * quoted:
     *
     * 1. **a settled state means nothing is in flight**, whatever else the
     *    payload carries — see `SETTLED_STATES` for the measured reason;
     * 2. **a known working state means something is** (`thinking`, `running`,
     *    `attention` for a turn parked on an approval, and the two spellings a
     *    future server may use);
     * 3. **anything left is a state this client has not learned**, and there the
     *    server's own `activity` text ("Reading invoice lines") is the evidence
     *    that something is happening now. `activity_state` is an opaque hint
     *    (OTI-5947 §1.1), so it may add Stop but never remove it. An unfamiliar
     *    state carrying neither is treated as settled: a Stop button over
     *    nothing is worse than none, because it invites a click that cannot do
     *    what it says.
     */
    get agentIsWorking() {
        return agentIsWorking(this.state.session);
    }

    /**
     * Does the transcript draw its in-flow "working now" line?
     *
     * Narrower than `agentIsWorking` on purpose, and the difference is the
     * approval: a session parked on a pending tool call already has a card in
     * the thread saying "Waiting for your go-ahead" with the tool and its
     * arguments. A breathing dot above it saying "Working…" would describe a
     * turn that is not running — it is waiting for the reader. So the line is
     * for work that has no surface of its own: `thinking`/`running`, and an
     * unfamiliar state the server is currently describing.
     */
    get showLiveWell() {
        const s = this.state.session;
        if (!s || !this.agentIsWorking || this.pendingApproval) {
            return false;
        }
        const state = String(s.state || "").trim().toLowerCase();
        if (WORKING_STATES.has(state) && state !== "attention") {
            return true;
        }
        // Unfamiliar state: the server's own `activity` is the only evidence
        // that anything is happening, and it is exactly what the line shows.
        return Boolean(String(s.activity || "").trim());
    }

    /**
     * What the working bar says, in one sentence.
     *
     * `activity` first: the server's own words are the only text that says
     * *what* is happening. With none, the state's own label rather than a
     * generic "Working…", because the header above the thread uses that label
     * and two words for one condition is how a person starts wondering whether
     * they are describing the same thing. An approval-parked session therefore
     * reads "Waiting for you" in both places, with Stop beside it, instead of
     * claiming it is working while it is in fact waiting for the reader.
     */
    get workingLine() {
        const s = this.state.session;
        const activity = String(s?.activity || "").trim();
        if (activity) {
            return activity;
        }
        const state = String(s?.state || "").trim().toLowerCase();
        return WORKING_STATES.has(state) ? this.stateLabel(state) : _t("Working…");
    }

    /**
     * Run an action with its button locked.
     *
     * Every one of these round-trips to Turnstone and can take seconds. A
     * button that still looks clickable during that time WILL be clicked again,
     * and for approvals the second click carries a spent cycle_id and comes
     * back HTTP 409 "stale cycle_id" — an alarming error for something that
     * actually worked the first time.
     */
    async withBusy(name, fn) {
        if (this.state.busy) {
            return;
        }
        this.state.busy = name;
        try {
            return await fn();
        } finally {
            this.state.busy = null;
        }
    }

    fail(message) {
        this.state.sending = false;
        this.stopPolling();
        this.notification.add(message, { type: "danger", title: _t("Turnstone") });
    }

    // -- actions -------------------------------------------------------------

    async toggleNewForm() {
        this.state.showNewForm = !this.state.showNewForm;
        if (this.state.showNewForm && this.state.newSession.connection_id) {
            const res = await rpc("/turnstone/catalog", {
                connection_id: this.state.newSession.connection_id,
            });
            if (res.error) {
                return this.fail(res.error);
            }
            this.state.catalog = {
                skills: res.skills || [],
                personas: res.personas || [],
                models: res.models || [],
            };
        }
    }

    /**
     * Follow the skill's own kind when one is picked.
     *
     * Turnstone tags every skill interactive or coordinator, and getting this
     * wrong does not fail loudly: ask an interactive session to fan out and it
     * has no spawn_* tools, so it explains that it cannot delegate and quietly
     * does the work itself in one session. That is a worse outcome than an
     * error, because it looks like it worked.
     */
    /**
     * Skills Turnstone will actually expose to the selected kind.
     *
     * Offering a coordinator skill to an interactive session is how you get a
     * silent failure, so it is simply not in the list.
     */
    get skillChoices() {
        const kind = this.state.newSession.kind;
        return (this.state.catalog.skills || []).filter(
            (s) => !s.kind || s.kind === "any" || s.kind === kind
        );
    }

    get personaChoices() {
        const kind = this.state.newSession.kind;
        return (this.state.catalog.personas || []).filter(
            (p) => !p.applies_to_kinds || p.applies_to_kinds.includes(kind)
        );
    }

    /** Clear a skill that the new kind would not accept. */
    onKindChange() {
        if (!this.skillChoices.some((s) => s.name === this.state.newSession.skill)) {
            this.state.newSession.skill = "";
        }
        if (!this.personaChoices.some((p) => p.name === this.state.newSession.persona)) {
            this.state.newSession.persona = "";
        }
        if (this.state.newSession.kind === "coordinator") {
            this.state.newSession.model = "";
        }
    }

    onSkillChange() {
        const skill = this.state.catalog.skills.find(
            (s) => s.name === this.state.newSession.skill
        );
        if (skill && (skill.kind === "coordinator" || skill.kind === "interactive")) {
            this.state.newSession.kind = skill.kind;
        }
    }

    /** Start from a saved agent — the path most users should take. */
    async startAgent(agent) {
        if (this.state.busy) {
            return;
        }
        this.state.busy = "agent:" + agent.id;
        let res;
        try {
            res = await rpc("/turnstone/session/new_from_agent", { agent_id: agent.id });
        } finally {
            this.state.busy = null;
        }
        if (res.error) {
            return this.fail(res.error);
        }
        this.navStack = [];
        this.state.session = res.session;
        this.state.sessions = res.sessions || this.state.sessions;
        this.state.showNewForm = false;
        // An agent was just launched on purpose, so a phone goes straight to it.
        this.state.phonePane = "conversation";
        this.loadChildren();
        await this.loadAttachments();
        this.maybePoll();
        this.rememberSession();
    }

    async loadAttachments() {
        const s = this.state.session;
        if (!s || !s.supports_attachments || !s.ws_id) {
            this.state.attachments = [];
            return;
        }
        const res = await rpc("/turnstone/session/attachments", { session_id: s.id });
        this.state.attachments = res.error ? [] : res.attachments || [];
    }

    /**
     * Attach a file.
     *
     * Turnstone takes images, PDFs and text/JSON/CSV. It rejects xlsx and docx
     * outright, so those are caught here with something actionable rather than
     * a raw "Unsupported file type".
     */
    async onFilesPicked(ev) {
        const files = [...(ev.target.files || [])];
        ev.target.value = "";
        if (!files.length || !this.state.session) {
            return;
        }
        this.state.uploading = true;
        try {
            for (const file of files) {
                const b64 = await new Promise((resolve, reject) => {
                    const reader = new FileReader();
                    reader.onload = () => resolve(String(reader.result).split(",")[1]);
                    reader.onerror = reject;
                    reader.readAsDataURL(file);
                });
                const res = await rpc("/turnstone/session/attachment/add", {
                    session_id: this.state.session.id,
                    filename: file.name,
                    content: b64,
                    mime_type: file.type || undefined,
                });
                if (res.error) {
                    this.fail(res.error);
                    continue;
                }
                this.state.attachments = res.attachments || [];
            }
        } finally {
            this.state.uploading = false;
        }
    }

    async removeAttachment(id) {
        const res = await rpc("/turnstone/session/attachment/remove", {
            session_id: this.state.session.id,
            attachment_id: id,
        });
        if (res.error) {
            return this.fail(res.error);
        }
        this.state.attachments = res.attachments || [];
    }

    async createSession() {
        const n = this.state.newSession;
        const res = await rpc("/turnstone/session/new", {
            connection_id: n.connection_id,
            name: n.name || undefined,
            skill: n.skill || undefined,
            persona: n.persona || undefined,
            model: n.model || undefined,
            kind: n.kind,
        });
        if (res.error) {
            return this.fail(res.error);
        }
        this.state.session = res.session;
        this.state.sessions = res.sessions || this.state.sessions;
        this.state.showNewForm = false;
        this.state.newSession.name = "";
        this.state.phonePane = "conversation";
        this.rememberSession();
    }

    /**
     * Put a message that did not reach Turnstone back in the composer.
     *
     * The text was cleared before the call, so a send that fails in any way has
     * to give it back or the user's turn exists nowhere — it was never sent and
     * they cannot see it any more.
     *
     * Two cases must not be clobbered by that restore:
     *  - the session changed while the call was in flight (a poll cannot do it,
     *    but navigating or the sidebar can): the text belongs to the
     *    conversation it was typed in, and putting it into another one is a
     *    message to the wrong agent. It is held for that session instead —
     *    `pickUpPendingDraft()` gives it back when the user returns, so the
     *    text is not lost either way;
     *  - the user typed something new in the meantime, which the send did not
     *    block: that text is at least as valuable, so the failed message is put
     *    back *in front of* it — oldest first, as in the transcript — rather
     *    than replacing it.
     */
    restoreDraft(sessionId, body) {
        const s = this.state.session;
        if (!s || s.id !== sessionId) {
            // Hold it against the conversation it was typed in. Bounded on
            // purpose: only a failed send lands here, and each one replaces its
            // session's entry, so this can never hold more than one message per
            // session that has an unsent one.
            this._pendingDrafts.set(sessionId, body);
            return false;
        }
        const typed = this.state.draft;
        this.state.draft = typed.trim() ? `${body}\n\n${typed}` : body;
        return true;
    }

    /**
     * Give back a message whose send failed while another session was open.
     *
     * Opening is the moment the user is looking at that conversation again, so
     * it is the moment the text belongs back in front of them. Merged with
     * whatever else is in the box rather than replacing it, same as above.
     */
    pickUpPendingDraft(sessionId) {
        const pending = this._pendingDrafts.get(sessionId);
        if (!pending) {
            return;
        }
        this._pendingDrafts.delete(sessionId);
        const typed = this.state.draft;
        this.state.draft = typed.trim() ? `${pending}\n\n${typed}` : pending;
    }

    /**
     * A send did not complete: give the text back, say so, and keep watching.
     *
     * `fail()` stops the poll loop, which is the right default for an action
     * that failed outright — retrying it on every interval would just repeat
     * the toast. A send is the exception: the turn may still have reached
     * Turnstone even though the answer did not come back (the investigation
     * recorded a transaction retry that POSTed the message and then failed), so
     * leaving the loop stopped hides the agent's reply until the user happens to
     * click something. Restart it here, at the same interval `maybePoll()`
     * already picks — the detection cadence is unchanged.
     */
    failedSend(sessionId, body, message) {
        const restored = this.restoreDraft(sessionId, body);
        // Say where the text went: a sentence that claims "back in the box" when
        // it was held for another session is worse than saying nothing.
        this.fail(
            restored
                ? `${message} ${_t("Your text is back in the box.")}`
                : `${message} ${_t(
                      "Your text is kept with the conversation you sent it from, and comes " +
                          "back when you reopen that session."
                  )}`
        );
        // fail() stops the loop; a send may have reached Turnstone anyway, so
        // keep watching for the reply.
        this.maybePoll();
    }

    /**
     * Send, or carry the conversation on first when it is closed or archived.
     *
     * The dispatch is one branch on `continuesOnSend`, which is true only for a
     * session whose remote was closed or whose transcript is the archive. A
     * LIVE session's send path is `deliver()` verbatim — the code that shipped
     * — so nothing about picking a conversation back up can reach the ordinary
     * conversation (this ticket's rule: guard on state).
     */
    async send() {
        const body = this.state.draft.trim();
        if (!body || this.state.sending || !this.state.session) {
            return;
        }
        // Remember which conversation the text belongs to: everything below
        // can find a different session in state.session.
        const sessionId = this.state.session.id;
        if (this.continuesOnSend) {
            return this.sendContinuing(sessionId, body);
        }
        return this.deliver(sessionId, body);
    }

    /**
     * Pick the conversation back up, then send what was typed.
     *
     * Two calls, in this order and never the other way round: the continuation
     * decides WHICH session the message belongs in (the same row when Turnstone
     * still has the workstream, a brand-new row when the archive had to be
     * re-seeded), and the send then goes to that row through the ordinary send
     * route. The alternative — one call that continues and delivers — would put
     * a message on a path that has not been proven yet, and #5944 owns making
     * the two atomic and idempotent.
     *
     * What it deliberately does NOT do: invent the ladder. Which path applies
     * is the server's decision and comes back as `path`; the client does not
     * guess, and it does not narrate tier by tier.
     *
     * What it DOES do, because #5943 is the narration:
     * `state.continuing` holds the one-line status for exactly as long as the
     * operation runs (`continuationStatus`), and `state.lastContinuation`
     * records what the answer was so `continuationNotice` can say it once the
     * message is in the thread. A condensed seed is named there rather than
     * left for the reader to discover when the agent forgets something.
     */
    async sendContinuing(sessionId, body) {
        this.state.sending = true;
        this.state.draft = "";
        this.state.lastSend = null;
        this.state.lastQueueDrain = null;
        this.state.lastContinuation = null;
        // Named BEFORE anything navigates: on a revive the row this send started
        // on stops being `state.session`, and it is exactly the row whose
        // history the new conversation was built from. The notice has to name
        // it AND be able to open it, or "the full history is elsewhere" is an
        // instruction the reader cannot follow.
        const from = this.state.session
            ? { id: this.state.session.id, name: this.state.session.name }
            : null;
        // The wait is real — the ladder may do a fork, a full replay, or a
        // briefing pass before a single token comes back — so it is shown,
        // where the conversation is, for exactly as long as it lasts. Not a
        // modal and not a spinner over the chat: `continuing` draws one line in
        // the thread (`continuationStatus`), and the transcript above it stays
        // readable for the whole wait.
        //
        // "Restoring" is the honest word for all three rungs: from the user's
        // side, resume and revive are the same promise about the same
        // conversation, and `design/resurrection-ux.md` §3.3 says the text
        // must not change per tier — watching the ladder fall through would
        // narrate machinery the reader cannot act on.
        this.state.continuing = { sessionId, step: "restoring" };
        let res;
        try {
            res = await rpc("/turnstone/session/continue", { session_id: sessionId });
        } catch (error) {
            // Every exit below clears the status line first: it describes a
            // request that is over, and a line that outlived its request would
            // claim work that is not happening. `failedSend` calls `fail()`,
            // which clears `sending` — the same path an ordinary failed send
            // takes.
            this.state.continuing = null;
            return this.failedSend(sessionId, body, sendFailureMessage(error));
        }
        if (res.error) {
            this.state.continuing = null;
            return this.failedSend(sessionId, body, res.error);
        }
        const continuation = res.continuation || {};
        // `session_id` is never null on any branch of the chooser (a resume
        // answers this row, a revive the new one, and `impossible` this row
        // again), so there is nothing to fall back to but a missing key.
        const landedId = continuation.session_id || sessionId;
        // The rail changes shape when a revive made a row, and the header may
        // belong to a different session, so both come from the server's answer
        // rather than from a guess.
        this.state.sessions = res.sessions || this.state.sessions;
        if (landedId !== sessionId) {
            // A revive: the user is in a NEW conversation. Navigate the way
            // opening one does (so "back" returns to the conversation they came
            // from), but from the payload the route already sent rather than a
            // second round trip — this is the request that had to say which row
            // it was.
            if (this.state.session) {
                this.navStack.push({
                    id: this.state.session.id,
                    name: this.state.session.name,
                });
            }
            this.stopPolling();
            if (res.session) {
                this.state.session = res.session;
            } else {
                await this.openSession(landedId, { push: true });
            }
            this.loadChildren();
            await this.loadAttachments();
            this.rememberSession();
            this.state.phonePane = "conversation";
        } else if (res.session) {
            // Same row (a resume, or nothing changed): the fresh payload is the
            // truth about it, exactly as every other action here replaces the
            // session with what the server returned.
            this.state.session = res.session;
        }
        // What this continuation actually did, kept for the notice that follows
        // the message (`continuationNotice`). Recorded for every path INCLUDING
        // `impossible`, because the impossible sentence is the same kind of
        // fact: what happened when the user pressed Send, said once, next to
        // the message they typed.
        this.state.lastContinuation = {
            sessionId: landedId,
            path: continuation.path || "impossible",
            condensed: !!continuation.condensed,
            reason: continuation.reason || "",
            from,
        };
        if (continuation.path === "impossible") {
            // Turnstone does not have the workstream and Odoo has no archive to
            // rebuild it from. Nothing was changed — `path` is what says so,
            // and the row the server named is this one — and the reason is the
            // server's own sentence (`continue_conversation()` composes one
            // per cause, each ending "start a new conversation instead").
            //
            // The typed text comes back through `failedSend`, the shipped
            // failed-send path, and that is not negotiable: a conversation
            // that cannot be continued is the exact moment losing the message
            // would be worst, because the user has to retype it somewhere
            // else. The one change from #5942's placeholder is the sentence: it
            // is now the designed plain explanation ("it can no longer be
            // continued", in the reader's words) rather than a server
            // exception, with the server's specific cause after it.
            //
            // It is said twice on purpose, and the second time is the one that
            // survives: `failedSend` toasts (immediate, and it says where the
            // text went), and `continuationNotice` keeps the same sentence in
            // the thread above the composer for as long as the restored draft
            // is sitting there. A toast alone would leave a person with a
            // message in the box and no explanation of why it never left.
            this.state.continuing = null;
            return this.failedSend(
                landedId,
                body,
                _t("This conversation can no longer be continued. %(reason)s", {
                    reason:
                        continuation.reason ||
                        _t("Turnstone has no workstream for it, and Odoo has no saved transcript to rebuild it from."),
                })
            );
        }
        // Still moving, in two different ways, and the line follows whichever
        // one the user is actually watching:
        //
        // * a RESUME stays on the row they are already reading, whose history
        //   is in front of them, so the continuation really is over — the send
        //   that follows is an ordinary send and `state.sending` is its spinner.
        // * a REVIVE puts them on a BRAND-NEW, still-empty row while the first
        //   message travels to it, so the line stays up: without it the screen
        //   is an empty thread and no explanation, which is exactly the
        //   "conversation came back empty" reading the whole design forbids.
        //   On a condensed seed it says so — that is the one moment the user is
        //   looking at a session built from a summary, and §3.3–3.4 want that
        //   said there rather than discovered later when the agent forgets
        //   something.
        this.state.continuing = landedId === sessionId
            ? null
            : { sessionId: landedId, step: continuation.condensed ? "condensing" : "restoring" };
        this.maybePoll();
        return this.deliver(landedId, body);
    }

    /**
     * Deliver one message, the way the composer always has.
     *
     * Unchanged from the shipped send: `/turnstone/session/send`, the draft given
     * back on any failure, the queue record only for a send the server said it
     * queued. Named so the continuation path can call it after choosing the
     * session, and so the ordinary path is a function whose body did not change.
     */
    async deliver(sessionId, body) {
        this.state.sending = true;
        this.state.draft = "";
        this.state.lastSend = null;
        this.state.lastQueueDrain = null;
        let res;
        try {
            res = await rpc("/turnstone/session/send", {
                session_id: sessionId,
                body,
            });
        } catch (error) {
            // The call never completed: a dropped connection, an HTTP 500, an
            // expired session, or a transaction retry that ran out. There is no
            // `res.error` on this path, so restoring the draft only in the
            // branch below would silently eat what the user typed.
            return this.failedSend(sessionId, body, sendFailureMessage(error));
        } finally {
            // Also reached when the RPC threw, so a failed send cannot leave the
            // composer stuck in its sending state.
            this.state.sending = false;
            // And the continuation's status line ends with the operation it
            // describes — never left behind to claim work that is over. Null on
            // the live path, where nothing set it.
            this.state.continuing = null;
        }
        if (res.error) {
            // Give the text back rather than losing it.
            return this.failedSend(sessionId, body, res.error);
        }
        // What the server did with this message, as the response announced it.
        // Nothing is recorded for `ok` (the agent has the message; a record
        // would have nothing to say) — only for a queue, where the promise to
        // explain is the whole point. A refusal never reaches here: the server
        // raised and the branch above took the text back.
        this.state.lastSend = {
            sessionId,
            text: body,
            queued: !!res.session?.has_queued_message,
            deferred: !!res.session?.queued_deferred,
        };
        this.state.session = res.session;
        this.state.sessions = res.sessions || this.state.sessions;
        this.rememberSession();
        this.maybePoll();
    }

    onKeydown(ev) {
        // Enter sends, Shift+Enter newlines — the convention everywhere else.
        if (ev.key === "Enter" && !ev.shiftKey) {
            ev.preventDefault();
            this.send();
        }
    }

    async resolveApproval(approved) {
        if (!this.state.session) {
            return;
        }
        await this.withBusy(approved ? "approve" : "deny", async () => {
            const res = await rpc("/turnstone/session/approve", {
                session_id: this.state.session.id,
                approved,
            });
            if (res.error) {
                return this.fail(res.error);
            }
            this.state.session = res.session;
            // One decision is one cycle, and the surface always shows the cycle
            // the server resolves next. Closing it here would hide a second
            // pending request that just became the current one.
            if (!(res.session?.pending_approvals || []).length) {
                this.state.approvalOpen = false;
            }
            this.maybePoll();
        });
    }

    /**
     * Stop the turn in flight.
     *
     * Reachable from the header AND from the composer while `agentIsWorking`
     * is true. Two buttons, one action: `withBusy` is what makes it impossible
     * to fire twice — it takes the lock synchronously before the first `await`,
     * so a second click (on either button, or from the keyboard) returns before
     * a second request is built. The buttons also disable themselves from the
     * same `state.busy`, which is what the person sees; the lock is what holds.
     */
    async cancelGeneration() {
        if (!this.state.session) {
            return;
        }
        // The answer replaces `state.session`, so hold on to the conversation
        // this click was about: an acknowledgement must describe the session
        // that was stopped, not whichever one happens to be open when it lands.
        const sessionId = this.state.session.id;
        await this.withBusy("stop", async () => {
            let res;
            try {
                res = await rpc("/turnstone/session/cancel", { session_id: sessionId });
            } catch (error) {
                // The call never completed: no `res.error` exists on this path.
                return this.failedStop(stopFailureMessage(rpcFailureDetail(error)), error);
            }
            if (res.error) {
                return this.failedStop(stopFailureMessage(res.error), res.error);
            }
            // The round trip takes time and the rail is live: by the time this
            // lands the person may have opened another conversation. Writing the
            // answer into `state.session` regardless would replace the session
            // they are now reading with the one they stopped — so the assignment,
            // and the poll that follows it, only happen while this click's
            // conversation is still the open one. The acknowledgement names the
            // answered session either way, so it cannot describe the wrong one.
            const stillOpen = Boolean(this.state.session) && this.state.session.id === sessionId;
            if (stillOpen) {
                this.state.session = res.session;
            }
            this.acknowledgeStop(res.session);
            if (stillOpen) {
                // Keep watching. A cancel can be answered before the turn has
                // actually unwound (the mock's 501 used to make this moot), and
                // `stopPolling()` here left the pane frozen on a "working" screen
                // until the user happened to click something else.
                this.maybePoll();
            }
        });
    }

    /**
     * Take back the message that is waiting — and only that message.
     *
     * This is NOT a second Stop. `cancelGeneration` asks Turnstone to end the
     * turn; this asks it to retract one queued message, and it deliberately
     * does not touch `state`, the poll loop, or the in-flight turn: the answer
     * comes back with the session still `thinking` and the transcript
     * unchanged, because that is what really happened.
     *
     * The id is the one the Remove control was DRAWN for, not one read here at
     * click time: the two are the same in the ordinary case, and when they are
     * not (another tab dropped or replaced the message between a poll and the
     * click) the server refuses to guess — it does not send a stale id, and the
     * refreshed payload says what is actually queued now.
     *
     * Three answers, three sentences, and only one of them is bad news:
     *
     * * `removed` — the queue had it. It is gone, and nothing else changed;
     * * `not_found` — the queue did NOT have it: the running turn already took
     *   it, which is a real race and not a failure. The message is on its way,
     *   so this says so plainly instead of raising an error over it. An error
     *   toast here would be actively misleading — it would read as "your click
     *   failed" while the person's text was, in fact, being delivered;
     * * `stale` / `busy` / `none` / `unknown` — nothing was retracted, and the
     *   refreshed session is what says so. `busy` means a poll was applying a
     *   response at that instant and the server declined to record an answer it
     *   could not keep; `stale` means the queue moved on. Both are sayable as
     *   "try again" without claiming anything about the message.
     */
    async removeQueued() {
        const queued = this.queuedMessage;
        if (!queued || !this.state.session) {
            return;
        }
        const sessionId = this.state.session.id;
        await this.withBusy("removeQueued", async () => {
            let res;
            try {
                res = await rpc("/turnstone/session/cancel_queued", {
                    session_id: sessionId,
                    msg_id: queued.msgId,
                });
            } catch (error) {
                // The call never completed, so nothing is known about what the
                // server did with it — say that, rather than "it is gone".
                return this.fail(sendFailureMessage(error));
            }
            if (res.error) {
                return this.fail(res.error);
            }
            this.state.session = res.session;
            // The turn was never stopped, so the poll loop keeps running: the
            // next tick is how the queue it is still behind is followed.
            this.maybePoll();
            if (res.queue === "not_found") {
                this.notification.add(
                    _t(
                        "That message is no longer waiting: the running turn had already " +
                            "taken it. It is on its way — nothing was lost."
                    ),
                    { title: _t("Turnstone") }
                );
            } else if (res.queue === "removed") {
                this.notification.add(
                    _t("The queued message is taken back. The running turn was not affected."),
                    { title: _t("Turnstone") }
                );
            } else if (res.queue === "busy" || res.queue === "stale") {
                // Nothing was retracted. Said as "not now", never as "done":
                // the control is still on screen (the message is still queued)
                // and a second click is the right next move.
                this.notification.add(
                    _t(
                        "The conversation was busy for a moment, so nothing was taken back. " +
                            "The message is still waiting — try Remove again."
                    ),
                    { title: _t("Turnstone"), type: "warning" }
                );
            }
        });
    }

    /**
     * Say what actually happened, from the answer rather than from the click.
     *
     * A cancel is a request: the server may have finished the turn, may be
     * still unwinding it, or may have declined. Reading the predicate off the
     * session that came back is the only honest source, and it is the same
     * predicate the buttons read — so the toast and the controls cannot
     * contradict each other. It is asked about the ANSWERED session rather than
     * `this.state.session`, because the person may have opened another
     * conversation during the round trip.
     */
    acknowledgeStop(answered) {
        this.notification.add(
            agentIsWorking(answered)
                ? _t(
                      "Stop sent. The agent is still winding down — Stop stays available until the turn ends."
                  )
                : _t("Stopped. The agent is no longer working on that turn."),
            { title: _t("Turnstone"), type: "info" }
        );
    }

    /**
     * Stop did not go through: say so like a person would, and keep watching.
     *
     * Two departures from `fail()`, both deliberate. **The sentence is ours,
     * not the server's** — see `stopFailureMessage`; the whole raw text goes to
     * the console instead, which is where somebody debugging the connection
     * will look. And **the poll loop keeps running**: a stop that failed leaves
     * an agent working, and `fail()` stops polling, which is exactly how the
     * user ends up staring at a stale view of a run they were trying to kill.
     */
    failedStop(message, detail) {
        if (detail) {
            console.warn("Turnstone: could not stop the agent.", detail);
        }
        // One notice at a time. The stylesheet centres this toast on the
        // viewport midline, clear of the header above and the composer below;
        // a second sticky copy would stack against the first and walk the pair
        // back towards the header it was moved away from. It is also the better
        // reading: the flow this notice invites is "press Stop again", so a
        // second failure is the expected next event and it should replace the
        // sentence, not sit on top of an identical one. `close` is idempotent,
        // so a handle whose toast is already gone is harmless.
        if (this._stopFailureClose) {
            this._stopFailureClose();
        }
        // Sticky: this is the failure of an action taken on a running agent,
        // and a four-second toast that scrolls away is how it gets missed.
        this._stopFailureClose = this.notification.add(message, {
            type: "danger",
            title: _t("Turnstone"),
            sticky: true,
            // Odoo draws a notification in the web client's top-right corner,
            // which is where the chat header keeps this notice's own retry
            // (Stop, Retry, Rewind and Close are the header's last flex child).
            // The class is what lifts it clear of that row, and of the
            // composer's Stop below; see the stylesheet (OTI-5960). Everything
            // else about this notice — the sentence, the HTTP status, the
            // `sticky` — is unchanged, and `failedStop` is this class's only
            // caller, so no other notification in the product moves.
            className: "o_ts_stop_failure",
        });
        this.maybePoll();
    }

    /**
     * Close the conversation. It stays in the sessions list (closed sessions
     * are filtered out of the sidebar only), so this is not "start the next
     * one": nothing is left open, and nothing should be reopened on reload.
     */
    async closeSession() {
        await this.withBusy("close", async () => {
        const res = await rpc("/turnstone/session/close", {
            session_id: this.state.session.id,
        });
        if (res.error) {
            return this.fail(res.error);
        }
        this.state.session = null;
        this.state.sessions = res.sessions || [];
        // Nothing is open, so there is nothing to keep alive — and no timer may
        // outlive the conversation it was keeping (decision 004: "no heartbeat
        // against a session nobody is looking at"). `stopPolling()` stops the
        // beat too; this line is the intent, not a second mechanism.
        this.stopPolling();
        this.forgetSession();
        // There is no conversation left to show: a phone goes back to the list
        // rather than to an empty pane with no way out of it.
        this.state.phonePane = "list";
        });
    }

    async retry() {
        await this.withBusy("retry", async () => {
            const res = await rpc("/turnstone/session/retry", {
                session_id: this.state.session.id,
            });
            if (res.error) {
                return this.fail(res.error);
            }
            this.state.session = res.session;
            this.maybePoll();
        });
    }

    async rewind(turns = 1) {
        await this.withBusy("rewind", async () => {
            const res = await rpc("/turnstone/session/rewind", {
                session_id: this.state.session.id,
                turns,
            });
            if (res.error) {
                return this.fail(res.error);
            }
            this.state.session = res.session;
        });
    }

    /** Attach to a workstream started outside Odoo — a scheduled run, say. */
    async adopt(wsId) {
        const id = (wsId || this.state.adoptWsId || "").trim();
        if (!id) {
            return;
        }
        const res = await rpc("/turnstone/session/adopt", {
            connection_id:
                this.state.session?.connection_id || this.state.newSession.connection_id,
            ws_id: id,
        });
        if (res.error) {
            return this.fail(res.error);
        }
        this.state.session = res.session;
        this.state.sessions = res.sessions || this.state.sessions;
        this.state.adoptWsId = "";
        this.state.phonePane = "conversation";
        this.loadChildren();
        this.maybePoll();
        this.rememberSession();
    }

    /** Open a subagent: adopt it if Odoo has never seen it, else just switch. */
    async openChild(child) {
        const from = this.state.session
            ? { id: this.state.session.id, name: this.state.session.name }
            : null;
        if (child.odoo_session_id) {
            await this.openSession(child.odoo_session_id, { push: true });
            return;
        }
        await this.adopt(child.ws_id);
        // adopt() replaces the session wholesale, so record the origin after it.
        if (from && this.state.session && this.state.session.id !== from.id) {
            this.navStack.push(from);
        }
    }

    /** Jump to an Odoo record the agent created or updated. */
    openLinkedRecord(link) {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: link.res_model,
            res_id: link.res_id,
            views: [[false, "form"]],
            target: "current",
        });
    }

    scrollToBottom() {
        const el = this.threadRef.el;
        if (el) {
            // After the patch lands, so the new node has a height.
            requestAnimationFrame(() => {
                el.scrollTop = el.scrollHeight;
            });
        }
    }

    // -- presentation --------------------------------------------------------

    /** Agent output is markdown; render it rather than making users read it raw. */
    renderBody(message) {
        const key = message.id + ":" + message.body.length;
        if (!this._mdCache.has(key)) {
            this._mdCache.set(key, renderMarkdown(message.body));
            // The cache is per-session-view and transcripts are rewritten
            // wholesale on rewind, so bound it rather than let it grow.
            if (this._mdCache.size > 400) {
                this._mdCache.delete(this._mdCache.keys().next().value);
            }
        }
        return this._mdCache.get(key);
    }

    // -- the conversation as blocks -----------------------------------------

    /**
     * The transcript, grouped for the prose column.
     *
     * Three kinds of block, and the grouping is the redesign:
     *
     * * `turn`    — one speaker's texto, rendered as markdown under a speaker
     *               label. No bubble, no avatar, no alternating alignment: the
     *               column reads like a transcript, not like a chat app.
     * * `tools`   — ONE block for a whole run of tool activity, however many
     *               rows it took. Collapsed by default, summarised by count.
     * * `guard`   — a Turnstone output-guard notice, which is a warning rather
     *               than a turn and stays its own line.
     *
     * A run opens at the first row that carries tool activity and closes at the
     * next prose turn, so it sits BETWEEN two spoken turns — which is where the
     * work happened, and what makes "You said X, it did Y, it answered Z"
     * readable without the machinery in the middle.
     *
     * Every step is a stored row. Nothing here is inferred: `tool_names` holds
     * the names (arguments are not in the mirror), a `tool` row holds the
     * result body (truncated to 280 characters at sync, marker and all), and a
     * run with no name for a result says "Result" rather than inventing one.
     *
     * Cached against a signature of the rows that can change a block, because
     * `conversation` is read on every render and polling runs every 2s.
     */
    get conversation() {
        const session = this.state.session;
        const msgs = this.threadMessages;
        const showTools = this.state.showTools;
        const sig = `${showTools}:` + msgs.map((m) => `${m.id}:${m.body?.length ?? 0}:${m.tool_names || ""}`).join("|");
        if (this._blocks && this._blocksSig === sig) {
            return this._blocks;
        }

        const blocks = [];
        let run = null;

        const openRun = (message) => {
            if (!run) {
                run = { kind: "tools", key: "run-" + message.id, steps: [] };
            }
            return run;
        };
        const flush = () => {
            if (run) {
                blocks.push(run);
                run = null;
            }
        };

        for (const message of msgs) {
            if (message.is_guard_notice) {
                flush();
                blocks.push({ kind: "guard", key: "guard-" + message.id, message });
                continue;
            }
            if (message.role === "tool") {
                if (!showTools) {
                    continue;
                }
                // A result belongs to the call it answers. The mirror stores
                // the assistant row that made the calls first, then one `tool`
                // row per result in that order, so the open step is the one
                // this result answers. When there is no open step (a window
                // that starts mid-run, say) the result stands alone under
                // "Result" — unnamed, because no name is stored for it.
                const block = openRun(message);
                const waiting = block.steps.find((step) => step.body === null);
                if (waiting) {
                    waiting.body = message.body || "";
                } else {
                    block.steps.push({ name: null, body: message.body || "" });
                }
                continue;
            }
            // A user or assistant turn. The prose closes any run in progress:
            // the work came before the words that summarise it.
            if (message.body) {
                flush();
                blocks.push({ kind: "turn", key: "turn-" + message.id, message });
            }
            if (message.tool_names && showTools) {
                for (const name of String(message.tool_names).split(",")) {
                    const trimmed = name.trim();
                    if (trimmed) {
                        openRun(message).steps.push({ name: trimmed, body: null });
                    }
                }
            }
        }
        flush();
        this._blocks = blocks;
        this._blocksSig = sig;
        return blocks;
    }

    /**
     * Who said this. "You" for the person, the agent's own name for the agent.
     *
     * `agent_name` is in the session payload; falling back to "Agent" describes
     * the row's role rather than naming a particular agent, which is what an
     * assistant row without a configured agent actually is.
     */
    speakerFor(message) {
        if (message.role === "user") {
            return _t("You");
        }
        return this.state.session?.agent_name || _t("Agent");
    }

    /**
     * "2 tool calls" — counted from the stored rows, never estimated.
     *
     * A step with a name is a call the mirror recorded. A step without one is a
     * result the mirror recorded but cannot name. Both are counted, and the two
     * are said separately when both are present, because "3 tool calls" over a
     * run of three orphan results would be a number nothing supports.
     */
    runSummary(block) {
        const calls = block.steps.filter((step) => step.name).length;
        const results = block.steps.length - calls;
        const parts = [];
        if (calls) {
            parts.push(calls === 1 ? _t("1 tool call") : _t("%s tool calls", calls));
        }
        if (results) {
            parts.push(results === 1 ? _t("1 result") : _t("%s results", results));
        }
        return parts.join(" · ");
    }

    /** The label on one expanded step: the stored tool name, or what it is. */
    stepLabel(step) {
        return step.name ? _t("Ran — %s", step.name) : _t("Result");
    }

    /**
     * "1 tool call", "3 tool calls" — for the header's own count where the
     * number is already on the session. Not used for the folded runs: those
     * count their own stored steps (see runSummary).
     */
    toolCallLabel(count) {
        return count === 1 ? _t("1 tool call") : _t("%s tool calls", count);
    }

    /**
     * Open or close one folded run.
     *
     * Held in state rather than left to `<details>` so a re-render restores what
     * the user chose: the transcript is re-rendered on every 2s poll, and an
     * uncontrolled disclosure would be rebuilt shut under the reader's cursor.
     */
    toggleRun(key) {
        this.state.openRuns[key] = !this.state.openRuns[key];
    }

    // -- approvals ----------------------------------------------------------

    /**
     * The approval the Decide buttons act on, or null.
     *
     * `POST /turnstone/session/approve` resolves the FIRST pending cycle, and
     * `pending_approvals` is every cycle flattened. So the surface presents one
     * decision — the one the server will actually resolve — and counts the rest
     * instead of offering buttons that would act on a different cycle than the
     * one they are drawn beside.
     */
    get pendingApproval() {
        return (this.state.session?.pending_approvals || [])[0] || null;
    }

    get approvalCount() {
        return (this.state.session?.pending_approvals || []).length;
    }

    /**
     * What is true about the preview on the approval surface.
     *
     * Two separate facts, and both matter to someone deciding:
     *
     * * the preview is Turnstone's own text for the call, stored verbatim —
     *   this is not a summary the client wrote;
     * * tool OUTPUT is truncated to 280 characters when it is mirrored
     *   (`turnstone_message._render`), so a long command or argument list can
     *   be short of its end, and a truncated body carries a `…` marker.
     *
     * Saying the number is the point: a person approving a destructive command
     * is entitled to know what they are not being shown.
     */
    get approvalTruncationNote() {
        return _t(
            "Tool output is stored truncated at 280 characters, so a long command may be cut off. " +
                "The preview above is Turnstone's own text for this call, stored as it arrived."
        );
    }

    openApproval() {
        this.state.approvalOpen = true;
    }

    closeApproval() {
        this.state.approvalOpen = false;
    }

    /**
     * What is waiting behind the running turn, or null when nothing is.
     *
     * Everything here comes from the SESSION payload (#5948 made the three
     * fields real): the send response is the only thing that announces a queue,
     * and nothing in a poll can say a message is still held — only that no turn
     * is in flight. So `has_queued_message` is the single switch, and when it is
     * false this returns null and every queued surface disappears. That is the
     * drain, and there is no second place that could keep a badge alive.
     *
     * `queued_deferred` is a DIFFERENT promise, not a flavour of the first one
     * (see `architecture/queued-message-state.md` §2): an interjection is folded
     * into the live turn, may be merged with anything else queued there, and is
     * cut at 2,000 characters; a deferred send is parked on its own list and
     * goes out afterwards as an ordinary full-fidelity send. Mixing the two up
     * would tell someone their message rides along with this turn when it will
     * arrive on its own — so the copy below is chosen by the flag, never
     * guessed.
     *
     * The TEXT is only known when this browser made the send: the payload
     * carries no queued body. A message queued from another tab, or before a
     * reload, is still shown (the server says it is there) but without its text,
     * rather than with a guess at what it said.
     */
    get queuedMessage() {
        const session = this.state.session;
        if (!session || !session.has_queued_message) {
            return null;
        }
        const deferred = !!session.queued_deferred;
        const last = this.state.lastSend;
        // Only this browser's own, delivered send, and only in the conversation
        // it was typed in. A send that FAILED is deliberately never written
        // here (`send()` does not record one), so a refused message can never be
        // drawn as waiting.
            const own =
                last && last.sessionId === session.id && last.queued ? last : null;
        const full = (own && own.text) || "";
        // A queued INTERJECTION is cut at exactly 2,000 characters, silently
        // (measured, OTI-5828). Show the cut where the promise is made, so the
        // person sees what will actually be sent rather than what they typed.
        const chars = full ? Array.from(full) : [];
        const limit = 2000;
        const cut = !deferred && chars.length > limit;
        const shown = cut ? chars.slice(0, limit).join("") : full;
        return {
            deferred,
            // The id `DELETE .../send` takes, straight from the payload — the
            // ONLY thing that says WHICH message to retract (1.8.3
            // `DequeueRequest`). Null means the server queued it without an id
            // and there is nothing Remove could name, so the control is not
            // drawn rather than drawn dead.
            msgId: session.queued_msg_id || null,
            text: shown,
            fullLength: chars.length,
            cut,
            limit,
            // Two promises, two headlines. Both begin "Queued", because both are
            // facts about the same thing: the agent has not seen this yet.
            title: deferred
                ? _t("Queued — held until the running turn finishes, then sent on its own")
                : _t("Queued — handed to the agent when the current step finishes"),
            promise: deferred
                ? _t(
                      "Held on the deferred-send list, not in the turn: it goes out afterwards as an " +
                          "ordinary message of its own, with its full text."
                  )
                : _t(
                      "In the running turn's interjection queue: it does not arrive as a message of " +
                          "its own, and it is not acknowledged separately."
                  ),
            merge: deferred
                ? null
                : _t(
                      "If another follow-up is sent before this one lands, the two arrive as ONE " +
                          "message, joined together — not as two."
                  ),
            // What the composer strip adds beyond the promise line. Nothing for
            // an interjection: the composer's own note, a few pixels below the
            // strip, already states the coalescing and the 2,000-character cut,
            // and saying it twice in two adjacent boxes reads as noise rather
            // than as care.
            stripNote: deferred
                ? _t(
                      "Deferred sends keep their full text. They are held in the server's memory " +
                          "though: a restart before dispatch loses them."
                  )
                : null,
            truncation: deferred
                ? _t(
                      "Deferred sends keep their full text. They are held in the server's memory " +
                          "though: a restart before dispatch loses them."
                  )
                : _t(
                      "A queued message is cut at 2,000 characters, silently — no warning, no marker."
                  ),
            // The tooltip for the Remove control, which has to carry the one
            // fact that separates it from Stop: the turn keeps running. Said on
            // the control itself, because "Remove" beside a Stop in the same
            // header would invite the reading that they are the same act.
            removeTitle: deferred
                ? _t("Take this message back — the running turn is not affected")
                : _t(
                      "Take this message back. The running turn is not stopped, and the agent is " +
                          "not told: only this message stops waiting."
                  ),
        };
    }

    /**
     * The line under the composer when the next send would be QUEUED.
     *
     * Stated before the send, because the coalescing and the 2,000-character cut
     * are facts about what the message becomes, and a disclosure that arrives
     * with the receipt is a disclosure after the loss. Only two states can queue
     * a send — `thinking` (a turn is running) and `attention` (a tool call is
     * parked and the turn is not finished) — which is the same pair the server's
     * own `_state_in_flight` uses to keep the flag; anything else dispatches a
     * fresh turn and needs no warning.
     */
    get queueDisclosure() {
        const state = this.state.session?.state;
        if (state !== "thinking" && state !== "attention") {
            return null;
        }
        const typed = Array.from(this.state.draft || "").length;
        if (typed > 2000) {
            // The exact number, when the draft is already over the line: a
            // general warning beside a 2,400-character message understates it.
            // Formatted with the reader's own separators, because the limit
            // beside it is written "2,000" and two spellings of a number in one
            // sentence is how a person starts doubting both.
            //
            // "If it is folded", not "it is": which of the two promises this
            // send gets is the SERVER's decision, made from the state it holds
            // when the request lands — the browser only knows a queue is
            // possible. A deferred send keeps its full text, so claiming the
            // cut would be a promise broken in the user's favour and a warning
            // they would learn to ignore.
            return _t(
                "The agent is working, so sending this queues it: %(count)s characters, cut to 2,000 " +
                    "if it is folded into the turn — and merged with any other follow-up into one " +
                    "message.",
                { count: typed.toLocaleString() }
            );
        }
        return _t(
            "The agent is working — a message sent now is queued: it may be merged with another " +
                "follow-up into one message, and is cut at 2,000 characters."
        );
    }

    /**
     * The line under the composer, once.
     *
     * The keyboard convention is worth stating once (Enter sends, which is not
     * every app's choice) and so is the attach limit, because both are things a
     * person otherwise discovers by losing a message or a file.
     *
     * Two other sentences take this slot, both about the queue and both true for
     * a moment: the warning that the next send will be queued (`queueDisclosure`,
     * before the send) and the end of a wait this browser watched
     * (`lastQueueDrain`, after it). They replace the hints rather than stacking
     * under them: the slot is where someone looks after typing, and three lines
     * of small print there is a wall. Stop's own acknowledgement (OTI-5949) is
     * the fourth, and it outranks all of them: it answers a click that just
     * happened, and `state.busy` carries it for the half-second it is true, so
     * the queue's sentence is back before anyone could read both.
     */
    get composerNote() {
        // An acknowledgement at the point of the click, from the same state the
        // button spins on: the person who pressed Stop reads the answer under
        // the control they pressed, not in a corner of the screen.
        if (this.state.busy === "stop") {
            return _t("Stopping — cancelling the turn now.");
        }
        const drain = this.drainNote;
        if (drain) {
            return drain;
        }
        const queued = this.queueDisclosure;
        if (queued) {
            return queued;
        }
        const keys = _t("Enter to send · Shift+Enter for a new line");
        if (!this.state.session?.supports_attachments) {
            return keys;
        }
        return _t("%(keys)s · attach images, PDF, text/CSV/JSON", { keys });
    }

    /**
     * "Waiting is over" — for the conversation it happened in, until the next
     * send.
     *
     * The drain is a transition this component can SEE (the flag went from true
     * to false while the same conversation was open), so the wait ends with a
     * sentence instead of the strip silently vanishing. It is deliberately not a
     * claim that the message arrived: the API does not report what happened to a
     * held message, only that no turn is in flight any more, so the one thing
     * that can be checked is the transcript — and when the text is there, it is
     * said as evidence rather than as a promise kept.
     */
    get drainNote() {
        const drain = this.state.lastQueueDrain;
        if (!drain || !this.state.session || drain.sessionId !== this.state.session.id) {
            return null;
        }
        if (drain.seen) {
            return _t("Your queued message is no longer waiting — it is in the thread above.");
        }
        if (drain.text) {
            return _t(
                "Your queued message is no longer waiting: the turn finished, but its text is not in " +
                    "the thread — Turnstone does not report whether a held message was handed over or " +
                    "dropped with the turn."
            );
        }
        return _t(
            "The message that was waiting is no longer waiting: the turn finished. Turnstone does not " +
                "report whether it was handed over or dropped with the turn."
        );
    }

    /**
     * Does this conversation need carrying on before it can take a message?
     *
     * Two states, and they are different questions with the same answer:
     *
     * * **`closed`** — the remote workstream was closed. Turnstone may still
     *   have it (resume, perfect and free) or not (revive from the archive);
     *   which one applies is decided server-side, not here.
     * * **an archived transcript** (`archive.available`) — Turnstone answered
     *   404 for the workstream and what is on screen is Odoo's own copy. The
     *   only way forward is the archive path.
     *
     * The `state === 'closed'` arm used to LOCK the composer with a refusal
     * ("This conversation is closed — it cannot take a new message"), and the
     * archived arm did the same. Both were true about the send path they were
     * written against and both were the wrong answer to the owner's actual
     * request — pick the conversation back up — so they became a signal to
     * CONTINUE instead (`design/resurrection-ux.md` §2: typing the reply IS
     * the continue affordance, so there is no second button).
     *
     * Deliberately not `active === false`. Archiving a row is the user's own
     * tidying of the sidebar (`action_archive`): the remote workstream keeps
     * running and a message sent to it arrives normally. It never locked the
     * composer and it does not start now.
     */
    get continuesOnSend() {
        const session = this.state.session;
        if (!session) {
            return false;
        }
        return session.state === "closed" || !!this.archivedTranscript;
    }

    /**
     * What the composer promises, in the words of the thing it will do.
     *
     * A live conversation still asks for a task ("Ask the agent to do
     * something…") — that is what it is for. A closed or archived one is being
     * picked back up, so the copy says so plainly rather than in the language
     * of refusal; the one sentence the old lock said is gone everywhere, and
     * this is its replacement in the only slot a person reads before typing.
     *
     * It does not promise HOW the continuation will happen (resume or revive,
     * condensed or whole). That is the server's decision, it is not known until
     * Send is pressed, and describing it here would be a promise made on the
     * client's guess — #5943 owns the disclosure that says what actually
     * happened.
     */
    get composerPlaceholder() {
        return this.continuesOnSend
            ? _t("Continue this conversation…")
            : _t("Ask the agent to do something…");
    }

    /** The header glyph: the same initial the rail's row draws for this session. */
    get sessionGlyph() {
        return glyphInitial(this.state.session?.name);
    }

    /**
     * Why the transcript below is not the whole conversation, or null when it is.
     *
     * The server already distinguishes the three states — complete, "kept a
     * partial transcript" (`sync_note`) and "the workstream is gone"
     * (`remote_gone`) — but they used to render identically: a short or empty
     * thread with no explanation, which reads as lost history. The distinction
     * is only useful if the person reading the thread is told it.
     *
     * Deliberately a line of text and not an alert or a dialog. The transcript
     * still renders and the composer still works; the notice explains what is
     * on screen, it does not ask anyone to acknowledge anything. It also stays
     * out of the way when there is nothing wrong — a healthy session returns
     * null, so a complete transcript renders exactly as it did before.
     *
     * `sync_note` is the server's own wording and is already translated there;
     * `title` is the client's own, so it is an `_t()` term like every other
     * label in this component.
     *
     * `title` is null when the text already says everything. The server's
     * remote-gone note is a complete sentence ("Turnstone no longer has this
     * session's workstream (ws-…): it was deleted or expired …"), so a heading
     * above it would only repeat it. The partial case is different: its note is
     * the evidence ("returned 200 of 200 rows, not as the beginning …"), and the
     * headline is the verdict that evidence supports.
     */
    get syncNotice() {
        const session = this.state.session;
        if (!session) {
            return null;
        }
        const note = (session.sync_note || "").trim();
        if (session.remote_gone) {
            // The 404 path writes a note as well, but `remote_gone` is the flag
            // that can outlive it (a row written before the note existed, a
            // field cleared by hand), and "the workstream is gone" must never
            // fall back to silence. So the flag decides, and the note is the
            // reason when there is one.
            //
            // A closed session keeps its transcript across the 404, and then the
            // server's note — which ends "so the transcript cannot be read any
            // more" — would sit above a transcript that is plainly readable.
            // Saying which copy this is resolves that: archived here, not lost.
            //
            // Three states, and the third is the one this line exists for: the
            // session's own transcript survived the 404 (a closed session keeps
            // its copy — `keep_transcript`), or the server offers the archive
            // (`archive.available`, which it sets only over an EMPTY thread), or
            // neither. Never say "nothing to show" while a transcript is on
            // screen BELOW the notice.
            const archived = this.archivedTranscript;
            const kept = (session.messages || []).length > 0;
            const what = kept || archived
                ? _t("The messages below are Odoo's own copy, kept when the server stopped reporting this session.")
                : _t("There is no transcript to show: nothing could be read back from the server.");
            return {
                kind: "gone",
                title: note ? null : _t("Turnstone no longer has this session"),
                text: note ? `${note} ${what}` : what,
            };
        }
        if (note) {
            // Covers both meanings the server gives this field: a response it
            // refused to trust (the stored transcript was kept) and one it
            // applied that may be a window over a longer conversation.
            return {
                kind: "partial",
                title: _t("This transcript may be incomplete"),
                text: note,
            };
        }
        return null;
    }

    /**
     * The archived transcript the server offers, or null.
     *
     * The server decides this and the client does not second-guess it: it sets
     * `available` only when Turnstone has answered 404 for the workstream AND
     * the archive holds live turns. So an alive remote never reaches this — the
     * live view is always preferred, because a live page is evidence and the
     * archive is a reconstruction that may begin late (see `observed_from_start`).
     *
     * A session whose workstream is gone and whose archive is empty is the one
     * case where this is null and `syncNotice` says so honestly: no fake empty
     * thread, no invented history.
     */
    get archivedTranscript() {
        const archive = this.state.session?.archive;
        return archive && archive.available ? archive : null;
    }

    /**
     * What the thread renders: the archived turns when they are all there is.
     *
     * ONE place decides, because two readers (`conversation` and the scroll
     * effect's signature) must not disagree about whether the thread changed.
     * The archived rows carry `archived: true` and a string id, so a rendered
     * block never confuses one with a live row.
     *
     * Deliberately NOT a merge with `session.messages`. A half-live, half-archive
     * thread would be a conversation that never existed, and the one thing worse
     * than showing history instead of a live thread is showing the two
     * interleaved as if they were one.
     */
    get threadMessages() {
        const archived = this.archivedTranscript;
        return archived ? archived.messages : (this.state.session?.messages ?? []);
    }

    /**
     * What the continuation is doing right now, or null when it is not running.
     *
     * Criterion 2 of #5943: while the ladder runs, the user sees it — one line,
     * in the thread, where the conversation is. `design/resurrection-ux.md` §3.2
     * is explicit that this is the one honest wait in the flow (a resume may
     * fork, a revive replays or briefs), and equally explicit that it must not
     * be a modal, a toast, or a spinner over the whole chat: the transcript
     * above stays readable throughout, which is the property that makes
     * reopening a three-week-old conversation feel like opening a chat rather
     * than waiting for a restore.
     *
     * Two states, both from `state.continuing` (set by `sendContinuing`):
     *
     * * `restoring` — the request is in flight. Covers every rung, because the
     *   ladder's tiers are the server's business and §3.3 says the text must
     *   not change per tier; naming a rung here would narrate machinery the
     *   reader cannot act on and would leak a decision that has not been made
     *   yet when the request goes out.
     * * `condensing` — the answer came back and it was condensed, and the
     *   first message is still being delivered to the new session. This is
     *   the only moment "condensing" is TRUE rather than a guess: `condensed`
     *   is the server's own field, read from the stored `revive_tier`
     *   (`CONDENSED_TIERS`), so the line can never claim a summary that did not
     *   happen.
     *
     * Never drawn as an error and never with a colour of its own: this is a
     * sentence about time passing, not a fault.
     */
    get continuationStatus() {
        const continuing = this.state.continuing;
        if (!continuing) {
            return null;
        }
        // A wait belongs to the conversation that asked for it. The request can
        // outlive a navigation (the sidebar stays usable while a send is in
        // flight), and a "Restoring…" left on screen under a DIFFERENT thread
        // would describe work that is not happening here.
        if (!this.state.session || continuing.sessionId !== this.state.session.id) {
            return null;
        }
        return {
            restoring: _t("Restoring this conversation…"),
            condensing: _t("Condensing a long conversation…"),
        }[continuing.step] || null;
    }

    /**
     * What the last continuation did to the conversation now open, or null.
     *
     * Criterion 3 of #5943, and the half `design/resurrection-ux.md` warns
     * about hardest: **a summary must never look like a full transcript.** The
     * archived history is what is on screen (Odoo's copy, rendered before any
     * Turnstone call — §1, criterion 4), and the agent that answers the new
     * message may have been given only a briefing of it (§3.4, tier 3/4). Say
     * which one, next to the message, once: the reader is then told that the
     * agent may not remember something, and that the truth is still above them
     * to scroll.
     *
     * Three outcomes, three sentences, and an honest fourth for nothing:
     *
     * * `resumed` — Turnstone still had the workstream. Nothing was
     *   compressed and nothing needs saying, so this returns null: a notice on
     *   every continuation would be noise on the happy path.
     * * `revived`, not condensed — the whole transcript was replayed. Worth
     *   one line, because the conversation the user is in is a NEW row built
     *   from the old one (`§4`), and knowing that explains the fresh thread.
     * * `revived`, condensed — the sentence this whole state exists for.
     * * `impossible` — the explanation stays in the thread for as long as the
     *   restored draft is in the composer, rather than only in a toast that
     *   has already faded by the time the user reads the box.
     *
     * Scoped to `sessionId`: a fact about one row must not follow the user into
     * another conversation. `path` is `revived` on the NEW row for a revive, and
     * that is the row `sendContinuing` navigates to, so the scope is the row the
     * notice describes rather than the one the send started on.
     */
    get continuationNotice() {
        const last = this.state.lastContinuation;
        if (!last || !this.state.session || last.sessionId !== this.state.session.id) {
            return null;
        }
        if (last.path === "impossible") {
            // The same sentence `failedSend` toasted, kept where the draft is.
            return {
                kind: "impossible",
                text: _t("This conversation can no longer be continued. %(reason)s", {
                    reason:
                        last.reason ||
                        _t("Turnstone has no workstream for it, and Odoo has no saved transcript to rebuild it from."),
                }),
            };
        }
        if (last.path !== "revived") {
            // Resumed: Turnstone still had the workstream, the full transcript
            // went back with the message, and there is nothing to disclose. The
            // status line is gone because the work is done — a notice here would
            // announce a non-event.
            return null;
        }
        if (last.condensed) {
            // The one the design insists on, and the reason it insists: the
            // agent was re-briefed from a SUMMARY, so it may not answer "what
            // did you tell me earlier" from the same words the user remembers.
            // — and the codebase's own builder confirms what that summary is: a
            // shape assembled without a model pass (`_seed_briefing`), not a
            // narrative. So the notice names the loss rather than softening it.
            //
            // The second half is the half §3.4 requires: the full transcript
            // is NOT gone. Where it is depends on the path, and the two are
            // different — a resume never condenses (the chooser says so), so
            // this is always a revive and the full history is on the OLD row,
            // one click back in the rail, named here so the instruction is
            // followable rather than vague. It is never this thread: the new
            // session starts empty by construction (`_revive_closed` copies no
            // messages), and pretending otherwise would be the summary
            // masquerading as the transcript.
            const where = last.from?.name
                ? _t(
                      "The full conversation is still saved in “%(name)s” — open it from the sidebar to read the whole transcript.",
                      { name: last.from.name }
                  )
                : _t(
                      "The full conversation is still saved — open it from the sidebar to read the whole transcript."
                  );
            return {
                kind: "condensed",
                text: `${_t(
                    "Earlier conversation summarised. This new session was briefed from a summary of the conversation, not the whole of it — the agent may not remember every detail."
                )} ${where}`,
                openId: last.from?.id || null,
                openLabel: last.from?.name || "",
            };
        }
        return {
            kind: "replayed",
            text: last.from?.name
                ? _t(
                      "Continued from “%(name)s” — this is a new session, seeded with the full transcript of that one.",
                      { name: last.from.name }
                  )
                : _t(
                      "Continued from the archived conversation — this is a new session, seeded with the full transcript of that one."
                  ),
            openId: last.from?.id || null,
            openLabel: last.from?.name || "",
        };
    }

    /**
     * The line above an archived transcript, or null when the thread is live.
     *
     * Quiet on purpose: a marker, not an alert. It answers the one question a
     * reader must never have to guess at — "is this conversation still
     * happening?" — and nothing else. The verb tense is the whole point: what is
     * below is a record, not a chat anyone is having.
     */
    get archiveNotice() {
        const archive = this.archivedTranscript;
        if (!archive) {
            return null;
        }
        const parts = [
            _t("Archived copy — this conversation is history. The messages below were recorded in Odoo and are not a live session; Turnstone no longer has this workstream."),
        ];
        if (!archive.observed_from_start && (archive.observed_note || "").trim()) {
            // Where the archive's coverage begins, when it begins late. The
            // server's own wording, translated there: it is a fact about this
            // archive, not a generic disclaimer.
            parts.push(archive.observed_note.trim());
        }
        if (archive.hidden_older > 0) {
            parts.push(_t(
                "%(count)s older message(s) are held in Odoo but not shown here; this view is limited to the most recent %(shown)s.",
                { count: archive.hidden_older, shown: archive.messages.length },
            ));
        }
        return { kind: "archived", text: parts.join(" ") };
    }

    stateBadge(state) {
        return {
            done: "text-bg-light",
            draft: "text-bg-secondary",
            idle: "text-bg-success",
            thinking: "text-bg-info",
            attention: "text-bg-warning",
            error: "text-bg-danger",
            closed: "text-bg-secondary",
        }[state] || "text-bg-secondary";
    }

    stateLabel(state) {
        return {
            draft: _t("Not started"),
            idle: _t("Ready"),
            thinking: _t("Working…"),
            // Present for completeness rather than for today: `_map_state`
            // currently folds `running` into `thinking`, so the header only
            // shows this the day that map learns the distinction. Without it,
            // a `running` session would print its own raw state word in the
            // header — which is how "running" ends up on screen as "running".
            running: _t("Running a tool…"),
            attention: _t("Waiting for you"),
            error: _t("Error"),
            closed: _t("Closed"),
        }[state] || state;
    }

    operationLabel(op) {
        return { create: _t("Created"), write: _t("Updated"), message: _t("Posted to") }[op] || op;
    }

    get contextPercent() {
        return Math.round((this.state.session?.context_ratio || 0) * 100);
    }
}

registry.category("actions").add("turnstone_integration.chat", TurnstoneChat);
