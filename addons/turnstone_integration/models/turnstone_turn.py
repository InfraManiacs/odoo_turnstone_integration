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
single-purpose method on this model when the sync path lands (§4/§6 step 4), not
by a caller's ``write()``. Nothing stamps it yet: this model is a table, and the
sync that fills it is a later ticket.
"""

from odoo import _, fields, models
from odoo.exceptions import UserError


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
