"""JSON endpoints the chat client calls.

The OWL client never talks to Turnstone directly, for one reason that decides
the whole shape of this module: the API token is a bearer credential for an
agent harness that can reach Odoo, the cluster and anything else its MCP servers
expose. Putting it in the browser would hand every chat user the full authority
of the server token, regardless of their Odoo groups.

So the browser calls here, these methods check Odoo access, and the server calls
Turnstone.
"""

import json
import logging
from datetime import datetime

from odoo import _, http
from odoo.exceptions import AccessError, UserError
from odoo.http import request

# The header names and the refusal type are the contract with the sender, so
# they come from the model that owns it rather than being restated here. Safe at
# module level: `models/` is imported before `controllers/` in this addon's
# `__init__.py`.
from odoo.addons.turnstone_integration.models.turnstone_automation import (
    WEBHOOK_SIGNATURE_HEADER,
    WEBHOOK_TIMESTAMP_HEADER,
    WebhookRefused,
)

_logger = logging.getLogger(__name__)


class TurnstoneController(http.Controller):

    # -- helpers -----------------------------------------------------------

    def _require_user(self):
        if not request.env.user.has_group("turnstone_integration.group_turnstone_user"):
            raise AccessError(_("You do not have access to Turnstone."))

    def _session(self, session_id):
        """Fetch a session the caller is allowed to see.

        browse + check_access rather than sudo: the record rules in
        security/turnstone_security.xml are the access decision, and going
        around them here would quietly make every session public.
        """
        self._require_user()
        session = request.env["turnstone.session"].browse(int(session_id)).exists()
        if not session:
            raise UserError(_("That Turnstone session no longer exists."))
        session.check_access("read")
        return session

    @staticmethod
    def _error(exc):
        _logger.info("Turnstone request failed: %s", exc)
        return {"error": str(exc)}

    # -- catalogue ---------------------------------------------------------

    @http.route("/turnstone/bootstrap", type="jsonrpc", auth="user")
    def bootstrap(self, current_session_id=None):
        """Everything the client needs to render before the user does anything."""
        try:
            self._require_user()
            Connection = request.env["turnstone.connection"]
            conns = Connection.search([])
            usable = conns.filtered(
                lambda c: not c.sudo().allowed_group_ids
                or (request.env.user.group_ids & c.sudo().allowed_group_ids)
            )
            icp = request.env["ir.config_parameter"].sudo()
            return {
                "agents": [
                    {
                        "id": a.id,
                        "name": a.name,
                        "description": a.description or "",
                        "kind": a.kind,
                        "skill": a.sudo().skill or None,
                        "persona": a.sudo().persona or None,
                        "model": a.sudo().model_alias or None,
                        "connection_id": a.connection_id.id,
                        "connection_name": a.connection_id.name,
                        "supports_attachments": a.kind == "coordinator",
                        "color": a.color,
                    }
                    for a in request.env["turnstone.agent"]._available_for_user()
                ],
                "connections": [
                    {
                        "id": c.id,
                        "name": c.name,
                        "is_default": c.is_default,
                        "default_skill": c.sudo().default_skill or None,
                        "default_persona": c.sudo().default_persona or None,
                    }
                    for c in usable
                ],
                "sessions": self._session_list(include_id=current_session_id),
                # The caller's own folders, so the rail can draw its group
                # sections and the row-sheet can offer "file in a group" before
                # the user opens the sheet. Scoped to the caller by hand, not by
                # the record rules alone — see `_group_list()`.
                "groups": self._group_list(),
                "is_manager": request.env.user.has_group(
                    "turnstone_integration.group_turnstone_manager"
                ),
                "poll_interval": int(
                    icp.get_param("turnstone_integration.poll_interval", 2000)
                ),
                "show_tool_calls": icp.get_param(
                    "turnstone_integration.show_tool_calls", "True"
                ) in ("True", "true", "1", True),
                # The caller's own palette, read at boot so the first paint is
                # already correct rather than flashing light and then repainting.
                # Odoo has no theme setting to inherit (see models/res_users.py),
                # so this field IS the answer; the default is light.
                "chat_theme": self._chat_theme(),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @staticmethod
    def _chat_theme():
        """The caller's stored chat palette, `light` when it is somehow unset.

        Read off the caller's own record, which they may always read. `or
        "light"` covers a row written before the field existed (NULL) and any
        future value this module does not recognise: the client renders what it
        is told, so an unknown string would mean no `data-bs-theme` at all and
        the stylesheet's light default — saying `light` here is the same answer
        and one the client can act on.
        """
        theme = request.env.user.turnstone_chat_theme
        return theme if theme in ("light", "dark") else "light"

    def _session_list(self, include_id=None):
        """Sessions for the sidebar.

        Two things this list has to get right, because it is the only way a
        user gets back to a chat they left:

        * A session they walked away from is still listed. Closed sessions are
          included rather than filtered out: `action_close` keeps the row and
          its transcript (only the remote workstream is closed), so hiding it
          makes a chat that still exists look deleted. They come after the open
          ones and are capped, so history cannot crowd out live work. The row
          carries its state, so the client can show it as closed.
        * `include_id` is never optional in practice: a subagent is usually
          CLOSED by the time you open it — a coordinator calls close_all_children
          when it is done — so it must stay listed while the user is standing on
          it. It is accepted as an int, a numeric string, or a list of either
          (the client may send one or several), and anything unusable is
          ignored rather than raising: a malformed hint must not cost the user
          their whole sidebar.

        **The rail is the caller's own sessions for everyone, managers
        included.** Access *per se* is the record rules' decision — this method
        never widens or narrows what a user may read — but a listing is a
        different question from a permission, and the rules cannot answer it:
        `rule_session_manager` is `[(1, '=', 1)]`, deliberately, so a manager's
        `search()` returns every session in the database. That is right for the
        **Sessions table view** and for opening any session by id (deep links,
        `action_open_chat`), and wrong for a sidebar: an admin's rail was every
        user's chats, which is a sea of other people's work rather than a list
        of their own.

        So the owner is an explicit term on every search below, and the record
        rules still apply on top of it: `user_id` narrows a manager's view to
        their own sessions, and the ordinary user's `rule_session_own` already
        says the same thing. `include_id` does not widen it either — it rescues
        a row from outside the two tiers, not from another owner. Neither the
        rule nor the table view changes.
        """
        owner = request.env.user
        Session = request.env["turnstone.session"]
        # Two tiers, because one window over everything lets a long history of
        # closed chats push a live one out of the sidebar. Open sessions keep
        # the original 60-row budget; closed ones are appended after them,
        # bounded, so a chat the user closed stays reachable without ever
        # displacing work in progress.
        sessions = Session.search(
            [("user_id", "=", owner.id), ("state", "!=", "closed")], limit=60,
        )
        closed = Session.search([
            ("user_id", "=", owner.id),
            ("state", "=", "closed"),
            ("id", "not in", sessions.ids),
        ], limit=20)
        sessions |= closed
        # The session being opened may be older than either window (a long
        # sidebar), so fetch it explicitly rather than dropping the user onto a
        # conversation that appears nowhere. Still the caller's own: the hint
        # names a row, it does not lend one.
        keep = self._as_ids(include_id)
        missing = [i for i in keep if i not in sessions.ids]
        if missing:
            sessions |= Session.search([
                ("user_id", "=", owner.id), ("id", "in", missing),
            ])

        # Pull in subagents of everything listed, whatever their state. A
        # coordinator closes its children when it is done, so filtering them out
        # would make the tree appear only while you happen to be standing on a
        # child — it would vanish the moment you went back to the parent. The
        # roll-up follows the caller's own sessions, so it cannot reach into
        # somebody else's tree: `parent_ws` is drawn from the rows above.
        parent_ws = [s.ws_id for s in sessions if s.ws_id]
        if parent_ws:
            children = Session.search([
                ("user_id", "=", owner.id),
                ("parent_ws_id", "in", parent_ws),
                ("id", "not in", sessions.ids),
            ], limit=60)
            sessions |= children
        # A recordset union does not re-apply `_order`, and the sidebar (and the
        # "newest session for this agent" fallback) expects newest first.
        sessions = sessions.sorted(
            key=lambda s: (s.last_activity or datetime.min, s.id), reverse=True
        )
        return sessions._list_payload()

    @staticmethod
    def _as_ids(value):
        """Normalise an id hint to a list of ints, dropping anything unusable."""
        if value in (None, False, ""):
            return []
        values = value if isinstance(value, (list, tuple)) else [value]
        out = []
        for item in values:
            try:
                out.append(int(item))
            except (TypeError, ValueError):
                continue
        return out

    @http.route("/turnstone/catalog", type="jsonrpc", auth="user")
    def catalog(self, connection_id):
        """Skills and personas available on a server, for the new-session form."""
        try:
            self._require_user()
            conn = request.env["turnstone.connection"].browse(int(connection_id)).exists()
            if not conn:
                raise UserError(_("No such Turnstone server."))
            conn._check_user_allowed()
            client = conn._client()
            skills = client.skills()
            personas = client.personas()
            # /v1/api/models is empty when aliases come from the node's TOML
            # rather than the DB, which is this deployment's shape. Harvest the
            # aliases actually in use so the picker suggests something real, and
            # still allow free text.
            aliases = set()
            try:
                for row in (client.cluster_workstreams(per_page=200).get("workstreams") or []):
                    alias = row.get("model_alias") or row.get("model")
                    if alias:
                        aliases.add(alias)
            except UserError:
                pass
            for extra in (conn.sudo().default_model,):
                if extra:
                    aliases.add(extra)
            return {
                "models": sorted(aliases),
                "skills": [
                    {
                        "name": s.get("name"),
                        "description": (s.get("description") or "")[:200],
                        "kind": s.get("kind"),
                    }
                    for s in skills
                    if not s.get("hidden_from_menu")
                ],
                "personas": [
                    {
                        "name": p.get("name"),
                        "display_name": p.get("display_name") or p.get("name"),
                        "description": (p.get("description") or "")[:200],
                        "applies_to_kinds": (
                            ", ".join(p["applies_to_kinds"])
                            if isinstance(p.get("applies_to_kinds"), list)
                            else (p.get("applies_to_kinds") or "")
                        ),
                    }
                    for p in personas
                    if p.get("enabled", True)
                ],
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    # -- sessions ----------------------------------------------------------

    @http.route("/turnstone/session/new", type="jsonrpc", auth="user")
    def session_new(self, connection_id=None, name=None, skill=None, persona=None,
                    model=None, kind=None):
        try:
            self._require_user()
            Connection = request.env["turnstone.connection"]
            conn = (
                Connection.browse(int(connection_id)).exists()
                if connection_id
                else Connection._default_for_user()
            )
            if not conn:
                raise UserError(_("No such Turnstone server."))
            conn._check_user_allowed()
            if kind not in ("interactive", "coordinator"):
                kind = "interactive"
            session = request.env["turnstone.session"].create({
                "name": name or request.env["turnstone.session"].placeholder_name(),
                "connection_id": conn.id,
                "skill": skill or False,
                "persona": persona or False,
                "model_alias": model or False,
                "kind": kind,
            })
            request.env["turnstone.audit.log"].log("session_create", session=session)
            # The workstream itself is created lazily on the first message, so
            # opening the composer and changing your mind costs nothing on the
            # Turnstone side.
            return {
                "session": session._as_dict(),
                "sessions": self._session_list(include_id=session.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/new_from_agent", type="jsonrpc", auth="user")
    def session_new_from_agent(self, agent_id, name=None):
        """Start a session from a saved agent configuration.

        This is the path users should normally take: the agent already carries a
        valid kind/skill/persona/model combination, so the quiet failure mode
        (an interactive session asked to fan out) cannot happen by accident.

        The name seeds the PLACEHOLDER (`New session`), not `agent.name`. That
        looks backwards — the agent's name is more informative than
        "New session" — but it is the one thing that made a title impossible on
        this path: `_detail_vals()` adopts Turnstone's own title only while the
        name still reads as the placeholder, precisely so a user's rename
        survives every poll (OTI-5866). Seeding `agent.name` made that gate
        false from the first instant, so every chat started here was stamped
        with the agent's name for its whole life, and the rail showed one
        `Mock Chat Agent` row after another (OTI-5902).

        The agent's name is not lost: it is `agent_id`, which the rail draws as
        the row's own meta line (`row.agent_name`), and which the row sheet and
        the Sessions list read. What the title slot holds is the conversation's
        own title once Turnstone has one — and until then the rail stands in the
        first user message (`railRowLabel` in `turnstone_local_state.js`), which
        distinguishes two chats of the same agent in a way the agent's name
        never could.
        """
        try:
            self._require_user()
            agent = request.env["turnstone.agent"].browse(int(agent_id)).exists()
            if not agent:
                raise UserError(_("No such agent."))
            try:
                agent._check_user_allowed()
            except UserError:
                request.env["turnstone.audit.log"].log(
                    "access_denied", agent=agent,
                    detail=_("Tried to start an agent they are not permitted to use."),
                )
                raise
            Session = request.env["turnstone.session"]
            session = Session.create({
                "name": name or Session.placeholder_name(),
                "connection_id": agent.connection_id.id,
                "agent_id": agent.id,
                "kind": agent.kind,
                "skill": agent.sudo().skill or False,
                "persona": agent.sudo().persona or False,
                "model_alias": agent.sudo().model_alias or False,
            })
            request.env["turnstone.audit.log"].log(
                "session_create", session=session, agent=agent,
            )
            return {
                "session": session._as_dict(),
                "sessions": self._session_list(include_id=session.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    # -- attachments -------------------------------------------------------

    @http.route("/turnstone/session/attachments", type="jsonrpc", auth="user")
    def session_attachments(self, session_id):
        try:
            session = self._session(session_id)
            return {
                "supports_attachments": session.supports_attachments,
                "attachments": session.attachments(),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/attachment/add", type="jsonrpc", auth="user")
    def session_attachment_add(self, session_id, filename, content, mime_type=None):
        try:
            session = self._session(session_id)
            session.check_access("write")
            result = session.action_add_attachment(filename, content, mime_type)
            return {"attachment": result, "attachments": session.attachments()}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/attachment/remove", type="jsonrpc", auth="user")
    def session_attachment_remove(self, session_id, attachment_id):
        try:
            session = self._session(session_id)
            session.check_access("write")
            session.action_remove_attachment(attachment_id)
            return {"attachments": session.attachments()}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/get", type="jsonrpc", auth="user")
    def session_get(self, session_id, sync=True):
        try:
            session = self._session(session_id)
            if sync and session.ws_id:
                return {"session": session.sync_from_server()}
            return {"session": session._as_dict()}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/rename", type="jsonrpc", auth="user")
    def session_rename(self, session_id, name):
        """Rename a conversation the caller may write.

        Access is `_session()`'s decision plus the record rule behind it, and
        neither is widened for this: a session belongs to its owner (a manager
        may rename any, because `rule_session_manager` lets them write every
        session anyway), and `action_rename` writes without sudo on a recordset
        that has already been checked. Renaming somebody else's conversation is
        therefore refused by the ORM, not by a second hand-written check here.

        The name is the only thing this route can set. See `action_rename` for
        why that boundary is deliberate rather than an oversight.
        """
        try:
            session = self._session(session_id)
            session.check_access("write")
            return {
                "session": session.action_rename(name),
                "sessions": self._session_list(include_id=session.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/archive", type="jsonrpc", auth="user")
    def session_archive(self, session_id, active=None):
        """Put a conversation away in the sidebar, without telling Turnstone.

        Archive is local tidiness, not a statement about the work: the remote
        workstream keeps running, the transcript stays, and the agent is not
        stopped. `/turnstone/session/close` is the route that ends the remote
        workstream — see `action_archive` for why the two must not be
        conflated.

        Access is `_session()`'s decision plus `check_access("write")`, exactly
        as rename is: `rule_session_own` and `rule_session_manager` are the
        decision on who may put a row away, and nothing here widens or narrows
        them. `action_archive` writes without sudo for the same reason.

        `active` is **the state the caller wants the row to be in**, and a
        single route serves both directions because the rail has one button: it
        posts `{session_id, active: !row.active}` here, so `active: false` puts
        the row away and `active: true` brings it back (OTI-5892). Omitted, the
        route does what its name says — archive — which is what it did before
        the parameter existed. This is the *only* spelling: `/turnstone/`
        `session/unarchive` is the same operation with the other default, so a
        caller never has to guess which of two routes takes the target state.

        Answers with the sidebar rows. When the row is now *in* the listing
        (the unarchive direction, or a no-op on an active row) it answers with
        the session payload too, because the header of the conversation the
        caller is standing on has changed. It does **not** when the row has
        just left — that is the point of the call — because returning its dict
        would invite a caller to redraw a header for a conversation the sidebar
        no longer offers.
        """
        return self._set_session_active(session_id, False if active is None else active)

    @http.route("/turnstone/session/unarchive", type="jsonrpc", auth="user")
    def session_unarchive(self, session_id, active=None):
        """Bring a conversation back into the sidebar.

        The same operation as `session_archive()` with `active=True` as its
        default, and it honours an explicit `active` for the same reason that
        route does: one parameter, meaning "the state I want", on both, so a
        client that has the row's current value cannot get the direction wrong
        by picking the route from a stale copy of it.
        """
        return self._set_session_active(session_id, True if active is None else active)

    def _set_session_active(self, session_id, active):
        """Archive or restore one conversation, as the caller asked.

        The shared body of the two routes above. Nothing here decides access:
        `_session()` applies the record rules and `check_access("write")` asks
        them again for the write, and `action_archive`/`action_unarchive` write
        without sudo — so another user's conversation is refused by the ORM,
        and a manager's is allowed, exactly as for rename.

        Each of those two methods logs one audit row for each record that
        actually changed, so a repeat in either direction adds nothing to the
        trail. Calling the one that matches the wanted state (rather than
        always archiving) is what keeps that true: `action_archive()` on an
        already-archived row would log nothing, but `action_unarchive()` on an
        archived row is the only way back and must be reachable through the
        route the client already calls.
        """
        try:
            session = self._session(session_id)
            session.check_access("write")
            if self._flag(active, default=False):
                session.action_unarchive()
            else:
                session.action_archive()
            payload = {"sessions": self._session_list(include_id=session.id)}
            if session.active:
                payload["session"] = session._as_dict()
            return payload
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @staticmethod
    def _flag(value, default=False):
        """A truth value from a JSON-RPC body parameter.

        A JSON boolean arrives as a real `bool`, so this is mostly `bool()`.
        The string forms are accepted rather than silently inverted: `bool("false")`
        is `True`, and a caller that sent "false" must not get the row archived
        because of a type it did not expect. Omitted means the route's own
        default — see `session_archive()`.
        """
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() not in ("", "0", "false", "no", "off")
        return bool(value)

    # -- organising a session: star, pin, folder --------------------------
    #
    # Every route below acts on the CALLER's own preference row for the session,
    # never the session's owner's. That is the whole security story of this
    # block, and it is not merely a convention:
    #
    # * `rule_preference_own` scopes writes and creates to `user_id = me`, and it
    #   is the only write rule in play (the manager rule is read-only), so a
    #   route that tried to name somebody else would be refused by the ORM.
    # * `rule_preference_manager` widens *reading* to every preference. So a
    #   manager may READ the owner's star — which is exactly why no route here
    #   reads a preference it did not scope to `request.env.user` itself, and
    #   why `_own_by_session()` carries the `user_id` term by hand.
    #
    # A manager therefore organises their own sidebar: starring a session
    # somebody else started stars it for THEM, and their star is invisible to
    # its owner. That is what a personal sidebar means, and the rail's sections
    # are scoped to the person looking at them.
    #
    # Every route answers with the same `{"sessions": [...]}` shape the rail
    # already re-renders from, plus the caller's own preference for the session
    # it touched. The client has one set of fields to read whether it called a
    # toggle or a bootstrap.

    @staticmethod
    def _group_list():
        """The caller's OWN folders as `{id, name, sequence}`, in their order.

        `_mine()`, not `search([])`: a manager's record rules widen reading to
        every folder, and this list feeds a chooser for the caller's own
        sidebar. See `turnstone.session.group._mine()`.

        Used by `bootstrap()` (so the rail can draw its sections on first paint)
        and by the route that creates one, so both hand the client the same
        shape.
        """
        return [
            {"id": g.id, "name": g.name, "sequence": g.sequence}
            for g in request.env["turnstone.session.group"]._mine()
        ]

    def _own_preference(self, session):
        """The CALLER's preference row for `session`, created if it has none.

        Only the routes that actually set something use this, because creating a
        row is a write: resolving a preference this way on a read path would
        write one row per session on every page load, and a `last_opened_at` on
        a chat nobody opened is a lie the recents ordering would believe. The
        read path goes through `_own_by_session()`, which never writes.

        `upsert_for()` owns the (session, user) pair and the create-race, so
        there is nothing here but the two arguments it needs: the session, and
        `opened=False` because starring or filing a chat is not opening it.
        """
        return request.env["turnstone.session.preference"].upsert_for(
            session, opened=False,
        )

    def _preference_payload(self, session):
        """The caller's own star/pin/folder for one session, as JSON.

        Read back through the grouped query the sidebar uses, so the value the
        client is handed after a toggle is the value the next poll will show,
        not a Python-side guess at it.
        """
        pref = request.env["turnstone.session.preference"]._own_by_session([session.id])
        row = pref.get(session.id) or {}
        return {
            "session_id": session.id,
            "favourite": bool(row.get("favourite")),
            "pinned": bool(row.get("pinned")),
            "group_id": row.get("group_id"),
            "group_name": row.get("group_name"),
        }

    @http.route("/turnstone/session/favourite", type="jsonrpc", auth="user")
    def session_favourite(self, session_id, favourite=None):
        """Star or un-star a chat, for the caller.

        `favourite` omitted means "flip it", which is what a single ★ control
        sends; an explicit value is accepted so a client that knows the target
        state does not depend on the server agreeing with its copy of it.

        Starring is not opening: `opened=False`, so the recents ordering does
        not move a chat the user never opened to the top of "last opened".
        """
        try:
            session = self._session(session_id)
            pref = self._own_preference(session)
            value = (not pref.favourite) if favourite is None else bool(favourite)
            pref.write({"favourite": value})
            return {
                "preference": self._preference_payload(session),
                "sessions": self._session_list(include_id=session.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/pin", type="jsonrpc", auth="user")
    def session_pin(self, session_id, pinned=None):
        """Pin or unpin a chat, for the caller. `pinned` omitted flips it.

        Same `opened=False` as the star, for the same reason.
        """
        try:
            session = self._session(session_id)
            pref = self._own_preference(session)
            value = (not pref.pinned) if pinned is None else bool(pinned)
            pref.write({"pinned": value})
            return {
                "preference": self._preference_payload(session),
                "sessions": self._session_list(include_id=session.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/group", type="jsonrpc", auth="user")
    def session_group(self, session_id, group_id=None):
        """File the chat into one of the CALLER's folders, or unfiled if None.

        The folder is chosen from the caller's own list (the client gets it from
        `/turnstone/session/groups`), and `_check_group_owned()` in the model is
        the other half of that promise: it refuses a `group_id` that belongs to
        somebody else, whichever route stored it. So this method does not need
        to restate the ownership test — but it does need to *not* pass the
        caller's id in, which `upsert_for()` guarantees by treating `user_id` as
        an argument rather than a value.

        Filing the same chat twice moves it rather than adding a second folder:
        `group_id` is one field on the one row per (session, user).
        """
        try:
            session = self._session(session_id)
            pref = self._own_preference(session)
            pref.write({"group_id": int(group_id) if group_id else False})
            return {
                "preference": self._preference_payload(session),
                "sessions": self._session_list(include_id=session.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/groups", type="jsonrpc", auth="user")
    def session_groups(self, name=None):
        """The caller's own folders, and the way to make one.

        One route for both, because the rail's sheet needs exactly these two
        things and the client already calls one endpoint for both: with `name`
        it creates a folder and answers with it, without it answers with the
        list. Splitting them would give the sheet two failure paths to report
        for one interaction.

        "My groups" means the caller's: `_group_list()` scopes it by hand, and
        a manager is deliberately NOT offered the team's folders here. A manager
        may read every folder (that is how the team-organisation question is
        answered), but this list feeds a *chooser for their own sidebar*, and
        offering somebody else's folder would be an option whose only possible
        outcome is the refusal `_check_group_owned()` gives.
        """
        try:
            self._require_user()
            Group = request.env["turnstone.session.group"]
            group = None
            if name is not None:
                label = (name or "").strip()
                if not label:
                    raise UserError(_("A group needs a name."))
                # As the caller, so `user_id` defaults to them and the create
                # branch of `rule_group_own` refuses anything else.
                group = Group.create({"name": label})
            return {
                # `groups` is the key `syncRailGroups()` reads; the flat list is
                # the one shape the rail needs, `{id, name}`, plus `sequence` so
                # a client can keep the person's own order without a second
                # call.
                "groups": self._group_list(),
                "group": {"id": group.id, "name": group.name} if group else None,
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)


    @http.route("/turnstone/chat/theme", type="jsonrpc", auth="user")
    def chat_theme(self, theme=None):
        """Read, or set, the caller's own chat palette.

        A route rather than a direct `res.users` write from the client, for the
        reason every other write in this module is a route: the browser talks to
        this module and the module talks to Odoo. It also gives one place to
        refuse a value the field would refuse anyway, in words a user can read.

        Only ever the caller's own record — `request.env.user`, never an id from
        the request. A chat palette is a personal choice, and accepting a
        `user_id` here would turn a cosmetic setting into a way to write on
        somebody else's user record. `SELF_WRITEABLE_FIELDS` in
        models/res_users.py is the second half of the same promise: it is what
        lets an ordinary user write this one field on their own record, and it
        cannot be used against anyone else's.

        With no `theme`, it answers with the current value — the same payload
        shape the write returns, so a client can use one handler for both.
        """
        try:
            self._require_user()
            if theme is not None:
                if theme not in ("light", "dark"):
                    raise UserError(
                        _("A chat theme is either light or dark, not %(theme)s.",
                          theme=theme)
                    )
                request.env.user.turnstone_chat_theme = theme
            return {"theme": self._chat_theme()}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/send", type="jsonrpc", auth="user")
    def session_send(self, session_id, body):
        """Deliver one message, continuing the conversation first if it has to.

        The continuation branch is in the MODEL (`action_send()` →
        `_continue_for_send()` → `continue_once()`), not here, and that is
        deliberate: this route is one of several ways into a send, and "a
        message on an old conversation picks it back up" has to be a property of
        sending rather than of this one caller. The route stays thin — access,
        the call, the rail — and a message posted straight at it (a retry, a
        second tab, a script) gets the same automatic continuation the composer
        does, keyed and adopted so it cannot happen twice.

        `session_id` in the answer is the row the message actually landed in. It
        differs from the request's only when the continuation had to REVIVE the
        conversation, which makes a new row; a client that keeps sending must
        use the answer's id from then on, or it keeps asking the old row to
        continue itself.
        """
        try:
            session = self._session(session_id)
            session.check_access("write")
            payload = session.action_send(body)
            landed = self._session(payload["id"])
            return {
                "session": payload,
                "session_id": landed.id,
                "sessions": self._session_list(include_id=landed.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/continue", type="jsonrpc", auth="user")
    def session_continue(self, session_id):
        """Carry a closed or forgotten conversation on, and say where it landed.

        `turnstone.session.continue_conversation()` (#5941) is the decision
        layer — resume the workstream, revive from the archive, or answer that
        neither applies — and it had no route. The chat needed one: a closed
        session's composer used to be locked with a refusal, and the lock was
        the only thing standing between the user and this behaviour (#5942).

        **This route decides nothing and sends nothing.** It answers with the
        chooser's own result plus the session payload for the row it names, so
        a caller can act on it without re-reading the row:

            {"continuation": {path, session_id, condensed, reason, ...},
             "session":      {...},   # `session_id`, already synced
             "sessions":     [...]}   # the caller's rail

        `session_id` is the row the caller is now in — the SAME one for a
        resume, a NEW one for a revive — and it is never null, so the client
        routes to it without a null check.

        Separate from `/turnstone/session/send` on purpose: this is one
        question ("can this carry on, and as what?") with an answer a person
        may need to read, and folding a message into it would make a revive
        deliver something on a path that has not been proven yet. Whatever
        sends the first message afterwards is the send path that already
        exists. #5944 owns making the two atomic and idempotent.

        Access is `_session()` plus `check_access("write")`: this creates
        remote objects (a fork, or a whole new workstream), so it may not be a
        way to continue somebody else's conversation. `continue_conversation()`
        checks ownership again on the recordset itself.

        **`continue_once()`, not `continue_conversation()` (OTI-5944).** The two
        differ only in what they add around the chooser, and both are what this
        route is for: a blocking per-session lock, so two tabs (or a retried
        request) cannot continue the same conversation at the same time, and a
        lookup by the derived continuation key, so the second attempt ADOPTS the
        first's answer instead of forking twice or reviving twice. The answer
        keeps the same shape, plus `adopted: true` when this call adopted. The
        client does not have to know: it routes to `session_id` and sends, which
        is correct for an adopted answer too (the same row for a resume, the row
        the revive already made for a revive).
        """
        try:
            session = self._session(session_id)
            session.check_access("write")
            continuation = session.continue_once()
            landed = self._session(continuation["session_id"])
            return {
                "continuation": continuation,
                "session": landed._as_dict(),
                "sessions": self._session_list(include_id=landed.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/approve", type="jsonrpc", auth="user")
    def session_approve(self, session_id, approved, feedback=None):
        try:
            session = self._session(session_id)
            session.check_access("write")
            return {"session": session.action_approve(approved, feedback=feedback)}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/cancel", type="jsonrpc", auth="user")
    def session_cancel(self, session_id):
        try:
            session = self._session(session_id)
            session.check_access("write")
            return {"session": session.action_cancel_generation()}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/close", type="jsonrpc", auth="user")
    def session_close(self, session_id):
        try:
            session = self._session(session_id)
            session.check_access("write")
            session.action_close()
            return {"sessions": self._session_list()}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/retry", type="jsonrpc", auth="user")
    def session_retry(self, session_id):
        try:
            session = self._session(session_id)
            session.check_access("write")
            return {"session": session.action_retry()}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/rewind", type="jsonrpc", auth="user")
    def session_rewind(self, session_id, turns=1):
        try:
            session = self._session(session_id)
            session.check_access("write")
            return {"session": session.action_rewind(turns=turns)}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/cancel_queued", type="jsonrpc", auth="user")
    def session_cancel_queued(self, session_id, msg_id=None):
        """Remove the queued message — NOT a Stop.

        ``msg_id`` is the id the browser got on the session payload and drew its
        Remove control for, passed back so the retraction names the message the
        person is looking at (1.8.3's ``DequeueRequest`` requires it). Optional
        so an older client, and the model's own callers, still work: the model
        falls back to the session's current id.

        The model answers ``{"session": …, "queue": …}`` because the outcome
        decides how it is worded — ``removed`` and ``not_found`` both mean the
        message will not be sent, and only the first one means "you took it
        back". Flat here so it is the one payload the client reads.
        """
        try:
            session = self._session(session_id)
            session.check_access("write")
            result = session.action_cancel_queued(msg_id=msg_id)
            return {
                "session": result["session"],
                "queue": result["queue"],
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/children", type="jsonrpc", auth="user")
    def session_children(self, session_id):
        """Subagents this session spawned."""
        try:
            session = self._session(session_id)
            children = session._children()
            # Which of them already have an Odoo record, so the UI can offer
            # "open" rather than "attach" where it applies.
            known = {
                s.ws_id: s.id
                for s in request.env["turnstone.session"].search(
                    [("ws_id", "in", [c["ws_id"] for c in children])]
                )
            }
            for child in children:
                child["odoo_session_id"] = known.get(child["ws_id"])
            return {"children": children}
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/session/adopt", type="jsonrpc", auth="user")
    def session_adopt(self, connection_id, ws_id, name=None):
        """Join a workstream that already exists in Turnstone."""
        try:
            self._require_user()
            session = request.env["turnstone.session"].adopt(connection_id, ws_id, name=name)
            return {
                "session": session._as_dict(),
                "sessions": self._session_list(include_id=session.id),
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    # -- live cluster view -------------------------------------------------

    @http.route("/turnstone/live", type="jsonrpc", auth="user")
    def live(self, connection_id=None, state=None):
        """What Turnstone is doing right now, across the whole cluster.

        Manager-only. The feed covers every workstream on the server regardless
        of who started it, including scheduled jobs and work from other systems,
        and a session name alone can disclose what another team is working on.
        Ordinary users get their own sessions through /turnstone/bootstrap.
        """
        try:
            if not request.env.user.has_group(
                "turnstone_integration.group_turnstone_manager"
            ):
                raise AccessError(
                    _("Only Turnstone Administrators can see cluster-wide activity.")
                )
            Connection = request.env["turnstone.connection"]
            conn = (
                Connection.browse(int(connection_id)).exists()
                if connection_id
                else Connection._default_for_user()
            )
            if not conn:
                raise UserError(_("No such Turnstone server."))
            client = conn._client()
            overview = client.cluster_overview()
            feed = client.cluster_workstreams(state=state, per_page=200)
            rows = feed.get("workstreams") or []

            known = {
                s.ws_id: s.id
                for s in request.env["turnstone.session"].sudo().search(
                    [("ws_id", "in", [r.get("id") for r in rows if r.get("id")])]
                )
            }
            return {
                "connection_id": conn.id,
                "connection_name": conn.name,
                "overview": overview,
                "workstreams": [
                    {
                        "ws_id": r.get("id"),
                        "name": r.get("title") or r.get("name") or (r.get("id") or "")[:12],
                        "state": r.get("state"),
                        "kind": r.get("kind"),
                        "parent_ws_id": r.get("parent_ws_id"),
                        "activity": r.get("activity") or "",
                        "activity_state": r.get("activity_state") or "",
                        "model": r.get("model_alias") or r.get("model"),
                        "persona": r.get("persona"),
                        "tokens": r.get("tokens") or 0,
                        "tool_calls": r.get("tool_calls") or 0,
                        "context_ratio": r.get("context_ratio") or 0,
                        "node": r.get("node"),
                        "odoo_session_id": known.get(r.get("id")),
                    }
                    for r in rows
                ],
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    # -- schedules ---------------------------------------------------------

    @http.route("/turnstone/schedules", type="jsonrpc", auth="user")
    def schedules(self, connection_id=None):
        """Turnstone's scheduled tasks. Read-only, and managers only.

        A schedule is server-wide configuration, not the caller's own work, and
        its payload names skills and personas that an ordinary chat user has no
        reason to enumerate.
        """
        try:
            if not request.env.user.has_group(
                "turnstone_integration.group_turnstone_manager"
            ):
                raise AccessError(_("Only Turnstone Administrators can view schedules."))
            Connection = request.env["turnstone.connection"]
            conn = (
                Connection.browse(int(connection_id)).exists()
                if connection_id
                else Connection._default_for_user()
            )
            tasks = conn._client().schedules()
            return {
                "connection_id": conn.id,
                "schedules": [
                    {
                        "task_id": t.get("task_id") or t.get("id"),
                        "name": t.get("name"),
                        "cron": t.get("cron") or t.get("cron_expression"),
                        "timezone": t.get("timezone"),
                        "skill": t.get("skill"),
                        "persona": t.get("persona"),
                        "enabled": t.get("enabled", True),
                        "last_run": t.get("last_run") or t.get("last_run_at"),
                        "next_run": t.get("next_run") or t.get("next_run_at"),
                    }
                    for t in tasks
                ],
            }
        except (UserError, AccessError) as exc:
            return self._error(exc)

    @http.route("/turnstone/schedule/runs", type="jsonrpc", auth="user")
    def schedule_runs(self, connection_id, task_id):
        try:
            if not request.env.user.has_group(
                "turnstone_integration.group_turnstone_manager"
            ):
                raise AccessError(_("Only Turnstone Administrators can view schedules."))
            conn = request.env["turnstone.connection"].browse(int(connection_id)).exists()
            if not conn:
                raise UserError(_("No such Turnstone server."))
            return {"runs": conn._client().schedule_runs(task_id)}
        except (UserError, AccessError) as exc:
            return self._error(exc)


class TurnstoneWebhookController(http.Controller):
    """The inbound side: an external system hands us a signed event (OTI-5755).

    WHY THIS IS NOT `type="json"`

    The ticket asked for a `type="json"` route. In Odoo 19 that name is a
    deprecated alias for `jsonrpc` (`odoo/http.py`, the `@route` decorator), and
    a jsonrpc endpoint cannot satisfy two of the ticket's own criteria:

    * its dispatcher turns every exception into an HTTP **200** with a
      `serialize_exception()` body — including a full traceback — so "bad
      signature and replay are rejected with 4xx" is unreachable, and a
      traceback is exactly the configuration disclosure criterion 3 forbids;
    * it reads `params` out of a JSON-RPC envelope, which no ordinary webhook
      sender produces.

    So this is a `type="http"` route that answers with JSON. That is also the
    only type in 19.0 whose handler sees the **raw request body**, and an HMAC
    has to be checked over the exact bytes that were sent: re-serialising parsed
    JSON would make verification depend on key order and separators, and a
    sender that signed what it actually sent would fail.

    WHAT A CALLER CAN LEARN

    Nothing it did not already know. Every answer is one of a fixed set of
    `{"status": ...}` bodies, with no rule name, model, field, agent, id or
    exception text:

    * the signature is checked **before** the path is resolved, so an unknown
      key and a wrong signature are the same 401 — a caller cannot enumerate
      rules by watching which URLs answer differently;
    * a delivery for a rule that is archived, re-triggered or agentless is
      accepted (202) and recorded as a failed run for an administrator to read;
      the sender is not told that an internal rule refused it;
    * a genuinely malformed delivery (no event id, an oversized body) is a 400,
      which says only that the *request* was malformed;
    * a delivery that arrives while the same rule is already handling one is a
      429 with `Retry-After`, because that is the honest answer — it will work
      when the sender retries, and the alternative (letting both through) is
      either a lost event or a duplicated one.

    AUTH AND SESSION

    `auth="public"` because the caller is a machine with no Odoo session; the
    signature is the authentication. `csrf=False` is required for the same
    reason (there is no browser session to carry a token, and the HMAC binds the
    body far more tightly than a CSRF token would). `save_session=False` so
    answering a webhook never writes a session or a cookie: a hundred deliveries
    should leave no trace in `ir.sessions`.
    """

    #: How much of a body we accept at all, enforced by werkzeug before any
    #: parsing. A webhook payload is an event, not a document.
    MAX_BODY_BYTES = 256 * 1024

    @http.route(
        "/turnstone/webhook/<string:webhook_key>",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
        max_content_length=MAX_BODY_BYTES,
    )
    def webhook(self, webhook_key, **kwargs):
        try:
            # `get_data()` is the RAW body, which is what the sender signed. Not
            # `request.params`: by the time the http dispatcher has filled those
            # in, the bytes are parsed and re-encoded, and re-serialising JSON
            # changes key order and separators.
            raw = request.httprequest.get_data()
            result = self._handle_delivery(
                raw,
                webhook_key,
                signature=request.httprequest.headers.get(WEBHOOK_SIGNATURE_HEADER),
                timestamp=request.httprequest.headers.get(WEBHOOK_TIMESTAMP_HEADER),
                headers=request.httprequest.headers,
            )
        except WebhookRefused as refusal:
            _logger.info(
                "Turnstone webhook refused (%s %s) from %s",
                refusal.status, refusal.code, request.httprequest.remote_addr,
            )
            return self._reply(refusal.status, refusal.code)
        except Exception:  # noqa: BLE001 - an external caller sees nothing
            # A bug here must not become a 200 the sender treats as delivered,
            # nor a traceback in the response. It is logged (for us) and
            # answered with a bare 500, so the sender's retry behaviour is "try
            # again later" rather than "stop".
            _logger.exception("Turnstone webhook delivery failed unexpectedly")
            return self._reply(500, "error")
        return self._reply(*result)

    @staticmethod
    def _reply(status, code):
        """One JSON body, and nothing else.

        Fixed vocabulary: `status` is what the sender acts on, `code` is a
        machine-readable reason from a closed set. No ids, no names, no messages
        from this database — see the class docstring. `no-store` because a
        proxy caching one delivery's answer and replaying it to the next would
        turn "duplicate" into a lie.
        """
        return request.make_json_response(
            {"status": code},
            headers={
                "Cache-Control": "no-store",
                # 429 is the one answer that means "this will work in a moment"
                # rather than "this will never work", so it is the one answer
                # that says how long a moment is.
                **({"Retry-After": "1"} if status == 429 else {}),
            },
            status=status,
        )

    def _handle_delivery(self, raw, webhook_key, *, signature, timestamp, headers):
        """Verify, resolve, launch. Returns `(http_status, code)`.

        Split out of the endpoint so the failure paths are one `except` and the
        success paths read as the contract they are.
        """
        Automation = request.env["turnstone.automation"].sudo()

        # 0. Is this deployment able to authenticate anything at all? Checked
        #    explicitly rather than left to `_webhook_signature`, which raises a
        #    UserError: an unset secret is our misconfiguration, not the
        #    sender's fault, and it must not reach the catch-all as a 500 with a
        #    logged traceback on every delivery. The sender is told the same
        #    thing it is told for a wrong signature.
        if not Automation._webhook_secret():
            _logger.error(
                "Turnstone webhook received but webhook_secret is not set on this "
                "database, so nothing can be verified. Set the system parameter "
                "turnstone_integration.webhook_secret.",
            )
            raise WebhookRefused(401, "unauthorized")

        # 1. Authenticity, BEFORE the key is looked up. If this came after, an
        #    unauthenticated caller could tell a real key from a fake one by the
        #    difference in the answer, and enumerate rules. The signature does
        #    not need a rule: the secret is one deployment-wide value.
        Automation._webhook_check_signature(signature, timestamp, raw)

        # 2. The body. A JSON object, or a 400 — a payload that is not JSON is a
        #    sender bug, and the error must not quote it back.
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            raise WebhookRefused(400, "invalid_payload") from None
        if not isinstance(payload, dict):
            raise WebhookRefused(400, "invalid_payload")

        # 3. The rule. An unknown key is a 404 *after* authentication, which is
        #    the right thing to tell an authenticated caller: its URL is stale
        #    (rotated, or the rule was deleted). An unauthenticated one never
        #    reaches this line, so it cannot use this answer to probe keys.
        automation = Automation._find_by_webhook_key(webhook_key)
        if not automation:
            raise WebhookRefused(404, "unknown_endpoint")

        # 4. The event id. Required: it IS the replay defence, so a delivery
        #    without one cannot be accepted safely. Minting a random key here
        #    instead would make every retry a new run, which is the duplicate
        #    this route exists to prevent.
        event_id = Automation._webhook_event_id(headers, payload)

        # 5. Deliver. A duplicate is 409: a success for a re-delivery tells the
        #    sender its retry worked when nothing happened, and a sender that
        #    retries on success keeps retrying.
        run, replayed = automation._deliver_webhook_once(
            payload, event_id,
            dedupe_token=Automation._webhook_dedupe_token(payload),
        )
        if replayed:
            # `run` can be an empty recordset here: a caller that lost the insert
            # race cannot see the winning row (REPEATABLE READ), and the
            # constraint was the only evidence. So nothing here reads a field.
            _logger.info(
                "Turnstone webhook %s is a duplicate of run %s; nothing sent",
                event_id, run.id or "(not visible to this transaction)",
            )
            return 409, "duplicate_event"
        if run.state in ("failed", "skipped"):
            # The event was accepted and recorded; the launch did not land. The
            # sender is told 202 anyway: "failed" here can mean a permission or
            # a transport problem on our side, neither of which the sender can
            # fix, and telling it "retry" for a configuration error it must not
            # see would be worse than useless. The run is where the truth is.
            _logger.info(
                "Turnstone webhook %s recorded run %s in state %s",
                event_id, run.id, run.state,
            )
        return 202, "accepted"
