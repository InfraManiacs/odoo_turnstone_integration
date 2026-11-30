"""What one person thinks of one session: starred, pinned, last opened.

WHY THIS IS A TABLE OF ITS OWN, AND NOT A BOOLEAN ON ``turnstone.session``

``turnstone.session.user_id`` is the person a chat belongs to, and a Turnstone
Administrator may read **every** session (``rule_session_manager``) — that is the
whole point of the manager role, because the person who answers "what did the
agent do yesterday" needs to see the agent's work. A ``favourite`` boolean on the
session would therefore be one value shared by the owner and every manager who
can read the row: a manager starring a chat would star it in its owner's sidebar,
and un-starring it would silently take it out of somebody else's favourites.

The preference is per **(session, user)**: every person who can see a session
holds their own opinion of it, and one person's star never edits another's view.
``unique(session_id, user_id)`` is what makes "their own opinion" one row rather
than a growing pile of duplicates; the model refuses a second row for the same
pair in the database, not only in the code that happens to write it.

``last_opened_at`` is here for the same reason. The chat already remembers the
last session it had open, in one browser's ``localStorage``; that is a per-device
fact, and "resume where I was, on the other laptop" cannot be read off the
session without saying *whose* open it was.

``favourite``, ``pinned`` and ``last_opened_at`` are the state; the routes and the
sidebar payload that expose them are OTI-5872. The folder a session can be filed
into (``group_id``) arrived with ``turnstone.session.group`` in OTI-5871, and it
is a field *here* rather than on the session for the same reason the star is:
``rule_session_manager`` lets a manager read every session, so a ``group_id`` on
the session would be one folder shared by its owner and every manager who can
open it, and a manager filing a chat would move it in somebody else's sidebar.
"""

from psycopg2 import IntegrityError

from odoo import _, api, fields, models
from odoo.exceptions import AccessError


class TurnstoneSessionPreference(models.Model):
    _name = "turnstone.session.preference"
    _description = "Turnstone Session Preference"
    # Most recently opened first, which is what "recents" will read. Sessions a
    # person never opened have no timestamp yet and must not sort above the ones
    # they did, hence NULLS LAST.
    _order = "last_opened_at desc nulls last, id desc"
    _rec_name = "session_id"

    session_id = fields.Many2one(
        "turnstone.session", string="Session", required=True,
        ondelete="cascade", index=True,
        help="A preference is about a chat, so it goes when the chat goes.",
    )
    user_id = fields.Many2one(
        "res.users", string="User", required=True, index=True,
        ondelete="cascade", default=lambda self: self.env.user,
        help="Whose opinion this is. Defaults to the person asking, and a "
             "preference is never written on somebody else's behalf.",
    )
    favourite = fields.Boolean(
        help="Starred by this user. Says nothing about anybody else's view of "
             "the same session.",
    )
    pinned = fields.Boolean(
        help="Held at the top of this user's session list.",
    )
    last_opened_at = fields.Datetime(
        index=True,
        help="When this user last opened the session, on any device. Written by "
             "upsert_for() so opening a chat is one call, not a create followed "
             "by an update.",
    )
    group_id = fields.Many2one(
        "turnstone.session.group", string="Group", index=True,
        ondelete="set null",
        domain="[('user_id', '=', uid)]",
        help="The folder this user filed the chat into. One folder per chat "
             "per user, and no folder at all is the normal state: an unfiled "
             "chat sits in the plain list.",
    )

    _session_user_uniq = models.Constraint(
        "unique(session_id, user_id)",
        "This user already has a preference for that session.",
    )

    # -- reading and writing ------------------------------------------------

    @api.model
    def _own_by_session(self, session_ids):
        """The **caller's** preference for each of ``session_ids``, in one query.

        The sidebar needs a star, a pin and a folder on every row, and a
        session list is polled every couple of seconds: a search per row would
        turn a 60-row page into 60 queries on every poll. So the whole page is
        answered by ONE ``_read_group`` here, keyed by the session ids the
        caller is already being shown.

        **Whose rows these are is the whole point.** The domain carries
        ``user_id = the caller``, and that term is not redundant with the record
        rules: ``rule_preference_manager`` widens *reading* to every preference,
        so for a manager the rules alone would return the **owner's** star on a
        chat the manager is only looking at — and the rail would then show (and
        the next click would edit) somebody else's folder. The explicit domain
        term is what makes the answer per-caller, for a manager exactly as for
        an ordinary user. Read in the caller's own environment on purpose, so a
        bug in this method cannot reach a row the rules forbid.

        Grouping by the value columns as well as ``session_id`` is safe because
        ``unique(session_id, user_id)`` allows one row per pair: each session
        therefore appears exactly once in the result, carrying its own values,
        and nothing has to be aggregated or picked apart.

        Returns ``{session_id: {favourite, pinned, group_id, group_name}}``.
        A session with no row is simply absent — the caller has no opinion of
        it, which is not the same as a row that says "false". Both render as an
        unstarred, unpinned, unfiled row.
        """
        ids = [int(session_id) for session_id in session_ids]
        if not ids:
            return {}
        # `env.uid`, not `env.user.id`: a sudo() recordset keeps the original
        # uid, so `sudo()` cannot change whose preferences these are. The
        # explicit `user_id` term below is the scope, and it is a strict subset
        # of what the record rules allow — which is why this stays correct even
        # where a manager's read-all rule is in force.
        data = self._read_group(
            [
                ("session_id", "in", ids),
                ("user_id", "=", self.env.uid),
            ],
            ["session_id", "favourite", "pinned", "group_id"],
            ["__count"],
        )
        if not data:
            return {}
        # Folder names in one more query rather than one per row, and through
        # sudo for one reason only: a row whose folder this caller may no longer
        # read (a folder of theirs deleted in another tab, a group id inherited
        # from an older schema) must not make the whole sidebar raise. The name
        # is on the caller's own preference row either way; `_check_group_owned`
        # is what stops a foreign folder id from ever being stored.
        names = self._group_names([group.id for _, _, _, group, _ in data if group])
        return {
            session.id: {
                "favourite": bool(favourite),
                "pinned": bool(pinned),
                "group_id": group.id or None,
                "group_name": names.get(group.id) if group else None,
            }
            for session, favourite, pinned, group, _count in data
        }

    @api.model
    def _group_names(self, group_ids):
        """``{group_id: name}`` in a single read, with no record rules in play."""
        ids = [group_id for group_id in group_ids if group_id]
        if not ids:
            return {}
        return {
            row["id"]: row["name"]
            for row in self.env["turnstone.session.group"].sudo().browse(ids).read(["name"])
        }

    @api.model
    def _find_for(self, session_id, user_id):
        """The row for this pair as the **caller** may see it, or empty.

        Read through the caller's own environment on purpose: the record rules
        are what scope the answer, so a caller who happens to name somebody
        else's row simply finds nothing rather than being handed it.
        """
        return self.search([
            ("session_id", "=", session_id),
            ("user_id", "=", user_id),
        ], limit=1)

    @api.model
    def _check_session_visible(self, session_ids):
        """Refuse a row that points at a session the caller cannot open.

        A preference whose rows were only guarded by ``user_id`` would be a
        handle on somebody else's chat: a user who guessed a session id could
        create *their own* row against it and then read back the session's title
        through ``session_id``. That is precisely the shape of the leak fixed in
        OTI-5825 for the parent link, so it is closed here at the create rather
        than left for whichever route writes the first row.

        ``check_access("read")`` in the caller's own environment is the honest
        test: a manager may point their own preference at any session (they may
        read them all), an ordinary user only at their own.
        """
        if self.env.su:
            return
        sessions = self.env["turnstone.session"].browse(list(session_ids))
        sessions.check_access("read")

    @api.model
    def _check_group_owned(self, group_ids, user_id):
        """Refuse a row filed into a folder that is not this row's user's.

        ``rule_group_own`` scopes a group to ``user_id``, so a *search* never
        offers somebody else's folder — but the rule says nothing about the
        ``group_id`` a preference row stores, and a write is not a search. A
        crafted request could file a chat into another person's folder id, and
        the owner of that folder would then find a chat they cannot open
        sitting inside it (and the writer would hold a readable handle on the
        folder's name). Same shape as ``_check_session_visible`` above, and
        closed here for the same reason: at the write, not at whichever route
        happens to write it first.

        The invariant is per **row**, not per caller: a preference belongs to
        ``user_id``, and the folder it points at must belong to that same
        person. A manager filing their own chat therefore has to make their own
        folder, which is what a personal sidebar means.
        """
        if self.env.su:
            return
        ids = [group_id for group_id in group_ids if group_id]
        if not ids:
            return
        # Read through sudo to give one clear refusal rather than whatever the
        # record rule says when the caller cannot see the group at all.
        groups = self.env["turnstone.session.group"].sudo().browse(ids).exists()
        if any(group.user_id.id != user_id for group in groups):
            raise AccessError(
                _("You can only file a chat into one of your own groups.")
            )

    @api.model
    def upsert_for(self, session, user=None, opened=True, **vals):
        """The preference for ``session`` and ``user``, created if there is none.

        This is the one call a route makes when a chat is opened: the row appears
        on first open and ``last_opened_at`` accumulates on every open after
        that, without the caller doing a search, a create and an update.

        ``user`` defaults to the person asking and is **not** a way to write on
        somebody else's behalf: a row belonging to another user is refused by
        ``rule_preference_own`` (managers can read every preference and write
        none of another's), and a row that does not exist yet for another user is
        refused by the same rule's create branch. Both raise ``AccessError``
        rather than silently doing nothing.

        ``opened=False`` writes the other fields without touching
        ``last_opened_at`` — what a favourite toggle needs, since starring a chat
        is not opening it.

        Two tabs opening the same chat at once both find no row and both insert.
        The unique constraint settles it, but as an ``IntegrityError``, which
        would fail whichever request lost instead of telling it that the row is
        there. So the insert is attempted inside a savepoint and, when the
        constraint refuses it, the row the other writer made is read back and
        stamped. That is the same shape as
        ``turnstone.automation.run._open_for_event``.
        """
        session.ensure_one()
        user = user or self.env.user
        for reserved in ("session_id", "user_id"):
            if reserved in vals:
                raise ValueError(
                    "%s is decided by the arguments, not by vals: a preference is "
                    "always (this session, this user)." % reserved
                )

        session_id, user_id = session.id, user.id
        # read access on the session first: a refusal here is about the session,
        # and it costs nothing when the caller owns it.
        self._check_session_visible([session_id])

        now = fields.Datetime.now()
        updates = dict(vals)
        if opened:
            updates["last_opened_at"] = now

        existing = self._find_for(session_id, user_id)
        if existing:
            if updates:
                existing.write(updates)
            return existing

        create_vals = {"session_id": session_id, "user_id": user_id}
        create_vals.update(updates)
        try:
            # `savepoint()` is a *flushing* one: pending writes are flushed on
            # entry, and the INSERT is flushed again on a successful exit while
            # the savepoint is still open. So the unique constraint is checked
            # inside this block, and losing the race rolls back only this row.
            with self.env.cr.savepoint():
                return self.create(create_vals)
        except IntegrityError:
            # The ids are captured above because a rolled-back savepoint clears
            # the environment's cache and the recordsets it was holding.
            raced = self._find_for(session_id, user_id)
            if not raced:
                # Not the unique constraint, then -- a missing column, a bad
                # value -- and re-raising is the honest answer.
                raise
            if updates:
                raced.write(updates)
            return raced

    @api.model_create_multi
    def create(self, vals_list):
        """Refuse a preference for a session the caller cannot read.

        The record rules scope a row to ``user_id``; they say nothing about the
        session it points at, which is why the check is here and not only there.
        """
        self._check_session_visible(
            [vals["session_id"] for vals in vals_list if vals.get("session_id")]
        )
        for vals in vals_list:
            self._check_group_owned(
                [vals.get("group_id")],
                vals.get("user_id") or self.env.user.id,
            )
        return super().create(vals_list)

    def write(self, vals):
        # `session_id` is not in the next ticket's route set, but a write that
        # re-points a row is the same handle as a create that points it.
        if "session_id" in vals and vals["session_id"]:
            self._check_session_visible([vals["session_id"]])
        if "group_id" in vals or "user_id" in vals:
            for record in self:
                self._check_group_owned(
                    [vals.get("group_id", record.group_id.id)],
                    vals.get("user_id") or record.user_id.id,
                )
        return super().write(vals)
