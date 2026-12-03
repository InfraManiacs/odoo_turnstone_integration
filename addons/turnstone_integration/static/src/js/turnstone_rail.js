/** @odoo-module **/

import { useState } from "@odoo/owl";
import { rpc } from "@web/core/network/rpc";
import { _t } from "@web/core/l10n/translation";
import { user } from "@web/core/user";
import { browser } from "@web/core/browser/browser";
import {
    RECENTS_SIZE,
    matchesTitleFilter,
    railLabelIsDerived,
    railRowLabel,
    readRecents,
} from "@turnstone_integration/js/turnstone_local_state";

/**
 * The session rail (OTI-5873).
 *
 * `design/chat-inventory.md` is the authority on what may be drawn here: an
 * element is only rendered when a field backs it. Everything below degrades to
 * *absent*, never to a placeholder — a row with no `preview` has no preview
 * line, a row with no `favourite` has no star. Nothing is invented, and nothing
 * is faked to make the mockup look complete.
 *
 * Kept in its own module because the rail is a different concern from the
 * conversation, and because two of these helpers (relative time, the title
 * filter) are the sort of thing a later ticket will want to test on its own.
 *
 * The Recents ring is *not* here: it lives in `turnstone_local_state.js`,
 * beside the single-session pointer it grew out of (OTI-5876). The chat writes
 * both in one payload, so a ring kept here would be a second writer of one key
 * and the two would drift.
 */

/**
 * Routes the row sheet calls.
 *
 * These are the endpoints the organisation story (OTI-5872, OTI-5866) adds;
 * until one of them is deployed its call fails and the sheet says so in the
 * server's own words rather than pretending the action worked. Kept as one map
 * so aligning a name to whatever actually ships is a one-line change each,
 * instead of a hunt through five handlers.
 */
const RAIL_ROUTES = {
    rename: "/turnstone/session/rename",
    pin: "/turnstone/session/pin",
    favourite: "/turnstone/session/favourite",
    group: "/turnstone/session/group",
    groups: "/turnstone/session/groups",
    archive: "/turnstone/session/archive",
};

/**
 * `turnstone.session.last_activity` is a naive UTC ISO string (Python's
 * `isoformat()`), which `Date` would read as *local* time — an activity five
 * minutes old would show as five hours old east of UTC. Mark it UTC explicitly.
 */
function parseUtc(value) {
    if (!value || typeof value !== "string") {
        return null;
    }
    const iso = value.includes("T") ? value : value.replace(" ", "T");
    const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/.test(iso) ? iso : `${iso}Z`;
    const date = new Date(zoned);
    return Number.isNaN(date.getTime()) ? null : date;
}

/**
 * "2h ago", "Yesterday", "Tue", "Nov 20" — the mockup's scale.
 *
 * Deliberately not `Intl.RelativeTimeFormat`: that gives "2 hours ago" and
 * "in 3 days", and the rail needs one fixed width in every language so the
 * timestamp column does not jump between rows.
 */
export function relativeTime(value, now = new Date()) {
    const date = parseUtc(value);
    if (!date) {
        return "";
    }
    const seconds = Math.round((now.getTime() - date.getTime()) / 1000);
    if (seconds < 0) {
        // A clock that is slightly ahead of the server should read as "just
        // now", not as a countdown to a message that has already arrived.
        return _t("just now");
    }
    if (seconds < 60) {
        return _t("just now");
    }
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) {
        return _t("%(n)sm ago", { n: minutes });
    }
    const hours = Math.floor(minutes / 60);
    if (hours < 24) {
        return _t("%(n)sh ago", { n: hours });
    }
    const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const startOfThat = new Date(date.getFullYear(), date.getMonth(), date.getDate());
    const days = Math.round((startOfToday - startOfThat) / 86400000);
    if (days === 1) {
        return _t("Yesterday");
    }
    if (days < 7) {
        return date.toLocaleDateString(undefined, { weekday: "short" });
    }
    if (date.getFullYear() === now.getFullYear()) {
        return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    }
    return date.toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
        year: "numeric",
    });
}

/** The letter in the row's circle: the first character of the title. */
export function glyphInitial(name) {
    const text = (name || "").trim();
    if (!text) {
        return "?";
    }
    // Array.from, not [0]: a title can start with an emoji or an accented
    // letter that is two UTF-16 units, and half a surrogate pair renders as a
    // replacement box.
    return Array.from(text)[0].toUpperCase();
}

/**
 * Whether a row carries a field at all.
 *
 * `hasOwnProperty`, not a truthiness test: `favourite: false` means the
 * preference model answered "not a favourite", which is a fact worth trusting,
 * while the key being absent means this server does not have the field yet.
 * The sheet enables an action only in the first case.
 */
function hasField(row, key) {
    return !!row && Object.prototype.hasOwnProperty.call(row, key);
}

/**
 * How many rows a section may draw before the rail folds it on first load.
 *
 * The owner's complaint is the rail ballooning: a few hundred conversations,
 * every section drawn, nothing findable. Past this many rows a section is
 * worth more as a heading carrying its count than as a wall of rows — and the
 * count is what makes that honest, because a folded section that says "238" is
 * a section you can open, not one that is empty.
 *
 * Four, not one: a section a reader can take in at a glance should just be
 * there. Folding three conversations to save three lines is noise added to
 * save nothing, and it is what makes a collapsed-by-default rail look empty.
 */
export const RAIL_AUTO_FOLD_OVER = 4;

/**
 * The sections never folded on first load, whatever their size.
 *
 * These three are where a returning reader looks first — the conversations this
 * browser opened, the ones deliberately pinned and the ones deliberately
 * starred — so folding them by count would hide exactly the rows a person
 * opened the rail for. A large Favourites is a large *deliberate* list, and it
 * is still the right thing to show.
 *
 * `filter` is the fourth for a different reason: a reader who typed a query is
 * asking to see the matches, and folding the matches away would answer with a
 * count of the thing they asked for instead of the thing they asked for.
 */
const RAIL_ALWAYS_OPEN = new Set(["recents", "pinned", "favourites", "filter"]);

/**
 * Rail behaviour for the chat component.
 *
 * A mixin rather than a rewrite of `TurnstoneChat`: the conversation side of
 * that component is another ticket's file, and this one only needs to add
 * getters and handlers. `this.rail` is its own `useState`, so nothing here can
 * disturb the state the polling loop owns.
 */
export function RailMixin(Base) {
    return class TurnstoneRail extends Base {
        setup() {
            super.setup();
            // A mixin's setup runs before the base class's, so `this.uid` and
            // `this.storage` are not assigned yet — read them from the same
            // two modules the base class uses.
            this.rail = useState({
                filter: "",
                // The row whose sheet is open, or null.
                sheetId: null,
                // Inline rename in the sheet.
                renaming: false,
                renameDraft: "",
                // Inline "name this group" in the sheet.
                newGroupPrompt: false,
                newGroupDraft: "",
                // The caller's groups, once the group model is deployed.
                groups: [],
                // Which sections the reader has collapsed, by section key.
                //
                // Component state, for the same reason `openRuns` in
                // turnstone_chat.js is: the rail is re-rendered from a 2s poll,
                // so a `<details>` (or a CSS `:target`, or `hidden` flipped from
                // the DOM) would be rebuilt open under the reader. A section the
                // reader closed has to stay closed across every poll, not one.
                //
                // Collapsed is an entry carrying `true` (OTI-5932).
                //
                // Only a reader's own choice is ever written here. The default
                // fold for a long section is *not* seeded into this map, and
                // that is deliberate: a seeded entry cannot tell "the reader
                // opened the section the rail folded" from "the reader closed
                // a section the rail left open", because `false` and absent mean
                // different things to the next poll. `railGroupCollapsed` reads
                // this first and falls back to the one-time default.
                collapsedGroups: {},
                // An action in flight, so the sheet can lock that one option.
                busy: null,
                // `{sessionId, at}` for the conversations this browser
                // opened recently, newest first — read once, then kept
                // current by `rememberSession()` in turnstone_chat.js. In
                // state, not a plain field, because the rail re-renders from
                // it; and never re-read from storage inside a getter, because
                // the 2s poll calls those getters.
                recents: this.railReadRecents(),
            });
        }

        /**
         * Adopt the caller's groups from a payload, when the server sends them.
         *
         * OTI-5872 owns the group routes and the field names. Whichever shape
         * the list arrives in, the rail only needs `{id, name}`; anything else
         * is left as it was rather than guessed at. Absent today, so the rail
         * simply has no group sections, and "File in a group" says why.
         */
        syncRailGroups(payload) {
            if (!payload) {
                return;
            }
            const groups = payload.groups ?? payload.session_groups;
            if (!Array.isArray(groups)) {
                return;
            }
            this.rail.groups = groups
                .filter((g) => g && g.id && g.name)
                .map((g) => ({ id: g.id, name: g.name }));
        }

        /** Markup calls this before the base setup has run; see the note above. */
        railReadRecents() {
            return readRecents(user.userId, browser.localStorage);
        }

        // -- shape of the list -------------------------------------------------

        /**
         * Classify one row into the group it belongs to.
         *
         * **The precedence, highest claim first (OTI-5955):**
         *
         *     1. pinned        — the strongest explicit act: "keep this at hand",
         *                        wherever else it is filed
         *     2. favourite     — an explicit mark too, a list the reader built
         *     3. group:<id>    — the reader's own folder: an explicit filing
         *     4. recents       — NOT a decision by the reader; a record of what
         *                        this browser happened to open
         *     5. rest          — Everything else
         *
         * The rule behind it: **an explicit filing beats an implicit record.**
         * Recents is written by the act of opening a conversation (and
         * `railRecents` puts the currently-open one first), so while it won over
         * everything, filing a chat into a group could never show: the chat
         * stayed in Recents, and opening it to check moved it to the top of
         * Recents. Groups then drew no header at all (an empty section is not
         * rendered), which read as "the groups never show up".
         *
         * Pinned and Favourite stay above a group because both are single
         * deliberate flags on the row that would otherwise be *unobservable* —
         * a favourited chat filed into a folder would never appear in the list
         * the reader starred it into — while a filed chat is still visibly in
         * Recents' sibling section either way.
         *
         * This is classification only. The order the sections are *drawn* in is
         * `railGroups`', and it is unchanged.
         *
         * A session is in exactly one section — the mockup draws the same chat
         * under "Recents" and "Pinned" only because it is a static picture; in
         * a live list a duplicate row is two handles on one conversation that
         * can disagree about selection.
         */
        railSectionOf(row, recents) {
            if (hasField(row, "pinned") && row.pinned) {
                return "pinned";
            }
            if (hasField(row, "favourite") && row.favourite) {
                return "favourites";
            }
            if (hasField(row, "group_id") && row.group_id) {
                return `group:${row.group_id}`;
            }
            if (recents.includes(row.id)) {
                return "recents";
            }
            return "rest";
        }

        /** Root rows only: a subagent is drawn beneath its parent, not beside. */
        get railRoots() {
            return (this.state.sessions || []).filter((s) => !s.parent_ws_id);
        }

        /** Children of `root`, in the server's order (already newest first). */
        railChildren(root) {
            if (!root.ws_id) {
                return [];
            }
            return (this.state.sessions || []).filter((s) => s.parent_ws_id === root.ws_id);
        }

        /**
         * The filter, as the mockup's "Titles only" promise describes it.
         *
         * `matchesTitleFilter` is the tested definition (it is also what
         * `tests/test_chat_local_state.py` drives, against this same file
         * pair). Keeping the rule in one function means the note in the
         * template and the code cannot drift: both search name, agent name and
         * skill, and nothing else.
         */
        railMatches(row) {
            return matchesTitleFilter(row, this.rail.filter);
        }

        /**
         * The list, sectioned. Each section carries its label, its rows and —
         * where the section rests on something the server does not send yet —
         * an honest note instead of silent emptiness.
         */
        get railGroups() {
            const filter = (this.rail.filter || "").trim();
            if (filter) {
                // One flat section while filtering: sections would scatter the
                // hits and the whole point of a filter is to see them together.
                const hits = this.railRoots.filter((r) => this.railMatches(r));
                const rows = [];
                for (const root of hits) {
                    rows.push({ ...root, depth: 0 });
                    for (const kid of this.railChildren(root)) {
                        if (this.railMatches(kid)) {
                            rows.push({ ...kid, depth: 1 });
                        }
                    }
                }
                return [
                    {
                        key: "filter",
                        label: _t("Filter “%(q)s” — titles, agent names, skills", { q: filter }),
                        rows,
                    },
                ];
            }

            const recents = this.railRecents;
            // `openedAt` per session, from the ring, read here once per render
            // rather than per row: `railGroups` already runs on every poll, and
            // a per-row storage read would be one `localStorage.getItem()` per
            // row per 2 seconds. The ring is a field, so this is a map lookup.
            const openedAt = new Map(
                (this.rail.recents || []).map((entry) => [entry.sessionId, entry.at])
            );
            const buckets = new Map();
            for (const root of this.railRoots) {
                const key = this.railSectionOf(root, recents);
                if (!buckets.has(key)) {
                    buckets.set(key, []);
                }
                buckets
                    .get(key)
                    .push({ ...root, depth: 0, openedAt: openedAt.get(root.id) || null });
                for (const kid of this.railChildren(root)) {
                    buckets
                        .get(key)
                        .push({ ...kid, depth: 1, openedAt: openedAt.get(kid.id) || null });
                }
            }

            const out = [];
            // `mine` is the whole difference between a derived section and the
            // reader's own folder (OTI-5956): a folder they created is a thing
            // they made, so it is drawn whether or not anything is filed into
            // it — the alternative is a group that looks like it never saved.
            // `recents`, `pinned`, `favourites` and `rest` are *computed* from
            // the rows, so a section claiming a row it has none of would be a
            // header over nothing: they are still drawn only when they hold
            // one. See `railVisibleGroups`.
            const take = (key, label, { note, noteTitle, footer, mine = false } = {}) => {
                const rows = buckets.get(key) || [];
                if (rows.length || mine) {
                    out.push({ key, label, note, noteTitle, footer, rows, mine });
                }
            };
            // The badge is the point, not decoration: the list this section
            // draws is this browser's own note, and it does not follow the user
            // to another machine. Carrying it across devices needs a server
            // field on the preference row (`last_opened_at`), which is a
            // separate ticket.
            const recentsBadge = _t("local, this device");
            const recentsBadgeTitle = _t(
                "Kept in this browser only — these conversations are not synced to your other devices."
            );
            // What the badge covers, in the mockup's words: the chat already
            // reopened your one last conversation from this store; this is that
            // same note kept for the last eight. What it would take to carry it
            // across devices is named rather than promised.
            const recentsFooter = _t(
                "This list is kept in this browser, not on the server: the last %(n)s conversations you opened here, in order. It does not follow you to another device or another browser — that needs a server-side last-opened time.",
                { n: RECENTS_SIZE }
            );
            take("recents", _t("Recents"), {
                note: recentsBadge,
                noteTitle: recentsBadgeTitle,
                footer: recentsFooter,
            });
            take("pinned", _t("Pinned"));
            take("favourites", _t("Favourites"));
            for (const group of this.rail.groups || []) {
                // `mine`: the reader named this folder, so it is drawn with a
                // count of 0 rather than vanishing until something is filed
                // into it (OTI-5956).
                take(`group:${group.id}`, group.name, { mine: true });
            }
            take("rest", _t("Everything else"));
            return out;
        }

        /**
         * The sections the template draws, in order.
         *
         * A section with nothing under it is normally not drawn at all — a
         * label, a count of 0 and a chevron that opens onto nothing is a worse
         * shape than a long list. That rule is about **derived** sections
         * (`recents`, `pinned`, `favourites`, `rest`), which exist only because
         * a row claims them, and about the `filter` section, which exists only
         * to hold hits.
         *
         * A folder the reader made is different (OTI-5956): it exists because
         * they created it, not because something was filed into it. Dropping it
         * while empty made a freshly created group invisible — the reader's
         * group had not saved — so `mine` sections are kept with zero rows, and
         * draw `0` beside their name. It is drawn through the same label, the
         * same count and the same fold as any other section, so an empty folder
         * still collapses.
         */
        get railVisibleGroups() {
            return this.railGroups.filter((group) => group.mine || group.rows.length > 0);
        }

        /**
         * True when the list has nothing to show and the empty state should.
         *
         * Read off `railVisibleGroups`, not `railGroups`, so it cannot disagree
         * with what is drawn: the moment a header is on screen (an empty folder
         * is one), the rail is not showing its empty state.
         */
        get railEmpty() {
            return this.railVisibleGroups.length === 0;
        }

        /** True when a filter is hiding every row (as opposed to no sessions). */
        get railFilteredEmpty() {
            return !!(this.rail.filter || "").trim() && this.railEmpty;
        }

        // -- folding a section --------------------------------------------------

        /**
         * Is this section folded shut?
         *
         * Read by the template for both the rows (they are not drawn) and the
         * label's `aria-expanded`, so the two can never disagree: one answer is
         * the whole truth about what is on screen.
         *
         * A reader's own choice in `rail.collapsedGroups` always wins. Absent
         * there, the section follows the first-render default (OTI-5932) —
         * which is a *function of the section*, not a stored decision, so a
         * section that grows past the fold threshold after a poll is still
         * open if the reader opened it. That is the difference that makes the
         * default safe: it is re-evaluated, but the reader's answer to it is
         * not.
         */
        railGroupCollapsed(group) {
            const chosen = this.rail.collapsedGroups[group.key];
            return chosen === undefined ? this.foldOnFirstRender(group) : !!chosen;
        }

        /**
         * Whether a section starts folded (OTI-5932).
         *
         * Chosen per section so the rail is neither empty nor a wall: the
         * sections a returning reader looks for first stay open, and any other
         * section longer than `RAIL_AUTO_FOLD_OVER` starts folded with its
         * count showing. A rail holding three conversations therefore renders
         * exactly as it did before this rule existed — nothing folded, nothing
         * to un-fold — while a rail holding two hundred renders as a handful of
         * headings that open.
         */
        foldOnFirstRender(group) {
            if (RAIL_ALWAYS_OPEN.has(group.key)) {
                return false;
            }
            return group.rows.length > RAIL_AUTO_FOLD_OVER;
        }

        /**
         * Fold or unfold one section.
         *
         * Held in component state rather than left to `<details>` or a CSS
         * class toggled from the DOM, because the rail is re-rendered from a 2s
         * poll: anything the browser owns would be rebuilt in its default state
         * under the reader's cursor. This is `toggleRun`'s reasoning, applied to
         * the list, and it is deliberately `toggleRun`'s shape too — an
         * assignment on the reactive object, never a `delete`, so Owl's proxy
         * records it whether this is the first click on the key or the second.
         *
         * Writing `false` as well as `true` is what makes the click final: the
         * default is overridden for this section from the first click on, in
         * both directions, so a section the reader opened never re-folds under
         * them when a poll makes it longer.
         *
         * The key is the section's own `group.key` (`recents`, `pinned`, `rest`,
         * `filter`, `group:<id>`), so a section keeps its fold when the rows
         * inside it change — a rename or a new conversation does not unfold it.
         */
        toggleRailGroup(key) {
            const group = this.railVisibleGroups.find((g) => g.key === key);
            if (!group) {
                return;
            }
            this.rail.collapsedGroups[key] = !this.railGroupCollapsed(group);
        }

        // -- what this browser remembers ---------------------------------------

        /**
         * Conversations this browser opened recently, newest first.
         *
         * The open session counts as the newest by definition, whether or not
         * the ring had been updated yet — a restore after a reload lands here
         * too, which is the case the section exists for. Read-only: it must not
         * write, because `railGroups` (and therefore this) is re-evaluated on
         * every 2s poll.
         */
        get railRecents() {
            const current = this.state.session?.id;
            const ring = (this.rail.recents || []).map((entry) => entry.sessionId);
            const ids = current ? [current, ...ring.filter((id) => id !== current)] : ring;
            return ids.slice(0, RECENTS_SIZE);
        }

        // -- row helpers used by the template ----------------------------------

        glyphFor(row) {
            return glyphInitial(row?.name);
        }

        /**
         * The row's timestamp.
         *
         * In Recents that is **when this browser switched to it** — the stamp
         * the ring carries onto the row as `openedAt` — because ten minutes of
         * careful reading is definitely recent and produces no activity at
         * all. Everywhere else it is `last_activity`, the server's view of the
         * conversation.
         */
        timeFor(row) {
            return relativeTime(row?.openedAt || row?.last_activity);
        }

        /**
         * "86 messages", or nothing at all.
         *
         * Omitted at 0 rather than shown as "0 messages": a draft's count is
         * the absence of a history, not a fact worth a badge. That is the rule
         * the sidebar already followed and the mockup keeps.
         */
        countLabel(row) {
            const n = row?.message_count;
            if (!n) {
                return "";
            }
            return n === 1 ? _t("1 message") : _t("%(n)s messages", { n });
        }

        /**
         * Why a sheet action is not offered, in language a user can act on.
         *
         * This is the honest half of building to a mockup whose backing fields
         * are still landing: the option is drawn (the design says so), and it
         * says which piece of the server it is waiting for rather than either
         * vanishing or silently doing nothing.
         */
        railUnavailable(name) {
            return {
                pin: _t("needs server support"),
                favourite: _t("needs server support"),
                group: _t("needs server support"),
                newGroup: _t("needs server support"),
                archive: _t("needs server support"),
            }[name] || "";
        }

        get railNoMatchLabel() {
            return _t("Nothing matches “%(q)s”", { q: this.rail.filter || "" });
        }

        /**
         * What the row's title slot draws (OTI-5902).
         *
         * Delegated to `railRowLabel` so the precedence — user rename / adopted
         * title, then the derived first-message label, then the placeholder —
         * lives in the one module the tests can drive with `node`, next to the
         * filter it has to stay honest against. Display only: the rename box
         * and the rename route still work on `row.name`.
         */
        railLabel(row) {
            return railRowLabel(row);
        }

        /**
         * The row's second line, or nothing.
         *
         * `preview` is added to the list payload by OTI-5868. Until then the
         * key is simply absent and the line is simply not drawn: a stand-in
         * ("No preview yet", the first message) would be a claim about a
         * conversation the rail has not read.
         *
         * Suppressed when the title slot is already showing this same label
         * (`railLabelIsDerived`): an untitled row would otherwise print the one
         * message twice, one line above the other.
         */
        previewFor(row) {
            if (railLabelIsDerived(row)) {
                return null;
            }
            const preview = row?.preview;
            return typeof preview === "string" && preview.trim() ? preview.trim() : null;
        }

        /** Which sheet actions this server can actually carry out. */
        railActionAvailable(name, row) {
            switch (name) {
                case "favourite":
                    return hasField(row, "favourite");
                case "pin":
                    return hasField(row, "pinned");
                case "group":
                    return hasField(row, "group_id") && (this.rail.groups || []).length > 0;
                case "newGroup":
                    return hasField(row, "group_id");
                case "archive":
                    return hasField(row, "active");
                case "rename":
                    // The name is writable today and survives sync; only the
                    // route is new. Offered, and its failure is reported in the
                    // server's words if the route is not deployed yet.
                    return true;
                default:
                    return false;
            }
        }

        // -- actions ------------------------------------------------------------

        /**
         * Open a conversation from the rail.
         *
         * No remembering here: `pickSession` → `openSession` → `rememberSession`
         * is the one path that writes the pointer and the ring, with the
         * agent and connection the session actually carries. Writing the ring
         * here too would be a second writer, and one that could only guess at
         * the fields the fallback key needs.
         */
        openRailRow(row) {
            return this.pickSession(row.id);
        }

        openRowSheet(row) {
            this.rail.sheetId = row.id;
            this.rail.renaming = false;
            this.rail.renameDraft = row.name || "";
        }

        closeRowSheet() {
            this.rail.sheetId = null;
            this.rail.renaming = false;
            this.rail.renameDraft = "";
            this.rail.busy = null;
        }

        get sheetRow() {
            if (!this.rail.sheetId) {
                return null;
            }
            return (
                (this.state.sessions || []).find((s) => s.id === this.rail.sheetId) ||
                (this.state.session?.id === this.rail.sheetId ? this.state.session : null)
            );
        }

        startRename() {
            this.rail.renaming = true;
            this.rail.renameDraft = this.sheetRow?.name || "";
        }

        onRenameKeydown(ev) {
            if (ev.key === "Enter") {
                ev.preventDefault();
                this.commitRename();
            } else if (ev.key === "Escape") {
                ev.preventDefault();
                this.rail.renaming = false;
            }
        }

        /**
         * Run one sheet action, reporting a missing route as a missing route.
         *
         * The endpoints live in `RAIL_ROUTES` and are deployed by their own
         * tickets. A call that arrives before its route does fails, and the
         * user is told that in the server's words — never a silent no-op, and
         * never a local optimistic change that the next poll would undo.
         */
        async railAction(name, payload, { close = true } = {}) {
            if (this.rail.busy) {
                return;
            }
            this.rail.busy = name;
            try {
                const res = await rpc(RAIL_ROUTES[name], payload);
                if (res && res.error) {
                    this.fail(res.error);
                    return false;
                }
                if (res && res.sessions) {
                    this.state.sessions = res.sessions;
                } else {
                    await this.refreshSidebar();
                }
                if (close) {
                    this.closeRowSheet();
                }
                return true;
            } catch (error) {
                const detail =
                    (error && error.data && error.data.message) || (error && error.message);
                this.fail(
                    detail
                        ? _t("That did not go through (%(detail)s).", { detail })
                        : _t("That did not go through — the server has no route for it yet.")
                );
                return false;
            } finally {
                this.rail.busy = null;
            }
        }

        async commitRename() {
            const row = this.sheetRow;
            const name = (this.rail.renameDraft || "").trim();
            if (!row || !name || name === row.name) {
                this.rail.renaming = false;
                return;
            }
            const ok = await this.railAction("rename", { session_id: row.id, name }, { close: false });
            if (ok) {
                this.rail.renaming = false;
                // The open conversation's own header reads the same title.
                if (this.state.session?.id === row.id) {
                    this.state.session.name = name;
                }
            }
        }

        async toggleFavourite() {
            const row = this.sheetRow;
            if (!row || !this.railActionAvailable("favourite", row)) {
                return;
            }
            await this.railAction("favourite", { session_id: row.id, favourite: !row.favourite });
        }

        async togglePin() {
            const row = this.sheetRow;
            if (!row || !this.railActionAvailable("pin", row)) {
                return;
            }
            await this.railAction("pin", { session_id: row.id, pinned: !row.pinned });
        }

        async fileInGroup(group) {
            const row = this.sheetRow;
            if (!row || !this.railActionAvailable("group", row)) {
                return;
            }
            await this.railAction("group", { session_id: row.id, group_id: group.id });
        }

        async archiveRow() {
            const row = this.sheetRow;
            if (!row || !this.railActionAvailable("archive", row)) {
                return;
            }
            const active = row.active === undefined ? true : row.active;
            await this.railAction("archive", { session_id: row.id, active: !active });
        }

        /**
         * "New chat", which is the form the rail already had — pick a saved
         * agent, build a custom one, or attach to work running outside Odoo.
         */
        startNewGroup() {
            this.rail.newGroupPrompt = true;
            this.rail.newGroupDraft = "";
        }

        onNewGroupKeydown(ev) {
            if (ev.key === "Enter") {
                ev.preventDefault();
                this.commitNewGroup(this.rail.newGroupDraft);
            } else if (ev.key === "Escape") {
                ev.preventDefault();
                this.rail.newGroupPrompt = false;
            }
        }

        async commitNewGroup(name) {
            const label = (name || "").trim();
            this.rail.newGroupPrompt = false;
            if (!label) {
                return;
            }
            const row = this.sheetRow;
            this.rail.busy = "newGroup";
            try {
                const res = await rpc(RAIL_ROUTES.groups, { name: label });
                if (res && res.error) {
                    return this.fail(res.error);
                }
                const group = res && res.group;
                if (group && group.id) {
                    this.rail.groups = [...(this.rail.groups || []), group];
                    this.rail.busy = null;
                    if (row) {
                        await this.railAction("group", { session_id: row.id, group_id: group.id });
                    }
                }
            } catch (error) {
                const detail =
                    (error && error.data && error.data.message) || (error && error.message);
                this.fail(
                    detail
                        ? _t("That did not go through (%(detail)s).", { detail })
                        : _t("That did not go through — the server has no route for it yet.")
                );
            } finally {
                this.rail.busy = null;
            }
        }

        /** The 60+20 window is a server constraint, so the note says so. */
        openSessionsApp() {
            return this.action.doAction("turnstone_integration.action_turnstone_session");
        }
    };
}
