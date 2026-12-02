"""One turn of a Turnstone conversation, mirrored into Odoo."""

import hashlib
from datetime import datetime, timezone

from odoo import _, api, fields, models

# How many consecutive stored turns a page must repeat, at minimum, before the
# mirror accepts that it is the same conversation with the window slid forward
# (see ``_window_shift``). Twenty rows of user text is a fingerprint; one is a
# coincidence.
WINDOW_OVERLAP_ROWS = 20


class TurnstoneMessage(models.Model):
    _name = "turnstone.message"
    _description = "Turnstone Message"
    _order = "sequence, id"

    session_id = fields.Many2one(
        "turnstone.session", required=True, ondelete="cascade", index=True
    )
    # Position in the transcript as Turnstone returned it. Not a timestamp:
    # Turnstone's message list has no per-message time, and ordering by
    # create_date would reshuffle a backfilled history.
    sequence = fields.Integer(required=True, default=0, index=True)

    role = fields.Selection(
        [
            ("user", "User"),
            ("assistant", "Agent"),
            ("tool", "Tool Result"),
            ("system", "System"),
        ],
        required=True,
    )
    body = fields.Text()
    # Rendered names of the tools this turn called, for the "-> pods_list,
    # events_list" line in the chat. The full arguments stay in Turnstone.
    tool_names = fields.Char()
    is_guard_notice = fields.Boolean(
        help="A Turnstone output-guard warning rather than conversation.",
    )

    # -- transcript replacement -------------------------------------------
    #
    # The mirror is REPLACED, not appended: Turnstone can rewind or retry a
    # turn, which removes messages, and diffing an append-only log against a
    # mutable one is how you end up showing a reply that was taken back.
    #
    # But "replace" is only right when the response IS the transcript. A
    # response that carries no messages, or fewer than we already have starting
    # somewhere other than the beginning, is a partial view — a node that has
    # not loaded history yet, or a bounded tail — and replacing with it deletes
    # turns that still exist on the server. So the replacement is guarded, and
    # the guard lives here rather than in the session so that every caller gets
    # it. See discoveries/session-persistence-investigation.md (RC-2/RC-4).
    #
    # There is a THIRD shape the shortening rule structurally cannot see
    # (OTI-5772): a response whose length fills the fetch limit. `detail`
    # answers with a tail (`message_limit`, default 20, clamped 200) and carries
    # no total, no `has_more` and no offset, so a response of exactly
    # `fetch_limit` rows is possibly — not certainly — the whole conversation.
    # A rolling window is the case a length comparison can never catch: each new
    # turn pushes the oldest out and the list stays the same length, so a mirror
    # at the limit silently loses its head on every poll. OTI-5763 measured
    # exactly that on a real server: 20 rows, the user's first message gone,
    # `sync_note` empty. So at the limit only a response that starts with
    # everything already stored is applied, and every at-the-limit response is
    # disclosed in `sync_note` rather than presented as complete.

    @api.model
    def _normalise_rows(self, messages):
        """One dict per Turnstone message that is conversation, view and archive.

        This is the SINGLE place that decides what counts as a turn: which
        roles, which plumbing is dropped, what an attachment-only turn says, and
        where a tool result is cut down to a stub. Two consumers read it and
        they must agree by construction rather than by convention, because a
        turn the chat renders but the archive never records (or the reverse) is
        exactly the loss `turnstone.turn` exists to prevent:

        * ``_render`` builds the disposable view from ``rendered_body`` — the
           280-character tool stub the chat shows;
        * ``_archive_rows`` builds the observed history from ``body`` — the
           whole turn, because a stub is not a reconstruction of what happened
           (`decisions/001-durable-transcript-architecture.md` §2, fidelity).

        Each row also carries the facts identity needs and the view drops: the
        row's own ``timestamp`` (never read before this ticket), its ``_event_id``
        when the server sends one, a digest of its tool calls, and the
        ``fingerprint`` over them (§3).
        """
        rows = []
        for idx, msg in enumerate(messages):
            role = msg.get("role")
            if role not in ("user", "assistant", "tool", "system"):
                continue
            content = msg.get("content")
            body = content
            if isinstance(body, list):
                body = " ".join(str(p.get("text") or "") for p in body)
            body = (body or "").strip()
            tool_names = ", ".join(
                t.get("function", {}).get("name") or t.get("name") or ""
                for t in (msg.get("tool_calls") or [])
            ).strip(", ")

            # The archive keeps the whole turn; the view may shorten it below.
            full_body = body
            is_guard = self.guard_notice_text(role, body)
            # Tool results are enormous and already summarised by the agent's
            # next turn. Keep a stub so the transcript shows work happened.
            if role == "tool":
                body = (body[:280] + "…") if len(body) > 280 else body
            # A system turn that is neither a guard notice nor useful prose is
            # Turnstone plumbing (memory pointers and the like).
            if role == "system" and not is_guard:
                continue
            if not body and not tool_names:
                # Nothing to show. Plumbing for every role but one: an
                # `assistant`/`tool`/`system` row with neither prose nor a tool
                # call is Turnstone's own bookkeeping, and dropping it is the
                # whole point of this filter. A `user` row is not — it is the
                # one thing in the transcript a person knows they sent, so it
                # is kept with a marker instead of vanishing. That is what an
                # attachment-only turn (content parts with no `text` part)
                # used to do, silently, because this skip was applied to every
                # role (OTI-5825 finding 7, fixed by OTI-5834).
                if role != "user":
                    continue
                body = full_body = self._textless_marker(content)

            remote_timestamp = self._remote_timestamp(msg.get("timestamp"))
            tool_call_digest = self._tool_call_digest(msg)
            event_id = msg.get("_event_id")
            rows.append({
                "sequence": idx,
                "role": role,
                "body": full_body,
                "rendered_body": body,
                "tool_names": tool_names or False,
                "is_guard_notice": is_guard,
                "remote_timestamp": remote_timestamp,
                "remote_event_id": (
                    False if event_id in (None, "") else str(event_id)
                ),
                "tool_call_digest": tool_call_digest,
                "fingerprint": self._fingerprint(
                    role, remote_timestamp, full_body, tool_call_digest,
                ),
            })
        return rows

    @api.model
    def _render(self, session, messages):
        """The mirror rows for one Turnstone message list.

        Everything Turnstone sends is not conversation: tool results are
        enormous, memory pointers and other plumbing are noise, and an output
        guard notice is a warning rather than a turn. All three are handled
        here, in one place, so the stored transcript is what the chat shows.

        A turn with no TEXT is not the same thing as plumbing, and treating the
        two alike is how a user's own message disappeared (OTI-5825 finding 7,
        fixed by OTI-5834). An attachment-only turn — content parts with no
        ``text`` part, or an empty body beside tool calls — has nothing for the
        bubble to say, but it is something the user sent, and it is theirs. So
        the blank-turn skip below is scoped to the roles it was written for: a
        blank ``user`` turn is kept and given a marker describing what it
        carried, because a missing turn reads as data loss and an empty bubble
        reads as one the user did not finish writing.

        The filtering itself lives in `_normalise_rows`, shared with the archive
        so the two records can never disagree about what a turn is.
        """
        return [{
            "session_id": session.id,
            "sequence": row["sequence"],
            "role": row["role"],
            "body": row["rendered_body"],
            "tool_names": row["tool_names"],
            "is_guard_notice": row["is_guard_notice"],
        } for row in self._normalise_rows(messages)]

    @api.model
    def _archive_rows(self, messages):
        """`_render`'s turns in the archive's shape: whole bodies, plus identity.

        Called by `turnstone.turn.archive_page` through the sync path, never by
        the chat: the archive is a second record of the same accepted page, and
        it is never read back into the view (§4).
        """
        return [{
            "sequence": row["sequence"],
            "role": row["role"],
            "body": row["body"],
            "tool_names": row["tool_names"],
            "remote_timestamp": row["remote_timestamp"],
            "remote_event_id": row["remote_event_id"],
            "tool_call_digest": row["tool_call_digest"],
            "fingerprint": row["fingerprint"],
        } for row in self._normalise_rows(messages)]

    @staticmethod
    def _remote_timestamp(value):
        """A row's own ``timestamp`` as a naive UTC datetime, or ``False``.

        The field is remote-supplied and has never been read by this module, so
        it is treated as untrusted input rather than parsed optimistically: the
        mock and a real 1.8.3 row send epoch seconds, but the contract only says
        "timestamp", so an ISO-8601 string is accepted too and anything else is
        recorded as absent rather than guessed at. Naive UTC because that is what
        an Odoo Datetime column stores (`fields.Datetime` is timezone-naive).
        """
        if value is None or value == "":
            return False
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(value, tz=timezone.utc).replace(
                    tzinfo=None
                )
            except (OverflowError, OSError, ValueError):
                return False
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return False
            try:
                return datetime.fromtimestamp(float(text), tz=timezone.utc).replace(
                    tzinfo=None
                )
            except (OverflowError, OSError, ValueError):
                pass
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return False
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        return False

    @staticmethod
    def _tool_call_digest(msg):
        """A stable digest of a row's tool calls: their names and ids.

        Part of the fingerprint (§3) and, on its own, what pairs a tool RESULT
        with the call it answers: the names say what ran, the ids say which one.
        Empty when the row called nothing, which is every user row and most
        assistant ones.
        """
        calls = msg.get("tool_calls") or []
        parts = []
        for call in calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = fn.get("name") or call.get("name") or ""
            call_id = call.get("id") or fn.get("id") or ""
            parts.append("%s:%s" % (name, call_id))
        if not parts:
            return False
        return hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()

    @staticmethod
    def _fingerprint(role, remote_timestamp, body, tool_call_digest):
        """§3's content identity: ``sha1(role \\0 timestamp \\0 body \\0 tools)``.

        ``remote_timestamp`` contributes only when the row carried one, so a
        server that sends no timestamps still produces a stable fingerprint over
        what it did send. This is a DESCRIPTION of a turn, not a name for it —
        two identical turns share one — which is why `turnstone.turn` has no
        unique constraint on it and never keys on it.
        """
        stamp = ""
        if remote_timestamp:
            stamp = remote_timestamp.isoformat()
        payload = "\x00".join([
            role or "",
            stamp,
            body or "",
            tool_call_digest or "",
        ])
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _textless_marker(content):
        """The body a textless user turn is rendered with, instead of ``""``.

        An attachment-only turn has no words to show, but it is still something
        the user sent, so it is kept and this is what the bubble says. Saying
        *what* it carried is the difference between "my message is gone" and
        "that was the one with the screenshot"; a bare empty bubble would be
        only marginally better than the missing turn.

        Turnstone sends a multimodal turn as a content LIST: a text part carries
        ``text``, while an image or file part carries its payload under some
        other key. Only the count is used — the mirror keeps text, not bytes —
        and a part that exposes neither a type nor any text is not guessed at.
        """
        attachments = 0
        if isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    continue  # bare strings are text, as the mock normalises them
                if isinstance(part, dict) and (
                    part.get("type") == "text" or "text" in part
                ):
                    continue
                attachments += 1
        if attachments == 1:
            return _("(1 attachment)")
        if attachments > 1:
            return _("(%(count)s attachments)") % {"count": attachments}
        return _("(no text)")

    @staticmethod
    def guard_notice_text(role, body):
        """Whether a stored row is a Turnstone output-guard warning.

        ONE definition, shared by the three places that need it: the writer
        (`_normalise_rows`), so a guard never becomes a plain `system` row the
        view then drops; and the archive's READ path
        (`turnstone.session._archive_payload`), which renders `turnstone.turn`
        rows and has no `is_guard_notice` column to read — the archive stores
        the role and the body, and the rule is a function of exactly those.
        Re-deriving it in two places is how a guard notice rendered from the
        archive would quietly become an ordinary system turn.
        """
        return role == "system" and (body or "").startswith("Output guard:")

    @staticmethod
    def _comparable(rows):
        """What two transcripts must agree on to count as the same turns.

        Sequence is left out: it is re-derived from the payload each time, and
        it shifts when Turnstone inserts plumbing we filter out. Role, body and
        tools are what the user reads. ``body`` is normalised the same way on
        both sides (``or ""``) because the stored column is nullable while a
        rendered row is always a string — mixing them makes every poll look
        like a change and rewrites the whole transcript each time.
        """
        return [(r["role"], r["body"] or "", r["tool_names"] or False,
                 r["is_guard_notice"]) for r in rows]

    # -- the third shape: a response that fills the fetch limit -------------
    #
    # The two rules above catch a response that is SHORTER in a way a rewind
    # does not explain. They cannot catch a response whose length is unchanged,
    # and that is not a corner case: `detail` answers with a TAIL and says
    # nothing about having truncated, so its only signal is the length. Once a
    # conversation fills the page (`message_limit`, the server's 200 clamp), each
    # new turn pushes the oldest one out and the list stays exactly the same
    # length — a rolling window — so a mirror at the limit loses its head on
    # every poll with nothing anywhere recording it. OTI-5763 measured this on a
    # real server (20 rows mirrored while the server held 26, the user's first
    # message gone, `sync_note` empty). OTI-5772 is the fix:
    #
    #   * a page that fills the limit is treated as POSSIBLY partial, and the
    #     fact is disclosed in `sync_note` rather than presented as complete;
    #   * nothing already mirrored is ever dropped because of it — the page is
    #     stitched onto the stored turns it continues, and a page that does not
    #     provably continue them is refused outright.

    @api.model
    def _partial_response_note(self, session, limit, got, kept=None,
                               stitched=False):
        """The disclosure for a response that filled the fetch limit.

        Three statements, because the outcomes differ and a user acts on them
        differently:

        * ``kept is None`` — the page was applied and is possibly a tail, so
          the transcript is presented as possibly missing turns older than the
          first one mirrored, rather than as complete;
        * ``stitched`` — the page was applied *and* the stored turns it
          continues were kept in front of it, so nothing already mirrored was
          dropped, though the conversation may still start after its first turn;
        * otherwise ``kept`` — the page was refused, because applying it would
          have replaced the stored transcript with one whose beginning does not
          continue it. The stored ``kept`` turns were kept.

        The deeper door is named per kind because it exists for only one: a
        coordinator's transcript can be read further back from the console's
        ``/workstreams/{id}/history?limit=500``, while an interactive session has
        no equivalent endpoint at all (OTI-5763 verified both — the
        ``/route/.../history`` twin 404s in 1.8.3). Saying "there is more
        somewhere" without saying where, or presenting the rows at the limit as
        the whole conversation, would be the dishonest version of this note.
        """
        if session.kind == "coordinator":
            deeper = _(
                "Turnstone's console endpoint "
                "`/workstreams/{id}/history?limit=500` reaches further back for "
                "a coordinator.",
            )
        else:
            deeper = _(
                "An interactive session has no deeper endpoint — Turnstone "
                "serves it only through this cluster detail call, so turns it "
                "did not serve cannot be read back into Odoo.",
            )
        if kept is None:
            return _(
                "Turnstone returned %(got)s conversation rows — as many as its "
                "detail endpoint will serve (message_limit=%(limit)s) — so this "
                "conversation may be longer, and its earliest turns may not be "
                "mirrored here. %(deeper)s",
            ) % {"got": got, "limit": limit, "deeper": deeper}
        if stitched:
            return _(
                "Turnstone returned its most recent %(got)s conversation rows — "
                "as many as its detail endpoint will serve "
                "(message_limit=%(limit)s) — so this conversation may be "
                "longer. The %(kept)s earlier turn(s) already stored were kept "
                "in front of them, so nothing mirrored was dropped; turns older "
                "than the first page that ever reached Odoo may still be "
                "missing. %(deeper)s",
            ) % {"got": got, "limit": limit, "kept": kept, "deeper": deeper}
        return _(
            "Turnstone returned its most recent %(got)s conversation rows — as "
            "many as its detail endpoint will serve "
            "(message_limit=%(limit)s) — so this conversation may be longer. "
            "That page did not continue the %(kept)s turn(s) already stored, so "
            "the stored transcript was kept rather than replaced by a page whose "
            "beginning could not be matched to it. %(deeper)s",
        ) % {"got": got, "limit": limit, "kept": kept, "deeper": deeper}

    @staticmethod
    def _overlap(stored, incoming):
        """How much of the stored transcript a page at the limit repeats.

        The question such a page has to answer is: does it continue the
        transcript already mirrored? A page that fills the limit is a *window*
        over the end of the conversation, so as new turns arrive the window
        slides — the page no longer starts where the mirror does, but its
        beginning *is* the mirror's end. Returns how many leading page rows that
        end accounts for, or 0 when the two do not line up (a rewind on the
        server, a page from another conversation, or a coincidence too small to
        trust).

        The floor is `WINDOW_OVERLAP_ROWS` consecutive exact matches, or half the
        shorter list when that is smaller. Stored rows carry the conversation's
        own text, so twenty consecutive matches are a fingerprint; one match is a
        coincidence, and splicing unrelated turns together is worse than refusing
        a page the note explains. The largest usable overlap wins — it is both
        the best evidence and the one that keeps the most stored turns.
        """
        shortest = min(len(stored), len(incoming))
        if not shortest:
            return 0
        floor = max(1, min(shortest // 2, WINDOW_OVERLAP_ROWS))
        for overlap in range(shortest, floor - 1, -1):
            if stored[-overlap:] == incoming[:overlap]:
                return overlap
        return 0

    @api.model
    def _replace_transcript(self, session, messages, authoritative=False,
                            fetch_limit=None):
        """Make the mirror match ``messages``. Returns a note if it refused.

        ``authoritative`` means the caller just changed the remote transcript
        itself (a rewind, or an explicit clear), so a shorter list is the whole
        truth and is applied as given. A background poll cannot know that, so
        for it the two ambiguous shapes are refused instead of applied:

        * **no messages where we have some** — what a node that has not loaded
          history answers, and indistinguishable from "the conversation is
          empty" on this response alone;
        * **fewer messages that are not a prefix of ours** — a bounded/tail-only
          response drops the *head*; a rewind drops the *tail*. If the incoming
          list starts somewhere other than our first turn, it is a partial
          view, not a rewind.

        ``fetch_limit`` is how many rows the caller asked the server for, and it
        adds the third rule (see the block comment above): a page that FILLS the
        limit is possibly partial, whatever its length relative to the mirror.

        A page that fills the limit is also why supersession has to be
        conservative: when a page may be a tail, a turn missing from it may
        simply not have been served, so the archive appends what it sees and
        retracts nothing. Only a page that is known whole — an authoritative
        one, or one under the limit — is allowed to mark turns superseded.

        * A page that continues the mirror — it starts with what is stored, or
          repeats the mirror's tail after the window slid — is applied, with the
          stored turns the window slid past kept in front of it, so nothing
          already mirrored is dropped.
        * A page at the limit that does not continue the mirror is refused,
          because the limit rather than a rewind is the likely reason and
          replacing with it would delete turns that still exist on the server.

        Either way the limit is disclosed in the returned note, so a transcript
        that is possibly a tail is never presented as the whole conversation.
        Pass ``fetch_limit=None`` where the answer is known to be whole — an
        authoritative caller, or a list this module built itself.

        ``messages`` must be the RAW list the server sent: ``_render`` drops
        Turnstone's system plumbing, so a 200-row page can store fewer turns, and
        measuring the limit against the stored rows would miss a truncated page.

        **The archive write happens here, and only where a page is ACCEPTED.**
        That placement is the decision, not an implementation detail
        (`decisions/001-durable-transcript-architecture.md` §1): a page the
        guards above refuse archives nothing, because archiving it would file
        turns under positions the conversation never had — an archive that
        accepts everything is a rubbish bin with a durability story. The write
        runs in the caller's savepoint, immediately before the view is replaced,
        so the archive is never a superset of a view that failed to save nor a
        subset of one that saved.

        A refusal changes nothing and returns the reason, which the session
        stores so the user (and the next investigator) can see why the mirror
        stopped following the server. It is not an exception: a slow-loading
        node is a transient condition, and raising would put an error banner on
        a conversation that is intact.

        Atomicity: unlink-then-create is two statements, so a failure between
        them would leave the session with no transcript at all. The caller runs
        this inside a savepoint (``session.sync_from_server``), which rolls the
        unlink back with the failed create.
        """
        session.ensure_one()
        page = self._render(session, messages)
        existing = self.sudo().search(
            [("session_id", "=", session.id)], order="sequence, id"
        )
        stored = [(rec.role, rec.body or "", rec.tool_names or False,
                   rec.is_guard_notice) for rec in existing]
        incoming = self._comparable(page)

        # Did the server fill the page it was allowed to send? Measured on the
        # RAW list, because that is the list the limit bounds: `_render` drops
        # Turnstone's system plumbing, so a 200-row page can store fewer turns.
        at_limit = bool(fetch_limit) and len(messages) >= fetch_limit
        note = (
            self._partial_response_note(session, fetch_limit, len(messages))
            if at_limit else False
        )

        if not authoritative and stored:
            if not incoming:
                return _(
                    "Turnstone returned no message history, so the %(kept)s stored "
                    "turn(s) were kept rather than cleared. A node that has not "
                    "loaded a session's history yet answers this way.",
                ) % {"kept": len(stored)}
            if incoming == stored:
                # The same transcript, row for row. The view needs no write —
                # but the ARCHIVE is still written, because acceptance is what
                # it records and this page was accepted. It is idempotent: an
                # archive that already holds these turns matches all of them and
                # appends nothing. It is also what lets an archive recover a
                # view that was mirrored before this writer existed.
                self._archive(session, messages, authoritative, at_limit, bool(existing))
                # The disclosure still belongs on the session, or the next poll
                # would clear the note this one wrote and the transcript would
                # look complete again two seconds later.
                return note
            if incoming == stored[:len(incoming)]:
                # The page starts with the whole mirror, so it either IS the
                # mirror (handled above) or adds turns to its end. Either way it
                # is applied as given — growth, or a rewind of zero, is never a
                # partial view. A page that FILLS the limit and starts with the
                # mirror takes this branch too: nothing stored is dropped, and
                # `note` already says the conversation may be longer.
                return self._accept(
                    session, messages, page, existing, at_limit, note,
                )
            if len(incoming) < len(stored) and not at_limit:
                # Shorter and not a prefix: a bounded/tail-only response, which
                # drops the head. A rewind drops the tail, so it is a prefix and
                # never reaches here.
                return _(
                    "Turnstone returned %(got)s of %(kept)s stored turns, and not "
                    "as the beginning of this session's transcript — a partial or "
                    "bounded response. The stored transcript was kept.",
                ) % {"got": len(incoming), "kept": len(stored)}

            if not at_limit:
                # Under the limit the response IS the whole transcript, so a
                # differing list of the same length or longer is applied as
                # given — that is what "replace, not append" means, and it is the
                # behaviour every caller had before this rule existed.
                return self._accept(
                    session, messages, page, existing, at_limit, note,
                )

            # At the limit and not a prefix of the mirror: either the window slid
            # forward (normal on a long conversation) or this page does not
            # belong here. Stitch when the overlap proves continuity; otherwise
            # keep every stored turn and say why, because the limit — not a
            # rewind — is the likely reason the page does not line up.
            overlap = self._overlap(stored, incoming)
            if not overlap:
                return self._partial_response_note(
                    session, fetch_limit, len(messages), kept=len(stored),
                )
            # The overlapping rows are in BOTH lists, so only the stored turns
            # the window slid past are prepended; every page row is kept.
            keep = len(stored) - overlap
            page = [{
                "session_id": session.id,
                "sequence": 0,
                "role": rec.role,
                "body": rec.body or False,
                "tool_names": rec.tool_names or False,
                "is_guard_notice": rec.is_guard_notice,
            } for rec in existing[:keep]] + page
            if keep:
                note = self._partial_response_note(
                    session, fetch_limit, len(messages), kept=keep, stitched=True,
                )
            # `keep == 0` means the page already starts with everything stored:
            # ordinary growth, and the plain disclosure computed above is right.
            return self._accept(
                session, messages, page, existing, at_limit, note,
            )

        # Reached two ways, and both are whole transcripts: an AUTHORITATIVE
        # caller (it just rewound or cleared the remote itself), or a first sync
        # with nothing stored to compare against.
        return self._accept(
            session, messages, page, existing, at_limit, note,
            authoritative=authoritative,
        )

    def _archive(self, session, messages, authoritative, at_limit, view_had_rows):
        """Record the page we were just told is the transcript. Then nothing.

        Deliberately a separate call from the view write that follows it, and
        deliberately FIRST: `decisions/001-durable-transcript-architecture.md`
        §6 step 4 asks for "record what we were told, then show it". The order
        is a matter of clarity rather than of correctness — both writes are in
        the caller's savepoint, so neither can outlive the other — but the order
        is also the one a reader needs in order to see that nothing is archived
        on a page the guards refused, because every call to this method sits on
        an accept path.

        ``view_had_rows`` is whether the view was showing anything before this
        page. Supersession means "the current view stopped showing it" (§2), so
        a view that was already empty retracts nothing: an incoming page that
        proves to be a prefix of the archive after a 404 left no turn behind that
        the view used to show (§3, re-adopt after a 404).
        """
        self.env["turnstone.turn"].archive_page(
            session, self._archive_rows(messages),
            authoritative=authoritative,
            # A page at the fetch limit may be a TAIL of a longer conversation,
            # so it may add turns but must never retract one (§3, §7). An
            # authoritative caller is different: it changed the remote
            # transcript itself, so what it got back is the transcript.
            page_may_be_partial=bool(at_limit) and not authoritative,
            supersede_allowed=view_had_rows,
        )

    def _accept(self, session, messages, page, existing, at_limit, note,
                authoritative=False):
        """The ONE place an accepted page lands: archive first, then the view.

        Every accept path in `_replace_transcript` returns through here, so the
        rule "a refused page archives nothing" is a property of the shape of
        this method's callers rather than a promise each branch has to remember.

        `existing` is read before anything is written, so `view_had_rows`
        describes the view this page is REPLACING — which is exactly what
        supersession is a statement about.
        """
        self._archive(
            session, messages, authoritative, at_limit, bool(existing),
        )
        existing.unlink()
        if page:
            self.sudo().create(self._numbered(session, page))
        return note

    @staticmethod
    def _numbered(session, rows):
        """Give a finished row list one dense sequence per position.

        `_render` numbers the page from zero, and a stitched list starts with
        turns kept from an earlier one, so the halves must not keep their own
        counters: the chat reads by `sequence`, and two rows sharing a number
        interleave. Numbering after composition is the single place that decides
        the order.
        """
        for position, row in enumerate(rows):
            row["session_id"] = session.id
            row["sequence"] = position
        return rows
