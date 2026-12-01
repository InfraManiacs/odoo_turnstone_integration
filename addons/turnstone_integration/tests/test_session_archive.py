"""Archiving a conversation puts it away, and nothing else happens.

WHY THIS FILE EXISTS

Archive is the cheapest affordance in the v3 brief — one Boolean field — and
the cheapest thing to get wrong in two directions at once, so the cases here
pin both halves of the claim (OTI-5867):

1. **the row leaves the chat sidebar**, with no controller change, because
   ``_session_list()`` reaches sessions through ``search()`` and Odoo adds
   ``active = True`` to every domain that does not mention the field itself;
2. **the conversation is still there** — the record, the transcript, the
   workstream on the server — and unarchive puts it back in the sidebar.

Both halves are asserted in the same test wherever possible. "The row is gone"
alone passes if the row was deleted, and "the record exists" alone passes if
archiving did nothing at all; only the pair says *archived*.

WHY ARCHIVE IS NOT CLOSE

`action_close` is semantic: it POSTs to Turnstone and closes the REMOTE
workstream, which stops the agent. Archive is local tidiness for a sidebar and
must not do that. A user who archives a chat that is still working has not
asked for the work to stop, and the failure would be silent — the transcript
would simply stop growing. `test_archiving_tells_the_server_nothing` is the
case for that, and it reads the mock's request log rather than Odoo's own
bookkeeping: "we did not send it" is a claim about what left the process.

THE FILTER IS THE ONLY WAY BACK

An archived row is offered nowhere in the chat client, so the Sessions list's
"Archived" filter is not a nicety — it is the undo. It has two ways to be
broken that a plausible implementation walks into, and each has its own case:

* the filter's domain must name ``active`` itself, or Odoo's implicit
  ``active = True`` is ANDed on top of ``active = False`` and the filter matches
  nothing at all (``test_the_archived_filter_finds_the_row``);
* the action must not default a second filter that ANDs with it. The action
  used to default ``search_default_open``, and "open" is ``state != 'closed'``,
  so a conversation that was **closed and then archived** — finishing the work,
  then tidying the row away, which is the ordinary order — would be matched by
  neither (``test_a_closed_conversation_can_still_be_found_and_restored``).

WHY HttpCase

The ticket's criteria are about what a person sees and can do: the sidebar, and
the Sessions screen. ``make_jsonrpc_request`` posts to the real dispatcher, so
``auth="user"``, ``_session()``'s ``check_access`` and the record rules run as
they do for the OWL client, and ``get_views``/``web_read`` ask the view the
question the web client asks, so the search view is exercised rather than its
XML merely having been parsed at install.

THE HALF THAT WAS STILL MISSING AFTER OTI-5867 (OTI-5892)

The model and the routes above were correct and the button was still dead,
because the two ends disagreed about the payload in two places at once:

1. ``_as_list_item()`` carried no ``active`` key, and the rail's enable
   condition is ``hasField(row, "active")`` — a **presence** test, not a
   truthiness test, because ``active: false`` is the state that must offer
   *Unarchive*. So the button rendered disabled with "needs server support"
   for every row, forever. ``test_the_row_carries_active`` is that case, and
   it asserts the key's presence on a row read through the route rather than
   on a hand-built dict.
2. ``session_archive()``/``session_unarchive()`` took only ``session_id``,
   while the rail posts ``{session_id, active: !row.active}``. Odoo drops an
   unknown kwarg with a log warning, so the call "succeeded" and the client
   could never unarchive. ``test_the_route_honours_the_requested_state`` is
   that case, and it drives the payload the rail really sends.

Both are pinned from the client's side too where it is cheap to do so
(``test_the_sheet_label_follows_the_rows_active_value``): a suite that only
asserted the server's shape would still pass if the rail stopped sending the
parameter it depends on.
"""

import os
from unittest.mock import patch

from lxml import etree

from odoo.modules.module import get_module_path
from odoo.tests import HttpCase, new_test_user, tagged

from .common import MOCK_BASE_URL, MOCK_TOKEN, MockTurnstone, _mock_only_urlopen

#: The two client files this suite pins a contract against. Read from the addon
#: by path (see `_read`) rather than copied in, so an assertion here fails when
#: the shipped file changes instead of when a duplicate does.
RAIL_TEMPLATE = "static/src/xml/turnstone_chat.xml"
RAIL_JS = "static/src/js/turnstone_rail.js"


def _read(relative_path):
    """Read a file from this addon, by its path inside it."""
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()

#: Distinct logins from every other suite in this module, so sharing a database
#: with them cannot hit a unique-constraint surprise.
ARCHIVE_OWNER = "archive-owner"
ARCHIVE_OTHER = "archive-other"
ARCHIVE_MANAGER = "archive-manager"
ARCHIVE_OUTSIDER = "archive-outsider"

#: Pinned workstream ids, so a fixture reads as the arrangement it is. Each case
#: gets its own id because ``setUp`` resets the mock, but the ids still name the
#: session's role in the case.
ARCHIVE_WS = "ws-archive-own"
KEPT_WS = "ws-archive-kept"
CLOSED_WS = "ws-archive-closed"
OTHER_WS = "ws-archive-other"
DRAFT_WS = "ws-archive-draft"

#: The session model and the two xmlids this file asks questions of. Read by
#: xmlid rather than by browsing, so a renamed view or action fails here instead
#: of being replaced by whatever view Odoo would generate.
SESSION_MODEL = "turnstone.session"
SEARCH_VIEW = "turnstone_integration.view_turnstone_session_search"
ACTION_VIEW = "turnstone_integration.action_turnstone_session"


@tagged("post_install", "-at_install")
class TestSessionArchive(HttpCase):
    """Archive puts the row away; the conversation stays; unarchive brings it back."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Before anything makes a request, so a mistake is caught by the fixture
        # rather than by a real server answering.
        cls.startClassPatcher(patch("urllib.request.urlopen", _mock_only_urlopen))

        cls.mock = MockTurnstone()
        health = cls.mock.health()
        if not health.get("mock"):
            raise AssertionError(
                "%s answered, but it does not identify as the mock Turnstone "
                "server (no `mock` marker). Refusing to run tests against it."
                % MOCK_BASE_URL
            )

        cls.owner = new_test_user(
            cls.env,
            login=ARCHIVE_OWNER,
            name="Archive Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        #: A second Turnstone User — someone with every right to be here, just
        #: not on this conversation. An outsider refused by `_require_user`
        #: would test a different thing and hide a rule-scoping bug behind it.
        cls.other = new_test_user(
            cls.env,
            login=ARCHIVE_OTHER,
            name="Archive Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.manager = new_test_user(
            cls.env,
            login=ARCHIVE_MANAGER,
            name="Archive Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.outsider = new_test_user(
            cls.env,
            login=ARCHIVE_OUTSIDER,
            name="Archive Outsider",
            groups="base.group_user",
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Mock Turnstone",
            "base_url": MOCK_BASE_URL,
            "api_token": MOCK_TOKEN,
            "is_default": True,
        })
        cls.agent = cls.env["turnstone.agent"].create({
            "name": "Mock Agent",
            "connection_id": cls.connection.id,
            "kind": "interactive",
        })

    def setUp(self):
        super().setUp()
        self.mock.reset()

    # -- acting as a user ---------------------------------------------------

    def login(self, user):
        """Sign in for real, so the request carries a session."""
        self.authenticate(user.login, user.login)

    def rpc(self, route, **params):
        """One JSON-RPC call, exactly as the OWL client makes it.

        The controller turns every ``UserError`` and ``AccessError`` into a
        payload carrying ``error`` rather than failing the request, so a case
        reads ``payload.get("error")`` instead of expecting an exception.
        """
        result = self.make_jsonrpc_request(route, params)
        # The request ran on its own cursor in another thread; drop what this
        # environment cached so an assertion cannot read a stale row.
        self.env.invalidate_all()
        return result

    def archive(self, session_id, active=None):
        """The rail's archive call, with the body it really sends.

        ``active`` is omitted when it is ``None`` so the two callers stay
        distinguishable: a case that passes ``False`` is asserting the
        *explicit* direction the rail sends (``active: !row.active``), while a
        case that passes nothing is asserting the route's own default, which is
        what the pre-OTI-5892 client relied on.
        """
        params = {"session_id": session_id}
        if active is not None:
            params["active"] = active
        return self.rpc("/turnstone/session/archive", **params)

    def unarchive(self, session_id, active=None):
        params = {"session_id": session_id}
        if active is not None:
            params["active"] = active
        return self.rpc("/turnstone/session/unarchive", **params)

    def bootstrap(self, current_session_id=None):
        return self.rpc("/turnstone/bootstrap", current_session_id=current_session_id)

    def open_session(self, session_id):
        """Open a conversation in the chat: `session/get` with sync on."""
        return self.rpc("/turnstone/session/get", session_id=session_id, sync=True)

    # -- arranging state ----------------------------------------------------

    def seed_remote(self, ws_id):
        """A workstream on the mock, so a session points at something real."""
        return self.mock.seed_transcript(
            ws_id, [{"role": "user", "content": "what changed this week?"}],
        )

    def make_session(self, ws_id=None, user=None, **vals):
        """A session owned by `user`, pointing at `ws_id` when it has one."""
        values = {
            "name": "Fixture session",
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": (user or self.owner).id,
        }
        if ws_id:
            values["ws_id"] = ws_id
        values.update(vals)
        # sudo: the fixture plants records for users other than the one it is
        # about, which is what "somebody else's session" means.
        return self.env["turnstone.session"].sudo().create(values)

    def stored(self, session_id):
        """The row, read past `active_test` — the point of the round trip."""
        return self.env["turnstone.session"].sudo().with_context(
            active_test=False,
        ).browse(session_id)

    @staticmethod
    def listed_ids(payload):
        return [row["id"] for row in payload.get("sessions") or []]

    def outbound(self):
        """What the addon itself sent to Turnstone, newest last.

        Excludes the fixture's own control-plane paths (``/v1/api/admin/mock/``):
        reading this log is itself a request the mock records, so an unfiltered
        count would grow by one for every time a case looked at it — and the
        measurements below are about the addon's behaviour, not the test's.
        ``test_common.py`` draws the same line.
        """
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].startswith("/v1/api/")
            and not row["path"].startswith("/v1/api/admin/mock/")
        ]

    def searched_ids(self, domain):
        """What the Sessions list would show for a domain, as its owner.

        ``with_user`` and no sudo: the list renders with the caller's rules, so
        an archived row another user owns must stay invisible here exactly as it
        does there.
        """
        return self.env["turnstone.session"].with_user(self.owner).search(domain).ids

    # -- AC 1: the field exists, and defaults to True ------------------------

    def test_a_new_conversation_is_active(self):
        """AC 1: `active` exists and a session starts in the sidebar.

        Defaulted rather than left False: the whole feature is opt-in per row,
        and a default of False would ship every conversation already archived.
        """
        session = self.make_session(None)
        self.assertTrue(self.stored(session.id).active)

    def test_the_field_is_the_active_name_odoo_recognises(self):
        """AC 1: Odoo's own `active` machinery, not a look-alike.

        `_active_name` is what `search()`'s implicit filter and
        `action_archive()`/`action_unarchive()` read. A Boolean called anything
        else would give none of the behaviour this ticket is built on, and the
        field would be a column nobody filters by.
        """
        self.assertEqual(self.env["turnstone.session"]._active_name, "active")

    # -- AC 2 + AC 3: the row leaves the sidebar, the record stays ----------

    def test_archiving_removes_the_row_and_keeps_the_conversation(self):
        """AC 2 and AC 3, in one case because either half alone is misleading.

        The row must leave the listing *and* the conversation must still exist
        with its transcript: "not listed" also describes a deleted row, and
        "still exists" also describes an archive that did nothing.
        """
        self.seed_remote(ARCHIVE_WS)
        session = self.make_session(ARCHIVE_WS, name="Long chat")
        self.login(self.owner)
        # The session has a transcript before anything archives it, so the
        # "kept" half below is about a conversation that really had content.
        self.assertEqual(len(self.open_session(session.id)["session"]["messages"]), 1)
        self.assertIn(session.id, self.listed_ids(self.bootstrap()))

        payload = self.archive(session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertNotIn(
            session.id, self.listed_ids(payload),
            "an archived conversation is still in the sidebar",
        )
        # And on the next bootstrap, not only in the answer to the archive
        # call itself: the sidebar is rebuilt from this route every poll.
        self.assertNotIn(
            session.id, self.listed_ids(self.bootstrap()),
            "the row came back on the next bootstrap",
        )

        kept = self.stored(session.id)
        self.assertTrue(kept.exists(), "archiving deleted the conversation")
        self.assertFalse(kept.active)
        self.assertEqual(
            kept.message_ids.mapped("sequence"),
            [0],
            "archiving touched the transcript",
        )
        self.assertEqual(kept.name, "Long chat", "archiving changed the title")

    def test_an_archived_conversation_can_still_be_opened_by_id(self):
        """AC 2: archived is not gone. The only route back is still a route.

        `_session()` browses and then `exists()`, both of which ignore
        `active_test` — the filter is on `search()` — so an archived row still
        opens. Asserted through the route a person would reach it by, because
        that is the claim: the conversation is readable, not merely present in a
        table.
        """
        self.seed_remote(KEPT_WS)
        session = self.make_session(KEPT_WS, name="Put away")
        self.login(self.owner)
        self.archive(session.id)

        payload = self.open_session(session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["session"]["name"], "Put away")
        self.assertEqual(
            len(payload["session"]["messages"]), 1,
            "the transcript of an archived conversation is not readable",
        )

    def test_unarchive_restores_the_row_and_its_history(self):
        """AC 2: the undo works, and it restores rather than re-creates.

        The same id comes back with the same message count, which is what
        distinguishes "restored" from "a new row that looks like the old one".
        """
        self.seed_remote(ARCHIVE_WS)
        session = self.make_session(ARCHIVE_WS, name="Back soon")
        self.login(self.owner)
        self.open_session(session.id)  # pull the transcript in first
        self.archive(session.id)
        self.assertNotIn(session.id, self.listed_ids(self.bootstrap()))

        payload = self.unarchive(session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["session"]["id"], session.id)
        self.assertTrue(self.stored(session.id).active)
        self.assertIn(
            session.id, self.listed_ids(payload),
            "the restored conversation is not back in the sidebar",
        )
        self.assertIn(session.id, self.listed_ids(self.bootstrap()))
        restored = self.open_session(session.id)
        self.assertNotIn("error", restored, restored.get("error"))
        self.assertEqual(
            len(restored["session"]["messages"]), 1,
            "the transcript did not survive the round trip",
        )

    def test_archiving_twice_is_a_no_op_that_is_not_logged_twice(self):
        """The route is safe to repeat, and the trail says what actually happened.

        The web client can call this on a selection that already contains an
        archived row — a stale page is enough — and a trail with two "archived"
        entries for one act is a trail nobody can use to answer "who put this
        away". `action_archive()` itself is idempotent; the audit rows are what
        needs the guard.
        """
        session = self.make_session(None, name="Twice")
        self.login(self.owner)

        self.archive(session.id)
        second = self.archive(session.id)

        self.assertNotIn("error", second, second.get("error"))
        entries = self.env["turnstone.audit.log"].sudo().search([
            ("session_id", "=", session.id),
            ("action", "=", "session_archive"),
        ])
        self.assertEqual(len(entries), 1, "one act, one audit row")

    # -- the archive/close distinction -------------------------------------

    def test_archiving_tells_the_server_nothing(self):
        """Archive is local. Close is the semantic one, and this is not it.

        Read from the mock's request log — what actually left the process —
        rather than from Odoo's own bookkeeping, because the claim is "no
        request was made". A pending approval and a running turn survive an
        archive; closing the remote workstream kills both, which is exactly the
        thing a user did not ask for when they tidied a row away.
        """
        self.seed_remote(ARCHIVE_WS)
        session = self.make_session(ARCHIVE_WS)
        self.login(self.owner)
        self.open_session(session.id)  # the sync that an unarchive-less test needs
        before = len(self.outbound())

        self.archive(session.id)

        after = self.outbound()
        self.assertEqual(
            len(after), before,
            "archiving made a request to Turnstone: %r"
            % [r.get("path") for r in after[before:]],
        )
        # The remote workstream is untouched — closing it is `action_close`'s
        # job, and this conversation is still open on the server.
        self.assertNotEqual(self.stored(session.id).state, "closed")

    def test_close_is_still_the_semantic_call(self):
        """The paired case, so "no request" cannot pass vacuously.

        If the mock's request log had simply stopped recording, the case above
        would pass against any implementation at all. Close is the call that
        does reach the server, so it is the control: it must appear in the log,
        and it must not archive the row.
        """
        self.seed_remote(CLOSED_WS)
        session = self.make_session(CLOSED_WS)
        self.login(self.owner)
        self.open_session(session.id)
        before = len(self.outbound())

        payload = self.rpc("/turnstone/session/close", session_id=session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        after = self.outbound()
        self.assertEqual(
            len(after), before + 1,
            "closing made %d requests, expected exactly the remote close"
            % (len(after) - before),
        )
        self.assertTrue(after[-1]["path"].endswith("/close"), after[-1]["path"])
        # Still in the sidebar (closed rows are listed, OTI-5742), and not
        # archived: the two acts are separate, and this is what says so.
        kept = self.stored(session.id)
        self.assertEqual(kept.state, "closed")
        self.assertTrue(kept.active, "closing a session archived it")
        self.assertIn(session.id, self.listed_ids(payload))

    # -- AC 2: the Sessions filter is the way back -------------------------

    def test_the_archived_filter_finds_the_row(self):
        """AC 2: the one way back is a filter that actually matches.

        The domain arrives from the *declared search view*, not from this file:
        a filter that names something else, or one whose domain omits `active`
        (so Odoo's implicit `active = True` is ANDed on top and the filter
        matches nothing), fails here. That is the whole reason the assertion
        reads the view rather than restating the domain.
        """
        archived = self.make_session(None, name="Archived one")
        live = self.make_session(None, name="Live one")
        self.login(self.owner)
        self.archive(archived.id)

        domain = self._filter_domain("archived")
        self.assertEqual(
            self.searched_ids(domain), [archived.id],
            "the Archived filter does not find the archived conversation",
        )
        # The control: the same search without the filter finds the other row
        # and not this one, so the filter is doing the work rather than the
        # listing happening to be empty.
        self.assertIn(live.id, self.searched_ids([]))
        self.assertNotIn(archived.id, self.searched_ids([]))

    def test_an_archived_row_is_still_searchable_inside_the_filter(self):
        """AC 2: the list can name it, which a bare id in a table cannot.

        ``web_read`` is what the list view does to the rows it is given. Asking
        it for the fields the list declares is the check that an archived row is
        renderable, not merely matched.
        """
        session = self.make_session(None, name="Findable")
        self.login(self.owner)
        self.archive(session.id)

        ids = self.searched_ids(self._filter_domain("archived"))
        self.assertEqual(ids, [session.id])
        rows = self.env["turnstone.session"].with_user(self.owner).browse(ids).web_read(
            {"name": {}, "state": {}, "active": {}},
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Findable")
        self.assertFalse(rows[0]["active"])

    def test_a_closed_conversation_can_still_be_found_and_restored(self):
        """AC 2, for the order a user actually does it: finish, then tidy.

        The action used to default ``search_default_open``, and search filters
        AND together — so a row that is **closed and archived** was matched by
        neither the default "Open" filter nor the "Archived" filter, and the
        only way back had a hole in it for exactly the rows most likely to be
        put away. This asserts the action's own context carries no such default.
        """
        self.seed_remote(CLOSED_WS)
        session = self.make_session(CLOSED_WS, name="Done and tidied")
        self.login(self.owner)
        self.rpc("/turnstone/session/close", session_id=session.id)
        self.archive(session.id)

        action = self.env.ref(ACTION_VIEW).sudo()
        # sudo to READ the action: `ir.actions.act_window` is not readable by an
        # ordinary internal user, and the claim is about the context value the
        # action carries, not about who may see the action record.
        defaults = action.context or {}
        self.assertNotIn(
            "search_default_open", defaults,
            "the action defaults the Open filter, which would hide an archived "
            "closed conversation behind an AND with the Archived filter",
        )
        self.assertEqual(
            self.searched_ids(self._filter_domain("archived")), [session.id],
            "a closed-then-archived conversation cannot be found",
        )

        payload = self.unarchive(session.id)
        self.assertNotIn("error", payload, payload.get("error"))
        self.assertIn(session.id, self.listed_ids(payload))

    def _filter_domain(self, name):
        """The domain a declared search filter really uses, with `uid` resolved.

        Parsed from the view the Sessions menu opens, by its xmlid, so a filter
        that was renamed, re-scoped or quietly turned into a group-by fails here
        rather than being replaced by an assumption this file made.
        """
        view = self.env.ref(SEARCH_VIEW).sudo()
        self.assertEqual(view.model, SESSION_MODEL)
        arch = etree.fromstring(view.arch)
        for node in arch.iter("filter"):
            if node.get("name") == name:
                raw = node.get("domain")
                self.assertTrue(raw, "filter %r declares no domain" % name)
                return eval(raw, {}, {"uid": self.owner.id})  # noqa: S307 - view XML, not input
        raise AssertionError(
            "the Sessions search view declares no %r filter" % name
        )

    # -- no widening -------------------------------------------------------

    def test_another_user_cannot_archive_someone_elses_conversation(self):
        """The existing access check, unchanged for this feature.

        Archive rides on `_session()` + `check_access("write")`, so
        `rule_session_own` refuses another user exactly as it does for rename.
        The negative assertion alone would also pass if the call had failed for
        an unrelated reason, so the row is checked afterwards: unchanged, and
        still in its owner's sidebar.
        """
        session = self.make_session(OTHER_WS, name="Owner's chat")
        self.login(self.other)

        payload = self.archive(session.id)

        self.assertIn("error", payload, "another user archived someone's chat")
        self.assertTrue(self.stored(session.id).active)

        self.login(self.owner)
        self.assertIn(session.id, self.listed_ids(self.bootstrap()))

    def test_a_user_without_the_turnstone_group_cannot_archive(self):
        """No widening: the route sits behind the same group as the rest."""
        session = self.make_session(OTHER_WS)
        self.login(self.outsider)

        payload = self.archive(session.id)

        self.assertIn("error", payload, "an outsider without the group archived a session")
        self.assertTrue(self.stored(session.id).active)

    def test_a_manager_may_archive_any_conversation(self):
        """The pre-existing rule, unchanged: managers write every session.

        Here so "another user cannot archive" cannot be satisfied by tightening
        access past what `rule_session_manager` already grants — the ticket says
        no widening and no narrowing.
        """
        session = self.make_session(OTHER_WS, name="Owner's chat")
        self.login(self.manager)

        payload = self.archive(session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertFalse(self.stored(session.id).active)

    # -- the sync must not undo it -----------------------------------------

    def test_an_archive_survives_a_sync_poll(self):
        """The archive is not reverted by the next thing that touches the row.

        `active` is local: nothing in `_detail_vals()` or any sync path writes
        it. But a sync poll is the obvious way to break that by accident — one
        `write(vals)` that rebuilt its values from a detail response would
        restore the row on a timer, and the user's tidying would undo itself a
        few seconds later.

        **A real sync, not `sync=False`**: `_detail_vals()` only runs on the
        syncing path, so a no-sync read cannot observe the bug this case
        exists for — it would pass against a `_detail_vals()` that wrote
        `active = True` on every poll. The route is called with sync on, which
        is what the client does and what reaches `sync_from_server()` →
        `_detail_vals()` → `write()`.

        Three polls, because a fix that special-cased the first one would pass
        a single-poll assertion. Each poll also re-checks the sidebar, so a
        pass here means "still archived" and not merely "still false in a
        cache".
        """
        self.seed_remote(ARCHIVE_WS)
        session = self.make_session(ARCHIVE_WS, name="Still away")
        self.login(self.owner)
        self.archive(session.id)

        for poll in range(3):
            # `_session()` finds an archived row (browse, not search), which is
            # what makes this a sync of an archived session rather than a
            # refusal — and a sync is the only path that could undo it.
            payload = self.rpc("/turnstone/session/get", session_id=session.id, sync=True)

            self.assertNotIn("error", payload, payload.get("error"))
            self.assertFalse(
                self.stored(session.id).active,
                "poll %d brought the archived conversation back" % (poll + 1),
            )
            self.assertNotIn(
                session.id, self.listed_ids(self.bootstrap()),
                "poll %d put the archived row back in the sidebar" % (poll + 1),
            )

    def test_archiving_does_not_touch_what_the_sync_owns(self):
        """Archive writes `active` and nothing else — the mirror stays a mirror.

        The fields a sync owns (`state`, the counters, the activity line) are
        Turnstone's to state. An archive that quietly reset one of them would
        be a second writer of the mirror, and the header of an archived
        conversation would drift from the server's answer.
        """
        self.seed_remote(ARCHIVE_WS)
        session = self.make_session(ARCHIVE_WS, name="Still away")
        self.login(self.owner)
        # Sync first, so the fields have real server-derived values to compare.
        self.open_session(session.id)
        before = self.stored(session.id)
        state, ws_id = before.state, before.ws_id

        self.archive(session.id)

        after = self.stored(session.id)
        self.assertEqual(after.state, state, "archiving changed the session state")
        self.assertEqual(after.ws_id, ws_id, "archiving changed the workstream")
        self.assertEqual(after.name, "Still away", "archiving changed the title")

    # -- adoption does not make a second mirror ---------------------------

    def test_adopting_an_archived_workstream_restores_its_row(self):
        """Archiving must not turn one workstream into two Odoo records.

        `adopt()` looks for an existing row by `ws_id` + connection. With the
        implicit `active = True` in place that search skips an archived row, so
        a user who put a conversation away and later attached to the same
        workstream (a scheduled run, a job started elsewhere) would get a second
        mirror of one conversation. It is the row they already have, brought
        back — and no duplicate.

        A manager does the adopting, because `_check_may_adopt()` refuses an
        ordinary user who does not already own a subagent of the workstream — a
        separate guard this case is not about. The row it must find is still an
        archived one, which is the whole point.
        """
        self.seed_remote(DRAFT_WS)
        archived = self.make_session(DRAFT_WS, user=self.manager, name="Put away")
        self.login(self.manager)
        self.archive(archived.id)

        payload = self.rpc(
            "/turnstone/session/adopt",
            connection_id=self.connection.id,
            ws_id=DRAFT_WS,
        )

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(
            payload["session"]["id"], archived.id,
            "adopting an archived workstream created a second mirror",
        )
        matching = self.env["turnstone.session"].sudo().with_context(
            active_test=False,
        ).search([("ws_id", "=", DRAFT_WS)])
        self.assertEqual(len(matching), 1, "one workstream, two Odoo records")
        self.assertTrue(matching.active, "adopting did not restore the row")
        self.assertIn(archived.id, self.listed_ids(self.bootstrap()))
    # -- the payload contract the rail's button depends on (OTI-5892) ------

    def test_the_row_carries_active(self):
        """AC 1: every sidebar row says whether it is archived.

        The rail's enable condition is ``hasField(row, "active")`` — presence,
        not truthiness — so a row that merely *is* active without carrying the
        key leaves the button disabled with "needs server support" forever.
        That is exactly what shipped after OTI-5867 merged, and no other test
        noticed because every other test asked about the field on the record
        rather than in the payload.

        Read through ``/turnstone/bootstrap``, the route the sidebar is drawn
        from, and asserted with ``assertIs`` so a value that is merely truthy
        (the string ``"True"``, a count) fails: the client compares
        ``row.active === false`` to pick its label.
        """
        session = self.make_session(None, name="Listed")
        self.login(self.owner)

        payload = self.bootstrap()

        self.assertNotIn("error", payload, payload.get("error"))
        rows = {row["id"]: row for row in payload["sessions"]}
        self.assertIn(session.id, rows)
        self.assertIn(
            "active", rows[session.id],
            "the row carries no `active`, so the rail disables Archive forever",
        )
        self.assertIs(rows[session.id]["active"], True)

    def test_the_conversation_payload_carries_active(self):
        """AC 1 for `_as_dict()`: the open conversation says it too.

        ``sheetRow`` falls back to the open conversation when the row is not in
        the sidebar — which is the state an archived conversation is in when it
        is opened by id from Sessions › Archived. Without the key that sheet
        draws "Archive" over an already-archived row, and its one button is the
        way back that cannot work.

        Asserted on an archived session, because that is the case where the
        answer is ``False`` and a key that only ever appears when it is true
        would pass an active-only assertion.
        """
        session = self.make_session(None, name="Opened by id")
        self.login(self.owner)
        self.archive(session.id)

        payload = self.open_session(session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertIn("active", payload["session"])
        self.assertIs(payload["session"]["active"], False)

    def test_the_route_honours_the_requested_state(self):
        """AC 3: the payload the rail sends is the payload the route accepts.

        ``archiveRow()`` posts ``{session_id, active: !row.active}`` to
        ``/turnstone/session/archive`` — one button, one route, both directions.
        Before OTI-5892 the route took only ``session_id``, so Odoo dropped the
        extra kwarg with a warning: the archive half appeared to work and the
        unarchive half silently re-archived, leaving no way back.

        The assertions are the round trip through that one route, because the
        claim is that a *single* spelling serves both directions: archived
        (row leaves the listing), then restored (row is back), then archived
        again — the last one so a route that only ever unarchives once cannot
        pass.
        """
        self.seed_remote(ARCHIVE_WS)
        session = self.make_session(ARCHIVE_WS, name="Round trip")
        self.login(self.owner)
        self.assertIn(session.id, self.listed_ids(self.bootstrap()))

        archived = self.archive(session.id, active=False)

        self.assertNotIn("error", archived, archived.get("error"))
        self.assertFalse(self.stored(session.id).active)
        self.assertNotIn(
            session.id, self.listed_ids(archived),
            "active=False did not put the row away",
        )
        self.assertNotIn(
            "session", archived,
            "an archived row still answered with its dict",
        )

        restored = self.archive(session.id, active=True)

        self.assertNotIn("error", restored, restored.get("error"))
        self.assertTrue(
            self.stored(session.id).active,
            "active=True did not bring the row back — the route ignored the parameter",
        )
        self.assertIn(
            session.id, self.listed_ids(restored),
            "the restored conversation is not back in the sidebar",
        )
        # The header of the conversation the caller is standing on is drawn
        # from this payload, so it must be there when the row is listed.
        self.assertEqual(restored["session"]["id"], session.id)
        self.assertIs(restored["session"]["active"], True)

        again = self.archive(session.id, active=False)

        self.assertNotIn("error", again, again.get("error"))
        self.assertFalse(self.stored(session.id).active)
        self.assertNotIn(session.id, self.listed_ids(again))

    def test_omitting_active_keeps_the_routes_own_direction(self):
        """The parameter is optional, and each route keeps its own default.

        A client that predates the parameter (or a curl call) must keep getting
        the behaviour the route's name promises: ``/archive`` archives and
        ``/unarchive`` restores. Without this, the cheap implementation —
        ``active=False`` as the only reading — would make the second route a
        no-op, which is a regression on a route that already worked.
        """
        session = self.make_session(None, name="Defaults")
        self.login(self.owner)

        self.assertNotIn("error", self.archive(session.id))
        self.assertFalse(self.stored(session.id).active)

        payload = self.unarchive(session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertTrue(self.stored(session.id).active)
        self.assertIn(session.id, self.listed_ids(payload))

    def test_unarchive_honours_the_requested_state(self):
        """The other route takes the same parameter, with the same meaning.

        Two routes with one spelling between them: ``active`` is "the state I
        want", never "the action I am taking". A client that has the row's
        current value cannot get the direction wrong by picking a route from a
        stale copy of it.
        """
        session = self.make_session(None, name="Either direction")
        self.login(self.owner)

        payload = self.unarchive(session.id, active=False)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertFalse(
            self.stored(session.id).active,
            "active=False on /unarchive did not archive the row",
        )
        self.assertNotIn(session.id, self.listed_ids(payload))

    def test_the_route_logs_one_row_per_real_change(self):
        """The audit trail survives the round trip, in both directions.

        ``action_archive()``/``action_unarchive()`` log only the records that
        actually changed, and the two routes must keep calling the right one for
        that to hold: a route that always archived would log nothing on an
        unarchive, and a trail with a missing entry cannot answer "who brought
        this back".
        """
        session = self.make_session(None, name="Trail")
        self.login(self.owner)

        self.archive(session.id, active=False)
        self.archive(session.id, active=False)  # a repeat changes nothing
        self.archive(session.id, active=True)
        self.archive(session.id, active=True)  # and neither does this one

        logs = self.env["turnstone.audit.log"].sudo().search([
            ("session_id", "=", session.id),
            ("action", "in", ("session_archive", "session_unarchive")),
        ], order="id")
        self.assertEqual(
            logs.mapped("action"),
            ["session_archive", "session_unarchive"],
            "one act per real change, in the order they happened",
        )

    def test_another_user_cannot_unarchive_someone_elses_conversation(self):
        """The new direction is behind the same rule as the old one.

        ``active=True`` reaches ``action_unarchive()``, which is a different
        model method than the one OTI-5867's access test exercised. Nothing
        about it is sudo'd either, so ``rule_session_own`` refuses it — but that
        is a claim to check, not to assume, because a route that resolved the
        record through sudo() would pass every positive case in this file.
        """
        session = self.make_session(OTHER_WS, name="Owner's chat")
        self.login(self.owner)
        self.archive(session.id, active=False)
        self.assertFalse(self.stored(session.id).active)

        self.login(self.other)
        payload = self.archive(session.id, active=True)

        self.assertIn("error", payload, "another user restored someone's chat")
        self.assertFalse(
            self.stored(session.id).active,
            "a refused unarchive changed the row anyway",
        )

    def test_the_rail_sends_the_parameter_the_route_accepts(self):
        """AC 3 from the client's side: one spelling, and this is it.

        The server half is pinned above; this is the half that would rot
        silently. If the rail ever posts a bare ``session_id`` again, the route
        still defaults to archiving and every server-side case here stays
        green — the button would simply never unarchive. So the shipped JS is
        read and the payload is asserted to carry ``active``.
        """
        source = _read(RAIL_JS)
        self.assertIn(
            'archive: "/turnstone/session/archive"', source,
            "the sheet's archive route changed; the payload below pins its contract",
        )
        self.assertIn(
            'this.railAction("archive", { session_id: row.id, active: !active })',
            source,
            "the rail no longer sends `active`, so the row can only ever be archived",
        )

    def test_the_sheet_label_follows_the_rows_active_value(self):
        """AC 4: the label is driven by the row's own value, not by its presence.

        ``active === false`` is what makes the button say "Unarchive": the
        enabled state and the label have to read the same value the same way, or
        the button offers the wrong direction. Read from the shipped template,
        because this is a claim about what is drawn.
        """
        template = _read(RAIL_TEMPLATE)
        self.assertIn(
            "this.sheetRow.active === false", template,
            "the sheet's archive label does not read the row's `active` value",
        )
        self.assertIn("Unarchive", template)
        self.assertIn("Archive", template)
