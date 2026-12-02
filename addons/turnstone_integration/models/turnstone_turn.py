"""The observed history of a conversation: append-only, and never deleted.

`turnstone.message` is what the chat renders, and it is **replaced wholesale** on
every accepted poll, because a source that can rewind or retry can only be
rendered honestly by replacement (OTI-5744). That decision is right and it stays.
It has a cost that this table pays: *whatever the last response did not mention,
Odoo deletes.* A rewind, a rolling window and a 404 are all deletions, and after
any of them there is no record in Odoo that the turn ever existed.

This model is that record. A row is written here when a turn is **observed**, and
after that it is never edited and never deleted:

* ``write()`` raises — for everyone, ``sudo()`` included. There is deliberately
  no escape hatch. A row that can be tidied up is a cache, not history, and the
  durability story in the design rests entirely on a reader being able to trust
  that what is here is what Turnstone said.
* ``unlink()`` raises, for the same reason. ``session_id`` is ``ondelete="set
  null"`` rather than ``cascade``, so deleting a session orphans its turns
  instead of destroying the evidence that the conversation happened.
* **Nothing writes through the ORM at all.** ``ir.model.access.csv`` grants no
  create, write or unlink bit to any group, managers included; the sync path
  writes with ``sudo()``.

The design, and why the archive sits *beside* the replaceable view rather than
replacing it, is ``decisions/001-durable-transcript-architecture.md`` §2. Note
what that section softens on purpose: the supersession annotation
(``superseded_at`` / ``superseded_reason``) records that the **view** stopped
showing a turn — a rewind, a retry — without the turn itself being rewritten.
Because a general ``write()`` must not exist, that annotation is stamped by a
single-purpose method on this model (``_supersede_after``), called only from the
writer below, and not by a caller's ``write()``.

HOW A PAGE REACHES THIS TABLE (OTI-5917, §6 step 4)

`turnstone.message._replace_transcript` calls `archive_page` for each page its
guards **accept**, inside the same savepoint, before the view is replaced. A
page the guards refuse archives nothing: archiving it would file turns under
positions the conversation never had, and an archive that accepts everything is
a rubbish bin with a durability story (§1).

The writer is an *alignment*, not a lookup, because Turnstone 1.8.3 gives no
documented per-message id (§3). It matches the incoming page against this
session's live rows by the strongest identity the session has:

1. ``(ws_id, remote_event_id)`` when every row of the page carries an
   ``_event_id`` and the ids are increasing — the session's
   ``archive_identity`` flag is then ``event_id``. It is a *name*;
2. otherwise the ``fingerprint`` over ``role``, ``remote_timestamp``, the whole
   body and the tool-call digest — a description, stable for an unchanged turn.

Whatever the tier, the page is aligned against the stored order: the longest
common prefix (from the head for a page that is the whole transcript, by tail
overlap for a page the guards accepted as continuing a rolling window). Rows
after the match on the stored side are **superseded, never deleted**, and rows
after it on the incoming side are appended. Supersession happens only when the
page is known to be the whole transcript: an at-the-limit page may be a tail, so
it can append but must not retract (§3, §7).
"""

import logging
from math import ceil

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

#: How much of one turn's body is kept, in characters (§2, fidelity). A
#: 280-character stub is not a reconstruction of what happened, but a single
#: `pods_list` result must not become the largest row in the database either.
#: Overridable through `ir.config_parameter` so the cap is a deployment decision
#: rather than a constant nobody can reach without a release.
ARCHIVE_BODY_CAP_PARAM = "turnstone.archive_body_cap"
DEFAULT_BODY_CAP = 32 * 1024

# -- characters per token, MEASURED, not assumed ----------------------------
#
# These are `decisions/002-rehydrate-strategy.md` §3's measured ratios
# (`tiktoken`, `cl100k_base`, run over this repository's own artefacts). They
# are module constants because a seed built from the archive is JUDGED against
# them: "does this transcript fit in 40% of the window" is a token count, and a
# rule of thumb ("chars / 4") under-counts a tool-heavy transcript by 70% —
# which is exactly the transcript a rehydration has to carry.
#
# Every one is named, including the two this module never applies directly
# (`spec JSON`, `python source`), so the table in the decision document and the
# table here can be diffed line by line and a missing row is visible.
CHARS_PER_TOKEN_SPEC_JSON = 4.83
CHARS_PER_TOKEN_PYTHON = 4.51
CHARS_PER_TOKEN_PROSE = 4.28
CHARS_PER_TOKEN_CHAT = 4.03
CHARS_PER_TOKEN_TOOL_JSON = 2.56
CHARS_PER_TOKEN_LOG = 1.76

#: What a CONVERSATION turn costs, in characters per token. 4.03 is the
#: measured "chat turn pair" ratio and it is deliberately the lowest of the
#: conversation-shaped ratios: an estimate that is too high refuses a replay
#: that would have fitted (a little money), while one that is too low builds a
#: seed that silently truncates (a lost conversation).
SEED_CHARS_PER_TOKEN_CONVERSATION = CHARS_PER_TOKEN_CHAT

#: What a TOOL result costs. 2.5 is §3's stated planning constant for tool
#: output — "the honest worst case" — and it is used in preference to the
#: measured 2.56 because the direction of the error is the safe one. §6 says
#: T_seed is computed with 2.5 and never with a flat 4.0, and this is the
#: constant that sentence names.
SEED_CHARS_PER_TOKEN_TOOL = 2.5

#: Log- and table-shaped tool output, which is worse still (§3). Applied by
#: `_looks_like_log()`; it only ever makes the estimate larger.
SEED_CHARS_PER_TOKEN_TOOL_LOG = CHARS_PER_TOKEN_LOG

#: A label costs characters too, and a seed renders one per turn ("12. agent: ").
#: Counted so a 500-turn transcript's estimate is not short by 500 labels.
SEED_ROW_OVERHEAD_CHARS = 16

#: How many lines of a tool result before it may be called log-shaped, and the
#: share of its characters that may be letters before it is not prose. A log or
#: a table is dense with digits, timestamps and punctuation; prose is mostly
#: letters. Both numbers are heuristics and say so — the only thing they decide
#: is whether a tool result is costed at 1.76 or 2.5 characters per token, and
#: both of those are over-counts of the same measurement.
LOG_SHAPE_MIN_LINES = 5
LOG_SHAPE_MAX_LETTER_SHARE = 0.55

#: The identity tiers, strongest first. Named here because the session's
#: capability flag and the alignment predicate have to agree on the spelling.
IDENTITY_EVENT_ID = "event_id"
IDENTITY_FINGERPRINT = "fingerprint"
IDENTITY_UNKNOWN = "unknown"


def seed_part_tokens(parts):
    """Tokens for a seed assembled from ((text, role), …) parts, rounded up.

    A seed is NOT one kind of content: its preamble is prose (4.03), its briefing
    is prose, and the transcript it carries is mostly tool results (2.5) and log
    lines (1.76). Costing the finished string at one ratio would re-introduce the
    exact error §3 measures — "tokens ≈ chars/4 under-counts a tool-heavy
    transcript by 70%" — because the ratio that applies to most of the
    CHARACTERS in the seed is the tool one, not the prose one. So the parts keep
    their own roles until they are measured, and only then are they joined.
    """
    return sum(seed_text_tokens(text, role) for text, role in parts)


def seed_parts_text(parts, separator="\n\n"):
    """The parts as the single string Turnstone will actually be given."""
    return separator.join(text for text, _role in parts if text)


def looks_like_log(body):
    """Whether a body is log/table-shaped rather than prose (see the constants).

    Deliberately a module function and not a model method: it is a property of
    a string, it has no environment, and the estimator that uses it runs once
    per archived turn of every session being revived.
    """
    text = body or ""
    if not text:
        return False
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < LOG_SHAPE_MIN_LINES:
        return False
    letters = sum(1 for char in text if char.isalpha())
    return (letters / len(text)) < LOG_SHAPE_MAX_LETTER_SHARE


def seed_chars_per_token(role, body):
    """The measured ratio for one turn, chosen by what the turn IS.

    Three cases, and the split is the whole point of §3: a tool result is 2.5
    characters per token (1.76 when it is log- or table-shaped), everything a
    person or the agent WROTE is 4.03. A single divisor for the transcript —
    the 4.0 rule of thumb — under-counts tool-heavy conversations by 70%, and
    a rehydration is exactly a tool-heavy conversation.
    """
    if role == "tool":
        return (SEED_CHARS_PER_TOKEN_TOOL_LOG if looks_like_log(body)
                else SEED_CHARS_PER_TOKEN_TOOL)
    return SEED_CHARS_PER_TOKEN_CONVERSATION


def seed_text_tokens(text, role="user"):
    """Tokens for a piece of seed text, rounded UP.

    ``ceil`` per call rather than a sum then one division: rounding down once
    per turn in a 500-turn transcript is a real under-count, and the error here
    must point at "too big". A budget that is slightly conservative refuses a
    replay that might have fitted (a little money); one that is slightly
    optimistic builds a seed that silently truncates (a lost conversation).
    """
    return ceil((len(text or "") + SEED_ROW_OVERHEAD_CHARS)
                / seed_chars_per_token(role, text))


def seed_clip(text, max_tokens, role="user"):
    """``text`` cut to at most ``max_tokens``, saying that it was cut.

    The marker is not decoration: a seed that silently stops mid-sentence is
    indistinguishable from a user who trailed off, which is the exact failure
    `decisions/002` §6 engineers out of the replay tier. A VISIBLE cut is a
    different thing from a silent one, and only the visible kind is allowed to
    reach an agent.
    """
    text = text or ""
    if seed_text_tokens(text, role) <= max_tokens:
        return text
    marker = "\n…[cut here: this quote was longer than the room left for it]"
    budget = max_tokens - seed_text_tokens(marker, role)
    if budget <= 0:
        return ""
    # Characters, from the inverse of the same ratio, then trimmed once more by
    # the real measurement so the ceiling holds whatever the ratio was.
    limit = max(0, int(budget * seed_chars_per_token(role, text)))
    clipped = text[:limit]
    while clipped and seed_text_tokens(clipped + marker, role) > max_tokens:
        clipped = clipped[:-max(1, len(clipped) // 20)]
    return (clipped + marker) if clipped else ""


class TurnstoneTurn(models.Model):
    _name = "turnstone.turn"
    _description = "Turnstone Observed Turn"
    #: Per-session order is the access path that is read (§5), and `id` breaks
    #: ties for a turn whose session has been deleted: `observed_seq` is unique
    #: *within a session*, so once several orphaned sessions' rows are read
    #: together the same ordinal can appear more than once.
    _order = "observed_seq, id"

    # -- identity ----------------------------------------------------------
    session_id = fields.Many2one(
        "turnstone.session", ondelete="set null",
        help="The session this turn was observed in. Empty once that session is "
             "deleted — deliberately NOT `cascade`. Deleting a session deletes "
             "the disposable view today; doing the same to the archive would "
             "destroy it together with the row it documents.",
    )
    # Copied as plain text as well as linked, the same way `turnstone.audit.log`
    # does it: the session may be deleted later, and the point of an audit row
    # is that it still means something afterwards. `ws_id` is the archive's real
    # identity anchor, so it survives the session row.
    ws_id = fields.Char(
        string="Workstream",
        help="Turnstone's workstream id, copied at write. Survives the session.",
    )
    session_name = fields.Char(
        help="The session's name at the moment of observation, copied for the "
             "same reason: an audit row still has to read sensibly after the "
             "session is gone.",
    )
    connection_id = fields.Many2one(
        "turnstone.connection", ondelete="set null",
        help="Server the turn came from. `ws_id` is unique per server rather "
             "than globally, so the pair is what identifies a workstream.",
    )

    # -- position ----------------------------------------------------------
    observed_seq = fields.Integer(
        required=True,
        help="Odoo's own ordinal, monotone per session and never reused. Not "
             "Turnstone's `sequence`, which is re-derived from every response "
             "and therefore a position rather than a name.",
    )
    remote_seq = fields.Integer(
        help="Turnstone's position for this row at the moment of observation. "
             "A recorded fact, never a key: it shifts when the source renumbers "
             "a page.",
    )
    remote_event_id = fields.Char(
        string="Remote Event ID",
        help="The `_event_id` a real 1.8.3 row carries, when it carries one. "
             "Absent is normal: the field is undocumented, so its presence is "
             "evidence rather than a promise.",
    )

    # -- what was said -----------------------------------------------------
    role = fields.Selection(
        [
            ("user", "User"),
            ("assistant", "Agent"),
            ("tool", "Tool Result"),
            ("system", "System"),
        ],
        required=True,
        help="The same four roles the chat renderer knows.",
    )
    body = fields.Text(
        help="The turn's words — NOT the 280-character stub the view keeps for "
             "tool results. A stub is not a reconstruction of what happened, so "
             "the archive stores the body up to the configured cap and says so "
             "in `body_truncated` rather than silently shortening it.",
    )
    body_bytes = fields.Integer(
        help="Original size of the body, before any cap was applied.",
    )
    body_truncated = fields.Boolean(
        help="The body hit the storage cap. Truncation is a visible fact here, "
             "not a silent one.",
    )
    tool_names = fields.Char(
        help="Rendered names of the tools this turn called, as the view shows "
             "them — kept for parity with the view and for search.",
    )
    tool_call_digest = fields.Char(
        help="Hash of this row's tool-call names and ids. Pairs a result with "
             "its call and stabilises the fingerprint against a re-render.",
    )
    # No unique constraint on `fingerprint`, and this is the trap worth naming:
    # it is a DESCRIPTION of a turn, not a name for it. A user who sends "ok"
    # twice produces two turns with the same fingerprint, so a
    # unique(ws_id, fingerprint) would either raise on the second one or dedupe
    # it — and in the second case the archive would claim a message the user
    # sent never happened. The primary key is the Odoo surrogate.
    fingerprint = fields.Char(
        size=40,
        help="Content identity: sha1(role \\0 remote_timestamp \\0 content \\0 "
             "tool_call_digest), with `remote_timestamp` contributing only when "
             "the row carried one. Stable across a re-observe of an unchanged "
             "turn, unstable when its content changes — which is correct, since "
             "a retry that replaces a reply genuinely produces a different turn. "
             "Evidence, never a key: there must be no unique constraint on it.",
    )
    remote_timestamp = fields.Datetime(
        help="The row's own `timestamp`, when it carried a parseable one. "
             "Remote-supplied, so it can be absent or wrong: it is shown, never "
             "trusted for ordering.",
    )
    observed_at = fields.Datetime(
        required=True, default=fields.Datetime.now,
        help="When ODOO first saw this turn. For a backfilled row this is a "
             "lower bound rather than first sight — see `backfilled`.",
    )

    # -- lifecycle annotation (the only columns the sync path will ever set) --
    superseded_at = fields.Datetime(
        help="When the current view stopped showing this turn. The turn itself "
             "is not rewritten: it stopped being live, it did not stop being "
             "true.",
    )
    superseded_reason = fields.Selection(
        [
            ("rewind", "Rewound"),
            ("retry", "Retried"),
            ("shorter_prefix", "Shorter prefix"),
            ("cleared", "Cleared"),
        ],
        help="Why, in a word. `rewind` means Odoo performed the rewind and so "
             "knows; `shorter_prefix` means it was inferred from a response that "
             "was a prefix of the archive, and the audit view says so.",
    )
    backfilled = fields.Boolean(
        help="Copied from `turnstone.message` at migration rather than observed "
             "live, so `observed_at` is a lower bound on how long we have held "
             "this turn: today's view rows are re-created on every changed sync, "
             "so their created date is the last rewrite, not the first sight.",
    )

    # -- indexes -----------------------------------------------------------
    #
    # One composite per real access path, and nothing else (§2 points at §5 for
    # this, and §5 says so in those words). The design's field table annotates
    # some columns with "index"; each of those annotations is served by one of
    # the composites below, so no single-column index is added on top:
    #
    #   session_id        leading column of `_session_seq_uniq`
    #   ws_id             leading column of `_ws_fingerprint_idx` / `_event_id_idx`
    #   remote_event_id   second column of `_event_id_idx`
    #   superseded_at     `_superseded_idx`, partial, which is the better index
    #                     for "the audit view's default filter"
    #   fingerprint       always looked up inside a workstream (§3), so
    #                     `(ws_id, fingerprint)` is the whole access path
    #
    # The names are the ones §2 proposes: `models.Index` prefixes the attribute
    # with the table name, so `_session_seq_uniq` becomes
    # `turnstone_turn_session_seq_uniq` in the database.
    _session_seq_uniq = models.UniqueIndex(
        "(session_id, observed_seq)",
        "This turn is already archived for this session.",
    )
    _ws_fingerprint_idx = models.Index("(ws_id, fingerprint)")
    # Partial on purpose: the audit view's default filter is "hide superseded",
    # so the rows it never shows do not need to be in the index at all.
    _superseded_idx = models.Index("(superseded_at) WHERE superseded_at IS NOT NULL")
    _event_id_idx = models.Index("(ws_id, remote_event_id)")

    # -- the writer (OTI-5917) ---------------------------------------------

    @api.model
    def archive_page(self, session, rows, authoritative=False,
                     page_may_be_partial=False, supersede_allowed=True):
        """Record one page the guard ACCEPTED. Returns what it did.

        ``rows`` are `turnstone.message._archive_rows`' dicts — the page as the
        guards accepted it, with whole bodies rather than the view's tool stubs.

        Three things decide what may be retracted, and each is a fact the caller
        has and this model does not:

        * ``page_may_be_partial`` — the page fills the fetch limit, so it may be
          a TAIL of a longer conversation. Such a page may add turns but must
          never retract one, because a turn missing from it may simply not have
          been served (§3, §7). It also decides the session's
          `observed_from_start`/`observed_note`, which say where the archive's
          coverage begins.
        * ``supersede_allowed`` — the view was SHOWING turns before this sync.
          Supersession is defined as "the current view stopped showing it" (§2),
          so when the view was already empty (the 404 cleared it, and the archive
          is the only copy left) an incoming page that is a prefix of the archive
          retracts nothing: a vanished workstream took no turn back (§3's
          re-adopt-after-404 row).
        * ``authoritative`` — the caller itself rewound or cleared the remote, so
          it *knows* why the page is shorter. It only chooses the word: `rewind`
          asserts, `shorter_prefix` says the shortening was inferred (§3).

        Called from inside the caller's savepoint, after the guard has accepted
        and before the view is replaced. It deliberately does not open one of
        its own: an archive row that survived a view write that rolled back
        would be an archive claiming a transcript that never existed.
        """
        session.ensure_one()
        rows = list(rows or [])
        identity = session.archive_identity or IDENTITY_UNKNOWN
        use_names = identity == IDENTITY_EVENT_ID

        # The stored side to align against. Two reads, both served by
        # `(session_id, observed_seq)` and both bounded by the page length:
        # a page that is the whole transcript only needs the first
        # `len(rows) + 1` live rows (the match can never be longer than the
        # page), while a possibly-partial page is a window over the END and
        # needs the last `len(rows)`.
        live = self._live_rows(
            session, len(rows) + 1, from_head=not page_may_be_partial,
        )
        matched, start = self._match_length(
            live, rows, use_names=use_names, allow_tail=page_may_be_partial,
        )
        new = rows[matched:]

        # Everything live beyond the match is about to leave the view. The
        # annotation is applied unconditionally (when the page is known whole and
        # the view was showing something) because `_supersede_after` is a no-op
        # when nothing follows the cut — the ordinary growth case — and computing
        # "is there anything?" here would need a second read to answer what the
        # UPDATE already answers.
        superseded = 0
        if supersede_allowed and not page_may_be_partial:
            cut = live[start + matched - 1]["observed_seq"] if matched else None
            if matched == len(rows):
                # The page ends where the match ends, so whatever the view drops
                # is a TAIL: a rewind we performed, or a shorter page someone
                # else caused. The word differs because the evidence does (§3).
                reason = "rewind" if authoritative else "shorter_prefix"
            else:
                # The page continues past the divergence point, so the turns it
                # replaces were retried rather than truncated.
                reason = "retry"
            # `cleared` is deliberately NOT used here, and this is worth stating
            # rather than leaving as an absence: the only clear in this module is
            # `_record_remote_gone`, and §6 step 4 is explicit that the 404 path
            # "never touches the archive". So a 404 leaves every row live, and
            # what supersedes them later is the page that reveals they are gone
            # (`shorter_prefix`), not the 404 itself. `cleared` stays in the
            # selection for a future explicit-clear action that does archive.
            superseded = self._supersede_after(session, cut, reason)

        if new:
            self._append(session, new)
        identity_after = self._settle_identity(session, rows, identity)
        if identity_after != identity:
            session.sudo().write({"archive_identity": identity_after})
        # Coverage is a statement about the archive's BEGINNING, so it is
        # recorded by the first page recorded and never rewritten (§7); the
        # session method is a no-op once either field is set.
        session._record_archive_coverage(page_may_be_partial)
        return {
            "matched": matched,
            "appended": len(new),
            "superseded": superseded,
            "identity": identity_after,
        }

    def _live_rows(self, session, count, from_head):
        """This session's live turns, ascending, as alignment rows.

        Live means not superseded: a rewound turn stays in the archive but is
        no longer part of the transcript the next page is aligned against, so
        including it would make every later page look like a retry.

        ``observed_seq`` rather than `id`: the ordinal is the contract (§2),
        `id` only happens to agree with it today.
        """
        self = self.sudo()
        domain = [
            ("session_id", "=", session.id),
            ("superseded_at", "=", False),
        ]
        if from_head:
            recs = self.search(domain, order="observed_seq asc", limit=count)
        else:
            recs = self.search(domain, order="observed_seq desc", limit=count)
            recs = recs.sorted("observed_seq")
        return [{
            "observed_seq": rec.observed_seq,
            "fingerprint": rec.fingerprint,
            "remote_event_id": rec.remote_event_id,
        } for rec in recs]

    @staticmethod
    def _match_length(live, incoming, use_names, allow_tail):
        """How many leading incoming rows are already archived, and from where.

        Two alignments, because the guard accepts two shapes of page (§3):

        * **from the head** — the page is the whole transcript, so it must start
          where the live archive starts. A growth page matches all of the
          stored rows; a rewind matches its own (shorter) length; a retry stops
          at the divergence.
        * **by tail overlap** — the page is a window over the END of a longer
          conversation, so its first row is the live archive's row `len - k`.
          This is the rolling window OTI-5763 measured, and it is why the
          archive grows monotonically while the view rolls.

        Only a page the caller already admitted may be a tail is allowed the
        second alignment. Taking whichever match is longer is safe because the
        guard has already accepted the page as continuous with the transcript —
        this function re-finds the seam, it does not re-judge the page.

        A stored row and an incoming row are the same turn when their event ids
        are both present and equal (a *name*), or — falling back, and always
        when the session has no verified event ids — when their fingerprints are
        equal (a *description*).
        """
        def same(stored, incoming_row):
            if use_names and stored["remote_event_id"] and incoming_row["remote_event_id"]:
                return stored["remote_event_id"] == incoming_row["remote_event_id"]
            return stored["fingerprint"] == incoming_row["fingerprint"]

        matched = 0
        for stored, incoming_row in zip(live, incoming):
            if not same(stored, incoming_row):
                break
            matched += 1
        if not allow_tail or not live:
            return matched, 0
        upper = min(len(live), len(incoming))
        for length in range(upper, matched, -1):
            offset = len(live) - length
            if all(same(live[offset + i], incoming[i]) for i in range(length)):
                return length, offset
        return matched, 0

    def _append(self, session, rows):
        """Create one observation per new turn, ordinals allocated in order.

        `observed_seq` is allocated here rather than by a sequence: the unique
        `(session_id, observed_seq)` index is the duplicate-append backstop
        (§5), and the allocator and the insert have to be in one place to be
        trustworthy. The session's advisory lock (`_session_write_lock`) makes
        this single-writer, so `max + 1` cannot race.
        """
        self = self.sudo()
        last = self.search(
            [("session_id", "=", session.id)], order="observed_seq desc", limit=1,
        )
        next_seq = (last.observed_seq or 0) + 1 if last else 1
        # A character cap, matching `PREVIEW_LENGTH`'s convention elsewhere in
        # this module: it is the number a person configuring it thinks in, and
        # `body_bytes` still records the original size in bytes either way.
        cap = self._body_cap()
        now = fields.Datetime.now()
        vals = []
        for offset, row in enumerate(rows):
            body = row["body"] or ""
            kept = body[:cap]
            vals.append({
                "session_id": session.id,
                "ws_id": session.ws_id or False,
                "connection_id": session.connection_id.id or False,
                "session_name": session.name,
                "observed_seq": next_seq + offset,
                "remote_seq": row["sequence"],
                "remote_event_id": row["remote_event_id"] or False,
                "role": row["role"],
                "body": kept,
                # Bytes of the ORIGINAL body, so a truncated row says how much
                # it lost instead of looking complete (§2, fidelity), and so the
                # column means one thing whichever way `body_truncated` went.
                "body_bytes": len(body.encode("utf-8")),
                "body_truncated": len(kept) < len(body),
                "tool_names": row["tool_names"] or False,
                "tool_call_digest": row["tool_call_digest"] or False,
                "fingerprint": row["fingerprint"],
                "remote_timestamp": row["remote_timestamp"] or False,
                "observed_at": now,
                "backfilled": False,
            })
        return self.create(vals)

    @api.model
    def _body_cap(self):
        raw = self.env["ir.config_parameter"].sudo().get_param(
            ARCHIVE_BODY_CAP_PARAM
        )
        try:
            cap = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_BODY_CAP
        return cap if cap > 0 else DEFAULT_BODY_CAP

    # -- the reader (OTI-5940) ---------------------------------------------
    #
    # `_archive_payload()` on the session renders these rows to a person. What
    # follows is the OTHER reader: the one that turns them back into an
    # instruction for a fresh agent, because Turnstone has forgotten the
    # conversation and the only way to give it back is ONE seed string
    # (`decisions/002-rehydrate-strategy.md` §1).
    #
    # Everything here is READ-ONLY. `turnstone.turn` refuses `write()` and
    # `unlink()` for everyone (module docstring), and nothing below goes near
    # either: a revive is a new conversation built from this record, never an
    # edit to it.

    @api.model
    def _read_transcript(self, session):
        """This session's live archived turns, oldest first, for a seed.

        THREE choices, each of which is the difference between a seed and a
        plausible-looking one:

        * **live rows only** (`superseded_at = False`). The view's semantics
          applied to the archive: a turn a rewind or a retry took back is
          history, not the conversation, and replaying it would tell the new
          agent that something was said which the conversation had already
          withdrawn.
        * **`observed_seq` order**, not `id` and not the remote timestamp. The
          ordinal is the archive's contract (§2); a remote timestamp is
          supplied by the server and may be absent or wrong.
        * **`sudo()`**, because no group has read access to this table through
          the ORM except managers — and the caller that needs it holds
          `_check_owner()` on the session but may be an ordinary user. Access is
          decided on the SESSION, once, by the caller; this read inherits it.

        Returns a list of ``{seq, role, body, tool_names, truncated}`` dicts —
        plain values, so a caller cannot accidentally write through a record.
        """
        session.ensure_one()
        recs = self.sudo().search(
            [("session_id", "=", session.id), ("superseded_at", "=", False)],
            order="observed_seq asc",
        )
        return [{
            "seq": rec.observed_seq,
            "role": rec.role,
            "body": rec.body or "",
            "tool_names": rec.tool_names or "",
            "truncated": bool(rec.body_truncated),
        } for rec in recs]

    @api.model
    def _seed_tokens(self, turns):
        """Estimate what these turns cost, in tokens, at the MEASURED ratios.

        Per turn and not per transcript, because the ratios differ by the kind
        of content: a tool result is 2.5 characters per token and a log line
        1.76, against 4.03 for something a person or the agent wrote. One flat
        divisor for the whole transcript therefore gets the WORST rows wrong by
        70% in the dangerous direction (§3) — and the worst rows are exactly what
        a tool-using conversation is mostly made of.

        `seed_text_tokens` owns the arithmetic (rounded up, one call per turn).
        """
        return sum(
            seed_text_tokens(
                (turn.get("body") or "") + (turn.get("tool_names") or ""),
                turn.get("role") or "user",
            )
            for turn in turns
        )

    @api.model
    def _seed_tail(self, turns, budget):
        """The last turns that fit in ``budget`` tokens, verbatim, in order.

        The verbatim tail is the half of tier 3 that a briefing cannot replace: a
        summary rounds the live threads off, and the last few turns are where
        they are (§6). It is therefore taken from the END and stops at the first
        turn that would not fit — it never skips a turn to squeeze in a later
        one, because a tail with a hole in it reads as a conversation that
        jumped, which is worse than a shorter tail.

        Returns ``(turns, tokens)``. A single turn larger than the whole budget
        yields nothing rather than half a turn: half a tool result is not a
        smaller tool result, it is a wrong one.
        """
        kept = []
        used = 0
        for turn in reversed(turns):
            cost = self._seed_tokens([turn])
            if used + cost > budget:
                break
            kept.append(turn)
            used += cost
        kept.reverse()
        # Recomputing over the kept list keeps the returned number the same
        # function of the same rows as `_seed_tokens` — a running total that
        # disagreed with a fresh measurement would make a seed's own record of
        # its size untrustworthy.
        return kept, (self._seed_tokens(kept) if kept else 0)

    def _supersede_after(self, session, after_seq, reason):
        """Say that the view no longer shows these turns. Never deletes.

        The ONE sanctioned mutation on this model (§2): `superseded_at` and
        `superseded_reason` record that a turn stopped being live. It is SQL and
        not `write()` on purpose — `write()` raises for everyone, and that
        invariant is not weakened for this: there is still no way for a caller
        to edit `role`, `body`, `fingerprint` or an ordinal. The columns set here
        are exactly the two the design allows to change.

        ``after_seq`` is the ordinal of the last MATCHED turn, so everything
        live beyond it is superseded; `None` means nothing matched and the whole
        live set is. Returns how many rows the annotation touched.
        """
        # Flush first: a row this transaction created but has not written yet is
        # invisible to raw SQL, and a turn appended earlier in this same sync
        # would then be the one row that escaped the annotation.
        self.env["turnstone.turn"].flush_model()
        if after_seq is None:
            where = "session_id = %s AND superseded_at IS NULL"
            params = (session.id,)
        else:
            where = (
                "session_id = %s AND superseded_at IS NULL "
                "AND observed_seq > %s"
            )
            params = (session.id, after_seq)
        self.env.cr.execute(
            "UPDATE turnstone_turn SET superseded_at = %%s, "
            "superseded_reason = %%s WHERE %s" % where,
            (fields.Datetime.now(), reason) + params,
        )
        affected = self.env.cr.rowcount
        # The UPDATE bypassed the ORM, so any cached copy of these rows is now
        # wrong; without this the next alignment in the same transaction would
        # still see the turns as live.
        self.invalidate_model(["superseded_at", "superseded_reason"])
        return affected

    def _settle_identity(self, session, rows, current):
        """This session's identity tier after one page (§3).

        Promotion happens once, from `unknown` to `event_id`, and only on a page
        whose rows ALL carry an increasing `_event_id`. Demotion is one-way for
        the session: a page with an absent or non-increasing id means tier 1 is
        not trustworthy here, and a session that has been demoted stays demoted
        rather than oscillating at a server's convenience. Silently trusting a
        field that vanished is how an archive grows phantom duplicates.

        A page with no identity evidence at all (an empty one) changes nothing.
        The demotion is recorded, because "why did this session stop using the
        event ids" is a question an investigator will otherwise have to guess
        at.
        """
        if not rows:
            return current
        ids = [row["remote_event_id"] for row in rows]
        if any(not value for value in ids) or not self._increasing(ids):
            # Only a DEMOTION is worth a record. A session whose very first page
            # has no `_event_id` never had tier 1 to lose, and logging that for
            # every session in the system would bury the case that matters: a
            # workstream that was using names and stopped.
            if current == IDENTITY_EVENT_ID:
                # Its own savepoint: `audit.log()` rolls the cursor back if it
                # ever fails, and a rolled-back cursor here would take the
                # archive write down with the log entry it was explaining.
                try:
                    with self.env.cr.savepoint():
                        self.env["turnstone.audit.log"].log(
                            "archive_identity", session=session,
                            detail=_(
                                "Page of %(got)s turn(s) carried %(why)s, so "
                                "this session's archive identity fell back from "
                                "'event_id' to content fingerprints. The rows are "
                                "still archived; re-identification across syncs "
                                "is now by description rather than by name.",
                            ) % {
                                "got": len(rows),
                                "why": (
                                    "an absent `_event_id` on at least one row"
                                    if any(not value for value in ids)
                                    else "non-increasing `_event_id` values"
                                ),
                            },
                        )
                except Exception:  # noqa: BLE001 - the tier still changed
                    _logger.warning(
                        "Could not record the archive identity demotion for "
                        "session %s", session.id, exc_info=True,
                    )
            return IDENTITY_FINGERPRINT
        return IDENTITY_EVENT_ID if current == IDENTITY_UNKNOWN else current

    @staticmethod
    def _increasing(values):
        """Are these event ids strictly increasing numbers?

        Strictly, because the point of the flag is to prove the ids are a
        sequence rather than a stamp; a repeated id would make two different
        turns indistinguishable and is exactly what the flag exists to catch.
        Non-numeric ids cannot be verified, so they do not pass.
        """
        numbers = []
        for value in values:
            try:
                numbers.append(int(str(value)))
            except (TypeError, ValueError):
                return False
        return all(a < b for a, b in zip(numbers, numbers[1:]))

    # -- immutability ------------------------------------------------------

    def write(self, vals):
        """Never. See the module docstring: there is no escape hatch by design."""
        raise UserError(_(
            "An observed turn cannot be edited. It is the record of what "
            "Turnstone said, and a record that can be rewritten answers "
            "nothing — the archive outlives the conversation it documents."
        ))

    def unlink(self):
        """Never. A deleted turn is the same as a turn that never happened."""
        raise UserError(_(
            "An observed turn cannot be deleted. Deleting the session leaves "
            "its turns in place on purpose: that is what makes the archive "
            "outlive the row it documents."
        ))
