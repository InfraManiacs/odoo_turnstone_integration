/** @odoo-module **/

/**
 * The two things Agent Chat keeps in this browser and nowhere else (OTI-5876).
 *
 * 1. **Recents** — the last ~8 conversations this browser opened, newest
 *    first, each with the time the browser switched to it. The top entry is
 *    also the single-session pointer the chat already restored on mount, so
 *    the ring extends that behaviour rather than running beside it: one
 *    payload, one write, no way for "reopen where I was" and "my recent
 *    conversations" to disagree.
 * 2. **The title filter** — whether a list row matches what was typed in the
 *    search field. Titles only: `name`, `agent_name`, `skill`, which is
 *    exactly what `_as_list_item()` sends. It cannot see inside a
 *    conversation, and the template says so, because a filter that silently
 *    searches less than the reader assumes is worse than no filter.
 *
 * WHY THIS IS ITS OWN MODULE, WITH NO IMPORTS
 *
 * Both are pure functions over a `storage` object (Odoo's
 * `browser.localStorage` in the app, a two-line fake in a test). This file
 * imports nothing, so `node` can import the *shipped* file and call it —
 * `tests/test_chat_local_state.py` does exactly that, against this file and
 * not against a copy. A copy proves the copy works.
 *
 * It also serves two components: `turnstone_chat.js` owns the pointer and
 * writes the ring, `turnstone_rail.js` reads the ring to draw the Recents
 * section. Two writers of one key is how a ring and a pointer drift apart, so
 * the storage format lives here, once.
 *
 * WHAT IT DOES NOT DO
 *
 * Nothing here talks to the server, and nothing here is *data*: losing this
 * store costs one empty picker and eight forgotten rows. That is why every
 * entry point swallows storage exceptions (Safari private browsing throws on
 * `setItem`, a full quota throws too) instead of failing the chat. It also
 * carries no user-facing strings, so it needs no `_t`: the labels live in the
 * template, where translators look.
 */

/**
 * Where the chat remembers what this user was looking at.
 *
 * Keyed by user id, and the user id is stored inside the value too: Odoo does
 * not clear localStorage on logout, so on a shared browser the next person to
 * sign in must not inherit the previous one's conversation. Per-user keys make
 * that impossible, and the uid in the payload catches a store that was copied
 * or hand-edited into another user's key.
 *
 * **Deliberately not bumped for the ring buffer.** The payload grew a
 * `recents` array; it did not change the meaning of any existing key. A
 * payload written before this ticket still restores exactly as it did (see
 * `readStoredSession`), and one written now is read by the old code by
 * ignoring the extra key. A version bump changes the key, which would throw
 * every user's pointer away for no gain — the KB rule ("a version bump must
 * change STORAGE_VERSION") is about a *break*, and this is not one. The key
 * stays `turnstone_integration.chat.v1`, as the ticket requires.
 */
export const STORAGE_VERSION = 1;

export const storageKey = (uid) =>
    uid ? `turnstone_integration.chat.v${STORAGE_VERSION}.uid:${uid}` : null;

/** How many conversations "Recents" remembers. The mockup says ~8. */
export const RECENTS_SIZE = 8;

/** A session id as JSON can carry it: a positive integer, or null. */
export function positiveInt(value) {
    const n = Number(value);
    return Number.isInteger(n) && n > 0 ? n : null;
}

/** An ISO string back to a Date, or null. The stamp is written, never trusted. */
function parseStamp(value) {
    if (typeof value !== "string" || !value) {
        return null;
    }
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
}

/** In-memory `{sessionId, at}` → the stored `{session_id, at}`. */
const toStored = (ring) => ring.map((entry) => ({ session_id: entry.sessionId, at: entry.at }));

/** The stored payload for `uid`, or null. Never throws. */
function readPayload(uid, storage) {
    const key = storageKey(uid);
    if (!key || !storage) {
        return null;
    }
    try {
        const raw = storage.getItem(key);
        if (!raw) {
            return null;
        }
        const data = JSON.parse(raw);
        if (!data || Number(data.uid) !== Number(uid)) {
            // Copied, hand-edited, or another user's store: not ours to read.
            return null;
        }
        return data;
    } catch {
        // Corrupt JSON, or storage disabled: remembering a session is a
        // convenience and must never be the reason the chat fails to open.
        return null;
    }
}

/** Write (or, with a null payload, clear) the store. Never throws. */
function writePayload(uid, storage, payload) {
    const key = storageKey(uid);
    if (!key || !storage) {
        return false;
    }
    try {
        if (!payload) {
            storage.removeItem(key);
            return true;
        }
        storage.setItem(key, JSON.stringify({ uid, version: STORAGE_VERSION, ...payload }));
        return true;
    } catch {
        // Private mode or a full quota. Losing the pointer costs one empty
        // picker; throwing here would cost the whole chat.
        return false;
    }
}

/**
 * The ring, cleaned up. Reads the **stored** shape: `{session_id, at}`.
 *
 * Anything that is not a positive integer is dropped rather than trusted: a
 * hand-edited store must not be able to make the chat open session 0, a
 * string, or `NaN`. Duplicates collapse to their first (newest) position — the
 * ring's whole job is that one conversation appears once in the list.
 *
 * **Array order is the order.** It is not re-sorted by `at`: every write puts
 * the session it is remembering at index 0, so position already means "how
 * recently this browser switched to it", and sorting by a wall clock would
 * only add a way to get it wrong (a hand-edited store, a clock that jumped
 * back an hour, two machines). The stamp is for the reader — "opened 2h ago" —
 * and an unparseable one is kept as null rather than dropping the row.
 */
function normaliseRing(entries) {
    if (!Array.isArray(entries)) {
        return [];
    }
    const seen = new Set();
    const out = [];
    for (const entry of entries) {
        const sessionId = positiveInt(entry && entry.session_id);
        if (!sessionId || seen.has(sessionId)) {
            continue;
        }
        seen.add(sessionId);
        const at = parseStamp(entry.at);
        out.push({ sessionId, at: at ? at.toISOString() : null });
        if (out.length === RECENTS_SIZE) {
            break;
        }
    }
    return out;
}

/**
 * Conversations this browser opened recently, newest first: `{sessionId, at}`.
 *
 * A store written before the ring existed holds one pointer and no list. That
 * session is the newest thing this browser is known to have opened, so it is
 * the ring's single entry rather than a gap — which is also what makes "reopen
 * the one session" the *top* of this list instead of a parallel mechanism. Its
 * `at` is null: the old payload never recorded when, and inventing a time
 * would be a small lie about a real conversation. The next
 * `rememberOpenSession()` gives it one.
 */
export function readRecents(uid, storage) {
    const data = readPayload(uid, storage);
    if (!data) {
        return [];
    }
    const ring = normaliseRing(data.recents);
    if (ring.length) {
        return ring;
    }
    const legacy = positiveInt(data.session_id);
    return legacy ? [{ sessionId: legacy, at: null }] : [];
}

/**
 * The remembered session for `uid`, or null.
 *
 * Unchanged from before the ring: the same key, the same fields, the same
 * refusals. That is the "nothing regresses" half of the ticket — this function
 * is what `restoreSession()` calls, and it must keep answering the same thing
 * for a store it has never seen the ring in.
 */
export function readStoredSession(uid, storage) {
    const data = readPayload(uid, storage);
    if (!data) {
        return null;
    }
    const sessionId = positiveInt(data.session_id);
    if (!sessionId) {
        return null;
    }
    return {
        sessionId,
        agentId: positiveInt(data.agent_id),
        agentName: typeof data.agent_name === "string" ? data.agent_name : null,
        connectionId: positiveInt(data.connection_id),
    };
}

/**
 * Remember the open session — pointer and ring in one write — or, with a null
 * `value`, clear the pointer.
 *
 * Returns `{recents, changed}`. `changed` false means the store already said
 * exactly this and **nothing was written**; `turnstone_chat.js` uses that to
 * keep the 2-second poll off the storage entirely. Remembering a session is
 * the kind of thing a poll calls constantly, and a ring that rewrote itself
 * (and restamped its top) on every tick would turn a quiet conversation into a
 * write plus a re-render every two seconds.
 *
 * Clearing keeps the ring: closing a conversation means "do not reopen this on
 * the next load", not "pretend I never had it" — the Recents section is
 * exactly the list of chats you had.
 */
export function rememberOpenSession(uid, storage, value, now = new Date()) {
    const data = readPayload(uid, storage) || {};
    const ring = normaliseRing(data.recents);

    if (!value) {
        return {
            recents: ring,
            changed: writePayload(
                uid,
                storage,
                ring.length ? { recents: toStored(ring) } : null
            ),
        };
    }

    const sessionId = positiveInt(value.sessionId);
    if (!sessionId) {
        return { recents: ring, changed: false };
    }
    const agentId = positiveInt(value.agentId);
    const agentName = typeof value.agentName === "string" ? value.agentName : null;
    const connectionId = positiveInt(value.connectionId);

    const alreadyTop = ring.length > 0 && ring[0].sessionId === sessionId;
    const samePointer =
        positiveInt(data.session_id) === sessionId &&
        (positiveInt(data.agent_id) || null) === agentId &&
        (typeof data.agent_name === "string" ? data.agent_name : null) === agentName &&
        (positiveInt(data.connection_id) || null) === connectionId;
    if (alreadyTop && samePointer) {
        return { recents: ring, changed: false };
    }

    // The stamp means "when this browser switched to this conversation". A
    // session moving up the ring is a switch, so it is stamped now; a session
    // already on top that is merely rewritten (its agent name arrived, say) is
    // not, and keeps the time it was opened at. The poll never reaches this
    // branch at all — the `alreadyTop && samePointer` return above catches it
    // — so nothing here can restamp a conversation just because a tab sat
    // open.
    const when = now instanceof Date && !Number.isNaN(now.getTime()) ? now : new Date();
    const previous = ring.find((entry) => entry.sessionId === sessionId);
    const top = {
        sessionId,
        at: alreadyTop && previous ? previous.at : when.toISOString(),
    };
    // On the way to storage the entry is `session_id`; on the way out it is
    // `sessionId`. `normaliseRing` reads the stored shape, so it is handed the
    // stored one and the returned list is converted once, here.
    const stored = normaliseRing([
        { session_id: top.sessionId, at: top.at },
        ...ring
            .filter((e) => e.sessionId !== sessionId)
            .map((e) => ({ session_id: e.sessionId, at: e.at })),
    ]);

    const changed = writePayload(uid, storage, {
        session_id: sessionId,
        agent_id: agentId,
        agent_name: agentName,
        connection_id: connectionId,
        recents: toStored(stored),
    });
    return { recents: stored, changed };
}

/**
 * How much of the derived label a rail row shows.
 *
 * About one line at the rail's 400 px, and shorter than `PREVIEW_LENGTH` (140)
 * because a title slot is narrower than the preview line under it: past ~60
 * characters the row wraps and stops being a scannable list. The ellipsis is
 * counted in the budget, so the label never exceeds it.
 */
export const RAIL_LABEL_LENGTH = 60;

/**
 * The text the rail draws in a row's TITLE slot.
 *
 * Precedence, highest first — and each step is a field, never an invention:
 *
 * 1. **the row's own title** (`row.name`): a name the user typed, or the one
 *    `_detail_vals()` adopted from Turnstone. `name_is_placeholder` is false
 *    once either has happened, so nothing here can override it.
 * 2. **the title is still the placeholder**: stand in the bounded last-thing-
 *    the-user-said label (`preview`, OTI-5868), clipped to `RAIL_LABEL_LENGTH`.
 *    This is what tells two chats of the same agent apart before either has a
 *    title — the whole point of OTI-5902, because the previous fallback WAS the
 *    agent's name, so a rail of Agent-card chats read `Mock Chat Agent` over
 *    and over.
 * 3. **no preview yet** (a brand-new draft nobody has said anything in): the
 *    placeholder itself. Nothing has been read about this conversation, so
 *    there is nothing to say about it — see `design/chat-inventory.md`'s rule
 *    that an element is drawn only when a field backs it.
 *
 * Deliberately a pure function of one row, exported here rather than living in
 * `turnstone_rail.js`, because this module is the one the tests can drive with
 * `node` (it imports nothing). It is also *display only*: `row.name` is what
 * the rename box edits and what survives sync, so substituting a label can
 * never be mistaken for a rename.
 *
 * Note the one deliberate asymmetry: `matchesTitleFilter` does NOT search the
 * preview, so a placeholder row whose visible label is its preview is not
 * found by words only that label shows. That is the existing, documented
 * promise ("titles, agent names, skills — never words inside a conversation"),
 * and widening it here would silently start matching transcript text.
 */
export function railRowLabel(row, limit = RAIL_LABEL_LENGTH) {
    if (!row) {
        return "";
    }
    const name = typeof row.name === "string" ? row.name : "";
    if (!row.name_is_placeholder) {
        return name;
    }
    const preview = typeof row.preview === "string" ? row.preview.trim() : "";
    if (!preview) {
        return name;
    }
    if (preview.length <= limit) {
        return preview;
    }
    return preview.slice(0, limit - 1).trimEnd() + "…";
}

/**
 * Whether `railRowLabel(row)` returned something derived rather than the title.
 *
 * The rail draws the preview as a SECOND line under the title. When the title
 * slot is already the preview, that line would say the same thing twice, so the
 * template drops it — this is the one question it has to ask to know.
 */
export function railLabelIsDerived(row) {
    if (!row || !row.name_is_placeholder) {
        return false;
    }
    return typeof row.preview === "string" && !!row.preview.trim();
}

/**
 * Whether a list row matches the search field.
 *
 * Case-insensitive substring over exactly the three fields the filter is honest
 * about. Deliberately not word-wise: the mockup's promise is "titles, agent
 * names, skills", and a query for "kafka lag" matching a row whose title is
 * "Kafka war room" only because its skill is "lag" would be the filter quietly
 * widening what it searched and then reporting a hit the reader cannot see.
 *
 * `preview`, message bodies and tool output are never consulted — they are not
 * titles, and transcript search is its own backend project. A row whose
 * `name`/`agent_name`/`skill` are all absent simply does not match a non-empty
 * query, which is the truthful answer.
 */
export function matchesTitleFilter(row, query) {
    const needle = (query || "").trim().toLowerCase();
    if (!needle) {
        return true;
    }
    if (!row) {
        return false;
    }
    return [row.name, row.agent_name, row.skill].some(
        (value) => typeof value === "string" && value.toLowerCase().includes(needle)
    );
}
