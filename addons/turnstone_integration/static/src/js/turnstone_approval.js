/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";
import { renderMarkdown } from "@turnstone_integration/js/markdown";
import { positiveInt } from "@turnstone_integration/js/turnstone_local_state";

/**
 * One pending approval, on its own screen: the stream, then Approve or Deny.
 *
 * Decision 005 §3's flow is "sees the table, opens a row, reviews a read-only
 * stream of that session, approves or denies". The table is #5977 and its rows
 * now open THIS action (#5979), carrying the synthetic row id the table handed
 * out — not a session id, because a session can hold more than one pending cycle
 * and the decision is per cycle.
 *
 * WHY THE STREAM IS RENDERED BEFORE ANY DECISION CAN BE MADE
 *
 * A person approving a destructive command is entitled to see what it is first,
 * and "the buttons are on screen while the stream still loads" is how someone
 * approves a tool call they never read. So the decision controls are not drawn
 * until the stream has an answer — a transcript, or the server's honest "there
 * is nothing to show here, open the chat". Both are states a person can act on;
 * neither is an empty box with a spinner above it.
 *
 * The stream comes from `action_transcript()` on the approval row, which applies
 * the chat's OWN precedence (`session._archive_payload()` when the server offers
 * it, the stored view otherwise — see `_stream_vals`). Nothing is re-shaped here
 * either: a second renderer is how this pane and the chat come to disagree about
 * what the conversation is.
 *
 * READ-ONLY, AND IT SAYS SO. There is no composer, no send, no retry and no
 * cancel on this screen, and there is no route behind one — the server offers no
 * method that could make them. The line above the transcript is that promise in
 * words, because a pane that merely *happens* to have no input box reads as a
 * pane that is still loading one.
 *
 * ONE REQUEST PER CLICK, AND NEVER A SECOND
 *
 * `action_decide()` on the server calls `turnstone.session.action_approve()`
 * exactly once, and that call ends in `sync_from_server()` — a second one
 * doubles the remote reads and can race #detect into a duplicate turn. So the
 * click is guarded by `state.busy` synchronously, before its first `await` (the
 * same rule the chat's `withBusy()` states: the buttons disable themselves from
 * that flag, and the flag is what holds), and both buttons are disabled for the
 * whole round trip.
 *
 * WHAT A DECISION ANSWERS, AND WHAT IS SAID ABOUT IT
 *
 * * **Answered** — the cycle resolved. The screen goes back to the table, which
 *   is re-read from the payload and therefore no longer carries this row. That
 *   IS the re-render: the row is derived, so "re-render" and "the row is gone"
 *   are the same act, and nothing here has to remember to remove it.
 * * **`already_resolved`** — the server recorded this decision before this click
 *   (a second tab, a retry). Not a failure: the person is told their click
 *   worked the first time, and the table is re-read because the row is gone.
 * * **Failed** — a `display_notification` carrying the server's own reason, and
 *   the row is LEFT PENDING: the person stays on the screen with the stream in
 *   front of them and can decide again. A failure that navigated away would take
 *   the conversation off the screen at the moment something went wrong with it.
 */

//: The model, and the two methods a decision goes through.
//:
//: Named rather than inlined so a rename fails here by name, and so the ONE
//: place a decision is made (`action_decide()`) and the ONE place its stream is
//: read (`action_transcript()`) are visible together — a second call site for
//: either is how this pane and the chat start to disagree.
const APPROVAL = "turnstone.approval";

/** What a failed decision says. The server's own reason when it sent one. */
function decisionFailureMessage(error) {
    if (error && error.url) {
        // ConnectionLostError: no response at all, so nothing is known about
        // whether the decision was recorded. Do not claim either way.
        return _t(
            "The connection to the server was lost, so this decision may not have been recorded."
        );
    }
    const detail = (error && error.data && error.data.message) || (error && error.message);
    return detail
        ? _t("Your decision was not recorded (%s). The request is still waiting.", detail)
        : _t("Your decision was not recorded. The request is still waiting.");
}

export class TurnstoneApproval extends Component {
    static template = "turnstone_integration.TurnstoneApproval";
    static props = {
        action: { type: Object, optional: true },
        actionId: { type: [Number, Boolean], optional: true },
        "*": true,
    };

    setup() {
        this.notification = useService("notification");
        this.action = useService("action");
        this.orm = useService("orm");
        // The row id the table clicked, never a session id: one session can hold
        // several pending cycles and the decision is per cycle (#5977's synthetic
        // id encodes exactly that). `row_id` is what the table's button sends;
        // `approval_id` is accepted because a hand-written action might name it
        // that way, and a second spelling that silently decided nothing would be
        // worse than accepting both.
        const params = (this.props.action && this.props.action.params) || {};
        this.rowId = positiveInt(params.row_id || params.approval_id);
        this.state = useState({
            loading: true,
            error: null,
            // The whole `action_transcript()` payload: the call, the session's
            // facts, and the stream. One record, so the pane cannot show a
            // session name from one read and a transcript from another.
            session: null,
            messages: [],
            source: null,
            coverageNote: "",
            hiddenOlderNote: "",
            feedback: "",
            busy: null,
            // Set when there is nothing to decide: the row named a cycle that is
            // gone (a stale link, or a decision that landed in another tab).
            // Not an error — the table is the answer.
            gone: false,
        });

        // The chat's palette, from the payload: `action_transcript()` reads the
        // caller's own `res.users.turnstone_chat_theme` and sends it back, so
        // this screen draws on the chat's field in the chat's theme without a
        // second round trip for a colour. Light until the answer arrives, which
        // is the stylesheet's own default.
        this.state.theme = "light";

        onWillStart(() => this.load());
    }

    /** The palette attribute for the root, so the tokens resolve. */
    get themeAttr() {
        return this.state.theme === "dark" ? "dark" : "light";
    }

    /** The stream, read before anything may be decided. */
    async load() {
        if (!this.rowId) {
            this.state.loading = false;
            this.state.error = _t(
                "This screen needs the approval row it was opened for. Open it from Pending Approvals."
            );
            return;
        }
        let res;
        try {
            res = await this.orm.call(APPROVAL, "action_transcript", [[this.rowId]]);
        } catch (error) {
            // The stream could not be read: say why and draw no decision. A
            // decision taken with the stream hidden behind an error is a
            // decision nobody could make honestly (see `canDecide`).
            this.state.loading = false;
            this.state.error = decisionFailureMessage(error);
            return;
        }
        if (!res) {
            // The row named a cycle that has gone. Not an error: nothing is
            // waiting, and the table is where that is visible.
            this.state.loading = false;
            this.state.gone = true;
            return;
        }
        this.state.session = res;
        this.state.messages = res.messages || [];
        this.state.source = res.source || null;
        this.state.theme = res.theme === "dark" ? "dark" : "light";
        this.state.coverageNote = this._note(res);
        this.state.hiddenOlderNote = this._olderNote(res);
        this.state.loading = false;
    }

    /** The coverage note, when the chosen record begins late — a gap, stated. */
    _note(res) {
        if (!res || res.observed_from_start || !(res.observed_note || "").trim()) {
            return "";
        }
        return res.observed_note.trim();
    }

    /** How many older turns are held but not shown here — the bound, disclosed. */
    _olderNote(res) {
        if (!res || !(res.hidden_older > 0)) {
            return "";
        }
        return _t(
            "%(count)s older message(s) are held in Odoo but not shown here; this view is limited to the most recent %(shown)s.",
            { count: res.hidden_older, shown: (res.messages || []).length }
        );
    }

    get toolName() {
        return (this.state.session && this.state.session.tool_name) || _t("Tool call");
    }

    get intentSummary() {
        return (this.state.session && this.state.session.intent_summary) || "";
    }

    get preview() {
        return (this.state.session && this.state.session.preview) || "";
    }

    get hasPreview() {
        return Boolean(this.preview && this.preview.trim());
    }

    /** The turns this pane draws. Read-only: they are stored rows. */
    get messages() {
        return this.state.messages || [];
    }

    /**
     * Where the turns came from, when it is worth saying.
     *
     * `archive` is Odoo's own record of a workstream Turnstone has forgotten;
     * `view` is the chat's live mirror. They are different evidence, so a reader
     * deciding something final is told which one they are looking at. Silence
     * for `view` on a live session would be fine, but saying it once costs a
     * line and removes the question.
     */
    get sourceNote() {
        if (this.state.source === "archive") {
            return _t(
                "These turns come from Odoo's own archive of this conversation — Turnstone no longer holds it."
            );
        }
        return "";
    }

    /**
     * What the stream says about itself when it is empty, and what a reader
     * needs from it.
     *
     * `remote_gone` has two answers and they are not the same thing: a live
     * remote means the chat holds the view and this pane is a copy of it (open
     * the chat); a gone remote with no archive means there is genuinely nothing
     * stored. A bare "no records" over a session that is plainly running reads
     * as a broken screen.
     */
    get noTranscriptReason() {
        const session = this.state.session || {};
        if (session.remote_gone === false) {
            return _t(
                "Turnstone still has this conversation, so the thread is being read live in the chat. " +
                    "Open the chat to read it before you decide."
            );
        }
        return _t(
            "There is no transcript to show here: Odoo archived none of this conversation and the server " +
                "is not serving it. A decision is final, so read the chat before you make one."
        );
    }

    /** Who said this — the same rule the chat's thread uses. */
    speakerFor(message) {
        if (message.role === "user") {
            return _t("You");
        }
        if (message.role === "tool") {
            return _t("Tool result");
        }
        return _t("Agent");
    }

    /** A stored body, as markdown the escape-first renderer wrote. */
    renderBody(message) {
        return renderMarkdown(message.body);
    }

    /**
     * The buttons are drawn once there is something to decide against.
     *
     * An errored or still-loading read draws neither: a decision taken with the
     * stream hidden behind an error is one nobody could make honestly. A row
     * that is gone draws neither for the same reason — there is nothing left to
     * decide.
     */
    get canDecide() {
        return Boolean(
            this.rowId && !this.state.loading && !this.state.error && !this.state.gone
        );
    }

    /** Approve or Deny, once. The guard is synchronous, before the first await. */
    async decide(approved) {
        if (this.state.busy || !this.rowId || !this.canDecide) {
            return;
        }
        // Named rather than a bare `true`: the button that spins is the one that
        // was pressed, and a person can see which.
        this.state.busy = approved ? "approve" : "deny";
        try {
            // ONE call per click, and it is `action_decide()`'s: the session's
            // own `action_approve()` behind it, called once, so the remote reads
            // are not doubled and nothing races #detect into a duplicate turn.
            // Empty feedback is `null` (Python `None`), never `false`:
            // `action_decide()` accepts only `None` or a string and raises
            // "Feedback must be a string." on anything else — which would make
            // every decision from an empty box fail.
            const feedback = (this.state.feedback || "").trim();
            const res = await this.orm.call(APPROVAL, "action_decide", [
                [this.rowId],
                approved,
                feedback || null,
            ]);
            if (!res) {
                // The row left the table between the read and the click. Same
                // answer as `already_resolved`: nothing was recorded here.
                return this.answeredElsewhere();
            }
            if (res.answered_elsewhere) {
                return this.answeredElsewhere();
            }
            this.notification.add(
                approved
                    ? _t("Approved. The agent can carry on.")
                    : _t("Denied. The agent has been told."),
                { type: "success", title: _t("Turnstone") }
            );
            return this.backToTable();
        } catch (error) {
            // A failed decision: say why, and STAY on the row. The stream the
            // person was reading stays where it was and the buttons work again
            // (the `finally` clears `busy`).
            return this.failed(decisionFailureMessage(error));
        } finally {
            this.state.busy = null;
        }
    }

    /** The decision landed before this click. Say so; it is not a failure. */
    answeredElsewhere() {
        this.state.gone = true;
        this.notification.add(
            _t(
                "This request was already answered elsewhere, so nothing was recorded twice. The table is up to date."
            ),
            { type: "info", title: _t("Turnstone") }
        );
        return this.backToTable();
    }

    /** A failed decision: the server's reason, and the row left pending. */
    failed(message) {
        this.notification.add(message, { type: "danger", title: _t("Turnstone") });
    }

    /**
     * Back to the table, which is re-read from the session payload.
     *
     * Deliberately a navigation to the action rather than a local edit: the rows
     * are derived (#5977), so the resolved cycle has already left the payload. A
     * client that removed the row itself would be keeping a second copy of "what
     * is pending", which is the copy that goes wrong.
     */
    backToTable() {
        this.action.doAction("turnstone_integration.action_turnstone_approval");
    }

    /** Open the chat where a decision can also be made, and the live thread read. */
    async openChat() {
        let action;
        try {
            // The row's own `action_open_session()`, reused: it returns the same
            // client action the session's own button uses, so the two cannot
            // drift apart — and it re-reads the row through access first.
            action = await this.orm.call(APPROVAL, "action_open_session", [[this.rowId]]);
        } catch (error) {
            return this.failed(decisionFailureMessage(error));
        }
        if (action) {
            this.action.doAction(action);
        } else {
            // The row is gone, so there is no session to open by it.
            this.failed(
                _t("That request is no longer waiting, so there is no chat to open for it.")
            );
        }
    }
}

registry.category("actions").add("turnstone_integration.approval", TurnstoneApproval);
