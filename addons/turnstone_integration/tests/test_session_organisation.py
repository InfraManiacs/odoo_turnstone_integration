"""The star, the pin and the folder belong to the person looking at the list.

WHY THESE CASES EXIST

OTI-5870 put `favourite`, `pinned` and `last_opened_at` in a table of their own,
keyed by **(session, user)**; OTI-5871 added `group_id` (folders) to the same
row. This ticket is the one that lets a client *reach* that state, and there are
three ways it can go wrong, each of which fails quietly and looks like a
rendering bug:

1. **the routes write the wrong row** — a toggle that resolves a preference by
   session alone writes whoever-it-finds, and the owner's star moves when a
   manager clicks theirs;
2. **the sidebar reads the wrong row** — `rule_preference_manager` widens
   *reading* to every preference, so a search scoped only by record rules hands
   a manager the **owner's** star for a chat the manager is merely looking at.
   The rail then draws somebody else's folder, and the next click edits it. The
   `user_id = caller` term in `_own_by_session()` is the fix, and it is not
   redundant with the rules — that is the whole point of this file;
3. **the page costs a query per row** — the sidebar is polled every couple of
   seconds, so a 60-row page answered by 60 lookups is a slow list that nobody
   attributes to this feature.

WHO THE TWO USERS ARE, AND WHY

The pair that can both open one session is its **owner and a manager**, not two
ordinary users: `rule_session_own` means a session is readable by its owner only.
So "the manager sees their own empty state on somebody else's chat" — the case
this ticket is really about — is arranged with the fixture's ordinary Turnstone
User as owner and the fixture's Turnstone Administrator as the manager looking in.
A third, ordinary user is used for the "somebody else's folder" refusal, because
that is a different question (a folder is not a session).

WHY HttpCase FOR THE ROUTES

"a client can star a chat" is a claim about what the *route* does: `auth="user"`,
`_session()`'s browse + `check_access`, the `upsert_for()` create-race and the
record rules all have to run as they do for the OWL client. `make_jsonrpc_request`
posts to the real dispatcher, so the cases cannot pass on an environment a test
built by hand. The N+1 case is the exception and is a `TransactionCase`: it is a
statement about how many queries `_list_payload()` issues, which is only visible
in-process.
"""

from unittest.mock import patch

from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged

from .common import MOCK_BASE_URL, MOCK_TOKEN, MockTurnstone, _mock_only_urlopen

#: Distinct logins from every other suite in this module, so sharing a database
#: with them cannot hit a unique-constraint surprise.
ORG_OWNER = "org-owner"
ORG_OTHER = "org-other"
ORG_MANAGER = "org-manager"
ORG_OUTSIDER = "org-outsider"

PREFERENCE = "turnstone.session.preference"
GROUP = "turnstone.session.group"

#: The folder the owner makes, and (separately) the one the other user makes.
FOLDER = "Kafka war room"
OTHER_FOLDER = "Invoice disputes"


class OrganisationFixture(HttpCase):
    """Owner, other user, manager, outsider, one connection and one agent.

    Kept as its own base so the two route classes share exactly one arrangement
    of users and servers; a second copy of it is where "passes alone, fails in
    the suite" starts.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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
            login=ORG_OWNER,
            name="Organisation Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        #: A second ordinary Turnstone User — someone with every right to be
        #: here, whose folders must still not be offered to anyone else.
        cls.other = new_test_user(
            cls.env,
            login=ORG_OTHER,
            name="Organisation Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        #: A Turnstone Administrator: may read every session and every
        #: preference, and may write only their own.
        cls.manager = new_test_user(
            cls.env,
            login=ORG_MANAGER,
            name="Organisation Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.outsider = new_test_user(
            cls.env,
            login=ORG_OUTSIDER,
            name="Organisation Outsider",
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

        The controller turns every `UserError` and `AccessError` into a payload
        carrying `error` rather than failing the request, so a case reads
        `payload.get("error")` instead of expecting an exception.
        """
        result = self.make_jsonrpc_request(route, params)
        # The request ran on its own cursor in another thread; drop what this
        # environment cached so an assertion cannot read a stale row.
        self.env.invalidate_all()
        return result

    # -- arranging state -----------------------------------------------------

    def make_session(self, user=None, name="Fixture session"):
        """A session owned by `user` (default: the ordinary owner)."""
        return self.env["turnstone.session"].sudo().create({
            "name": name,
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": (user or self.owner).id,
        })

    def starred(self, user, session):
        """This user's stored preference row for `session` (superuser: it must
        be found whether or not the caller could have seen it)."""
        return self.env[PREFERENCE].sudo().search([
            ("session_id", "=", session.id),
            ("user_id", "=", user.id),
        ])

    def row_for(self, payload, session):
        """The sidebar row for `session` in a payload, or None.

        `assertIsNotNone` rather than a bare `[...][0]`: a row that is missing
        from the list is a different failure from a row that is wrong, and the
        message should say which.
        """
        rows = [row for row in payload.get("sessions") or [] if row["id"] == session.id]
        self.assertTrue(rows, "the sidebar payload does not carry session %s" % session.id)
        return rows[0]

    def stored_group(self, name, user):
        return self.env[GROUP].sudo().search([
            ("name", "=", name), ("user_id", "=", user.id),
        ])


@tagged("post_install", "-at_install")
class TestOrganisationRoutes(OrganisationFixture):
    """AC 1 and AC 2: the five routes exist and act on the caller's own row."""

    # -- favourite -----------------------------------------------------------

    def test_the_owner_stars_a_chat_through_the_route(self):
        """The route exists, works for the caller, and answers with the new state.

        Both halves are asserted: the stored row (so the write really happened)
        and the sidebar row (so the rail can redraw without a second call).
        """
        session = self.make_session()
        self.login(self.owner)

        payload = self.rpc("/turnstone/session/favourite", session_id=session.id, favourite=True)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertTrue(payload["preference"]["favourite"])
        self.assertEqual(payload["preference"]["session_id"], session.id)
        self.assertTrue(self.starred(self.owner, session).favourite)
        self.assertTrue(self.row_for(payload, session)["favourite"])

    def test_a_star_with_no_value_flips_it(self):
        """One ★ control sends no target state, so "flip it" has to work.

        Asserted both ways round, because a route that always wrote `True` would
        pass the first half of this and leave the star impossible to remove.
        """
        session = self.make_session()
        self.login(self.owner)

        first = self.rpc("/turnstone/session/favourite", session_id=session.id)
        second = self.rpc("/turnstone/session/favourite", session_id=session.id)

        self.assertTrue(first["preference"]["favourite"])
        self.assertFalse(second["preference"]["favourite"], "the star could not be removed")
        self.assertFalse(self.starred(self.owner, session).favourite)

    def test_starring_is_not_opening(self):
        """A star must not stamp `last_opened_at`, or recents reorders itself.

        `upsert_for(opened=False)` is what says so; a route that called it with
        the default would put every chat a user starred at the top of "where was
        I", which is a different list with a different meaning.
        """
        session = self.make_session()
        self.login(self.owner)

        self.rpc("/turnstone/session/favourite", session_id=session.id, favourite=True)

        self.assertFalse(self.starred(self.owner, session).last_opened_at)

    # -- pin -----------------------------------------------------------------

    def test_the_owner_pins_a_chat_and_can_unpin_it(self):
        session = self.make_session()
        self.login(self.owner)

        pinned = self.rpc("/turnstone/session/pin", session_id=session.id, pinned=True)
        unpinned = self.rpc("/turnstone/session/pin", session_id=session.id, pinned=False)

        self.assertTrue(pinned["preference"]["pinned"], pinned.get("error"))
        self.assertFalse(unpinned["preference"]["pinned"], unpinned.get("error"))
        self.assertFalse(self.starred(self.owner, session).pinned)

    def test_pinning_another_chat_leaves_the_last_one_pinned(self):
        """A pin is per chat, so a second pin is not a move."""
        first = self.make_session(name="First")
        second = self.make_session(name="Second")
        self.login(self.owner)

        self.rpc("/turnstone/session/pin", session_id=first.id, pinned=True)
        self.rpc("/turnstone/session/pin", session_id=second.id, pinned=True)

        self.assertTrue(self.starred(self.owner, first).pinned)
        self.assertTrue(self.starred(self.owner, second).pinned)

    # -- groups --------------------------------------------------------------

    def test_creating_a_group_makes_one_of_the_callers_own(self):
        self.login(self.owner)

        payload = self.rpc("/turnstone/session/groups", name=FOLDER)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["group"]["name"], FOLDER)
        group = self.stored_group(FOLDER, self.owner)
        self.assertEqual(len(group), 1, "the folder was not created for its creator")
        self.assertEqual(payload["groups"], [{"id": group.id, "name": FOLDER, "sequence": 10}])

    def test_listing_groups_answers_with_the_callers_own(self):
        """Two people may each have a folder of the same name; the list is mine."""
        self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        self.env[GROUP].sudo().create({"name": OTHER_FOLDER, "user_id": self.other.id})
        self.login(self.owner)

        payload = self.rpc("/turnstone/session/groups")

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual([g["name"] for g in payload["groups"]], [FOLDER])
        self.assertIsNone(payload["group"], "listing must not create one")

    def test_bootstrap_carries_the_callers_groups(self):
        """The rail draws its sections on first paint, before the sheet opens."""
        self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        self.env[GROUP].sudo().create({"name": OTHER_FOLDER, "user_id": self.other.id})
        self.login(self.owner)

        payload = self.rpc("/turnstone/bootstrap")

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual([g["name"] for g in payload["groups"]], [FOLDER])

    def test_a_blank_group_name_is_refused(self):
        """Empty is not a folder name; refusing beats a folder nobody can find."""
        self.login(self.owner)

        payload = self.rpc("/turnstone/session/groups", name="   ")

        self.assertIn("error", payload)
        self.assertFalse(self.env[GROUP].sudo().search([("user_id", "=", self.owner.id)]))

    def test_filing_a_chat_into_a_group(self):
        """The row carries the folder *and* its name, which is what the rail draws."""
        session = self.make_session()
        self.login(self.owner)
        group_id = self.rpc("/turnstone/session/groups", name=FOLDER)["group"]["id"]

        payload = self.rpc("/turnstone/session/group", session_id=session.id, group_id=group_id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["preference"]["group_id"], group_id)
        self.assertEqual(payload["preference"]["group_name"], FOLDER)
        row = self.row_for(payload, session)
        self.assertEqual(row["group_id"], group_id)
        self.assertEqual(row["group_name"], FOLDER)
        self.assertEqual(self.starred(self.owner, session).group_id.id, group_id)

    def test_taking_a_chat_out_of_its_group(self):
        """No folder is the normal state, so it has to be reachable."""
        session = self.make_session()
        self.login(self.owner)
        group_id = self.rpc("/turnstone/session/groups", name=FOLDER)["group"]["id"]
        self.rpc("/turnstone/session/group", session_id=session.id, group_id=group_id)

        payload = self.rpc("/turnstone/session/group", session_id=session.id, group_id=None)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertIsNone(payload["preference"]["group_id"])
        self.assertIsNone(payload["preference"]["group_name"])
        self.assertFalse(self.starred(self.owner, session).group_id)

    def test_filing_into_somebody_elses_group_is_refused(self):
        """The one handle the record rules do not close on their own.

        `rule_group_own` scopes a *search*, so the picker never offers another
        person's folder — but the `group_id` a preference stores is a write, not
        a search. The refusal is `_check_group_owned()`'s, and the assertion is
        that the chat was not filed (a message alone would not prove it).
        """
        foreign = self.env[GROUP].sudo().create({
            "name": OTHER_FOLDER, "user_id": self.other.id,
        })
        session = self.make_session()
        self.login(self.owner)

        payload = self.rpc("/turnstone/session/group", session_id=session.id, group_id=foreign.id)

        self.assertIn("error", payload, "a chat was filed into somebody else's folder")
        preference = self.starred(self.owner, session)
        self.assertFalse(
            preference and preference.group_id,
            "the refusal must not have left the chat inside the foreign folder",
        )

    # -- the refusals --------------------------------------------------------

    def test_an_outsider_cannot_organise_anything(self):
        """No Turnstone group, no routes: the first check is still `_require_user`."""
        session = self.make_session()
        self.login(self.outsider)

        for route, params in (
            ("/turnstone/session/favourite", {"session_id": session.id, "favourite": True}),
            ("/turnstone/session/pin", {"session_id": session.id, "pinned": True}),
            ("/turnstone/session/group", {"session_id": session.id, "group_id": None}),
            ("/turnstone/session/groups", {"name": FOLDER}),
            ("/turnstone/session/groups", {}),
        ):
            with self.subTest(route=route):
                self.assertIn("error", self.rpc(route, **params), "%s answered an outsider" % route)

        self.assertFalse(self.env[PREFERENCE].sudo().search([("user_id", "=", self.outsider.id)]))
        self.assertFalse(self.env[GROUP].sudo().search([("user_id", "=", self.outsider.id)]))

    def test_a_second_users_chat_is_still_out_of_reach(self):
        """A manager may organise their own view of any chat; an ordinary user
        may not reach a chat they cannot read at all."""
        session = self.make_session(user=self.owner)
        self.login(self.other)

        payload = self.rpc("/turnstone/session/favourite", session_id=session.id, favourite=True)

        self.assertIn("error", payload)
        self.assertFalse(self.env[PREFERENCE].sudo().search([("user_id", "=", self.other.id)]))


@tagged("post_install", "-at_install")
class TestPerCallerState(OrganisationFixture):
    """AC 3: on another person's session, the values are the CALLER's own.

    This is the class the ticket exists for. The owner arranges a chat (star,
    pin, folder); the manager opens the same chat and must see **nothing**
    organised — because `rule_preference_manager` lets the manager *read* the
    owner's preference row, so a sidebar that resolves preferences through the
    record rules alone would show the owner's folder on the manager's rail.
    """

    def arrange_the_owners_chat(self):
        """Owner stars, pins and files one chat, all through the routes."""
        session = self.make_session(name="The owner's chat")
        self.login(self.owner)
        group_id = self.rpc("/turnstone/session/groups", name=FOLDER)["group"]["id"]
        self.rpc("/turnstone/session/favourite", session_id=session.id, favourite=True)
        self.rpc("/turnstone/session/pin", session_id=session.id, pinned=True)
        payload = self.rpc("/turnstone/session/group", session_id=session.id, group_id=group_id)
        self.assertNotIn("error", payload, payload.get("error"))
        return session, group_id

    def test_the_owner_sees_their_own_arrangement(self):
        """The positive half, without which the manager's empty row proves nothing."""
        session, group_id = self.arrange_the_owners_chat()

        payload = self.rpc("/turnstone/bootstrap")

        self.assertNotIn("error", payload, payload.get("error"))
        row = self.row_for(payload, session)
        self.assertTrue(row["favourite"])
        self.assertTrue(row["pinned"])
        self.assertEqual(row["group_id"], group_id)
        self.assertEqual(row["group_name"], FOLDER)

    def test_a_manager_listing_another_users_session_gets_no_row_at_all(self):
        """The rail is scoped to the person looking at it — since OTI-5903.

        This case used to assert something weaker: that the manager's rail did
        carry the owner's chat, but with the *manager's* (empty) star, pin and
        folder on the row. OTI-5903 decided the row should not be there at all —
        an admin's rail was every user's chats, which is why it read as a sea of
        other people's work — so the route-level question "whose values are on
        that row" no longer has an answer here.

        The value-scoping itself is still real and still pinned, at the model
        layer where a row for somebody else's session still produces one:
        ``TestListPayloadCost.test_a_row_for_another_person_carries_the_callers_values``.
        Keeping the two apart is the point — this case is about *which rows the
        rail lists*, that one about *whose opinion a row carries when one is
        built*.

        The manager's way to see the owner's chat is the Sessions table view,
        which is untouched; see ``test_session_rail_scope``.
        """
        session, group_id = self.arrange_the_owners_chat()
        self.login(self.manager)

        payload = self.rpc("/turnstone/bootstrap")

        self.assertNotIn("error", payload, payload.get("error"))
        listed = [row["id"] for row in payload.get("sessions") or []]
        self.assertNotIn(
            session.id, listed,
            "another user's chat was in the manager's rail (OTI-5903)",
        )
        self.assertFalse(
            self.starred(self.manager, session),
            "reading the list must not have created a preference row",
        )

    def test_the_manager_stars_for_themselves_and_the_owner_is_untouched(self):
        """The manager's click writes the manager's row — the other half of AC 3.

        Both directions asserted: the manager's own star lands, and the owner's
        row (starred before, then unstarred by the owner) does not move. A route
        that resolved the row by session alone passes the first assertion and
        fails the second.
        """
        session, _group_id = self.arrange_the_owners_chat()
        # The owner un-stars it, so "True" on the owner's row can only come from
        # a route that wrote the wrong person's preference.
        self.rpc("/turnstone/session/favourite", session_id=session.id, favourite=False)

        self.login(self.manager)
        payload = self.rpc("/turnstone/session/favourite", session_id=session.id, favourite=True)

        self.assertTrue(payload["preference"]["favourite"], payload.get("error"))
        self.assertTrue(self.starred(self.manager, session).favourite)
        self.assertFalse(
            self.starred(self.owner, session).favourite,
            "the manager's star moved the owner's row",
        )

    def test_the_manager_can_file_a_chat_into_their_own_folder(self):
        """A manager has a sidebar too, so their own folders must work on any
        chat they may read — and their filing is invisible to the owner."""
        session, group_id = self.arrange_the_owners_chat()
        self.login(self.manager)
        own_group = self.rpc("/turnstone/session/groups", name="Manager triage")["group"]["id"]

        payload = self.rpc("/turnstone/session/group", session_id=session.id, group_id=own_group)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(self.starred(self.manager, session).group_id.id, own_group)
        self.assertEqual(
            self.starred(self.owner, session).group_id.id, group_id,
            "the manager's filing moved the owner's chat out of the owner's folder",
        )

    def test_the_manager_is_not_offered_the_teams_folders(self):
        """A chooser for my sidebar lists mine, even for a manager.

        `rule_group_manager` lets a manager read every folder; that is a
        reporting privilege, and offering a foreign folder in a picker whose
        only possible outcome is `_check_group_owned()`'s refusal would be a
        button that cannot work. The positive half is in the same case: the
        manager's own folder IS listed, so this cannot pass by listing nothing.
        """
        self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        self.env[GROUP].sudo().create({"name": "Manager triage", "user_id": self.manager.id})
        self.login(self.manager)

        payload = self.rpc("/turnstone/session/groups")

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(
            [g["name"] for g in payload["groups"]], ["Manager triage"],
            "the manager's group chooser was built from the team's folders",
        )


@tagged("post_install", "-at_install")
class TestListPayloadCost(TransactionCase):
    """AC 2's other half: the per-row values cost one query for the page.

    The rail is polled every couple of seconds, so "one lookup per row" is not a
    theoretical concern: it is 60 queries a poll on a sideways-scrolled sidebar.
    The measurement is `cr.sql_log_count`, which is the database's own counter —
    the only honest way to say "one" rather than "few".
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.owner = new_test_user(
            cls.env,
            login="org-cost-owner",
            name="Cost Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Cost server",
            "base_url": "http://127.0.0.1:9",
            "api_token": "not-a-real-token",
        })

    def _sessions(self, count, prefix):
        """`count` sessions owned by the fixture user.

        `state` is readonly (it mirrors Turnstone), so these stay drafts — which
        is also the honest shape of a chat nobody has opened yet.
        """
        sessions = self.env["turnstone.session"].sudo().browse()
        for index in range(count):
            sessions |= self.env["turnstone.session"].sudo().create({
                "name": "%s %d" % (prefix, index),
                "connection_id": self.connection.id,
                "kind": "interactive",
                "user_id": self.owner.id,
            })
        return sessions

    def _star_every(self, sessions, group=None):
        """A preference row per session, so a per-row lookup would have work to do."""
        for session in sessions:
            self.env[PREFERENCE].sudo().create({
                "session_id": session.id,
                "user_id": self.owner.id,
                "favourite": True,
                "pinned": True,
                "group_id": group.id if group else False,
            })

    def _cost(self, sessions):
        """Queries `_list_payload()` issues for this page, as the owner.

        `cr.sql_log_count` is the database's own counter. `invalidate_all()`
        first, so the measurement is of the reads the method really issues and
        not of what an earlier assertion happened to leave cached.
        """
        self.env.invalidate_all()
        before = self.cr.sql_log_count
        rows = sessions.with_user(self.owner)._list_payload()
        return self.cr.sql_log_count - before, rows

    def test_the_page_does_not_cost_a_query_per_row(self):
        """A 16-row page costs what a 4-row page costs.

        Every row has a preference in both pages, so a per-row search would make
        the difference exactly 12. Equality is the assertion, not "less than",
        because a smaller constant is still a per-row term waiting to grow.

        Both pages are **warmed** before either is measured. The first read of a
        recordset pays for fields and models this environment has never loaded
        (a `SELECT` per unseen model, the group tables, the schema), which has
        nothing to do with how many rows there are and would otherwise make the
        first page measured look like the expensive one — it is what turned this
        case red on its first run, at 18 queries for 4 rows against 5 for 16.
        """
        group = self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        small = self._sessions(4, "Small")
        large = self._sessions(16, "Large")
        self._star_every(small, group)
        self._star_every(large, group)
        # Warm: one throwaway pass over each, so only the row count differs.
        self._cost(small)
        self._cost(large)

        small_cost, small_rows = self._cost(small)
        large_cost, large_rows = self._cost(large)

        self.assertEqual(len(small_rows), 4)
        self.assertEqual(len(large_rows), 16)
        self.assertEqual(
            large_cost, small_cost,
            "the sidebar issued %d queries for 16 rows and %d for 4: the "
            "preference lookup is scaling with the page"
            % (large_cost, small_cost),
        )
        # Five reads, and which five is the point: the message counts, the
        # caller's preferences (one `_read_group` for the page), the folder
        # names, the session rows, the connection rows. All five are page-level
        # reads whose count does not move with the number of rows — which is
        # what the equality above proves — and the next case proves the
        # preference read is not per-arranged-row either.
        self.assertGreaterEqual(large_cost, 1, "no queries at all: the page was not read")

    def test_arranging_rows_does_not_add_a_query_per_row(self):
        """An arranged page costs the plain page plus ONE read, not one per row.

        The case above compares row counts; this one compares **arrangements**,
        which is the other way a lookup can go per-row: a page where every row
        has a star, a pin and a folder, against the same page with no preference
        rows at all.

        One extra read is expected and is exactly one: the *folder names*, which
        a page with no folders does not need to ask for. Everything else — the
        star, the pin, the `group_id` — arrives in the single grouped read. So
        the allowance is 1, and a per-row lookup would show up as 8.
        """
        group = self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        arranged = self._sessions(8, "Arranged")
        plain = self._sessions(8, "Plain")
        self._star_every(arranged, group)
        # Warm both, for the reason the previous case explains.
        self._cost(arranged)
        self._cost(plain)

        arranged_cost, arranged_rows = self._cost(arranged)
        plain_cost, plain_rows = self._cost(plain)

        self.assertEqual(len(arranged_rows), 8)
        self.assertEqual(len(plain_rows), 8)
        self.assertLessEqual(
            arranged_cost - plain_cost, 1,
            "eight arranged rows cost %d queries against %d for eight plain "
            "ones: only the one folder-name read should be added by the "
            "arrangement, so %d means the star/pin/folder values are being "
            "read per row" % (arranged_cost, plain_cost, arranged_cost - plain_cost),
        )

    def test_the_preference_read_does_not_scale_with_arranged_rows(self):
        """The other direction: 16 arranged rows cost what 8 arranged rows cost.

        Together with the case above this pins both ways the preference lookup
        could go per-row. Equality here is the strong claim (no constant to
        allow for): the same page, twice the arranged rows, the same reads.
        """
        group = self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        few = self._sessions(8, "Few")
        many = self._sessions(16, "Many")
        self._star_every(few, group)
        self._star_every(many, group)
        self._cost(few)
        self._cost(many)

        few_cost, few_rows = self._cost(few)
        many_cost, many_rows = self._cost(many)

        self.assertEqual(len(few_rows), 8)
        self.assertEqual(len(many_rows), 16)
        self.assertEqual(
            many_cost, few_cost,
            "16 arranged rows cost %d queries against %d for 8: the preference "
            "read is scaling with the page" % (many_cost, few_cost),
        )

    def test_the_row_carries_the_callers_own_values(self):
        """The values themselves, on a page with several rows arranged differently."""
        group = self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        arranged = self._sessions(2, "Arranged")
        plain = self._sessions(1, "Plain")
        self._star_every(arranged, group)

        rows = {
            row["id"]: row
            for row in (arranged | plain).with_user(self.owner)._list_payload()
        }

        for session in arranged:
            row = rows[session.id]
            self.assertTrue(row["favourite"])
            self.assertTrue(row["pinned"])
            self.assertEqual(row["group_id"], group.id)
            self.assertEqual(row["group_name"], FOLDER)

        unfiled = rows[plain.id]
        self.assertFalse(unfiled["favourite"])
        self.assertFalse(unfiled["pinned"])
        self.assertIsNone(unfiled["group_id"])
        self.assertIsNone(unfiled["group_name"])

    def test_a_row_for_another_person_carries_the_callers_values(self):
        """The model-level half of AC 3, without a request in the way.

        The manager is the second user because they are the only other person
        who can read this session — and because they are the one the record
        rules would happily hand the owner's preference to.
        """
        manager = new_test_user(
            self.env,
            login="org-cost-manager",
            name="Cost Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        group = self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        sessions = self._sessions(2, "Cost chat")
        self._star_every(sessions, group)

        rows = {row["id"]: row for row in sessions.with_user(manager)._list_payload()}

        for session in sessions:
            row = rows[session.id]
            self.assertFalse(row["favourite"], "the manager was handed the owner's star")
            self.assertFalse(row["pinned"])
            self.assertIsNone(row["group_id"])
            self.assertIsNone(row["group_name"])

    def test_a_lone_row_resolves_the_callers_preference(self):
        """`_as_list_item()` on its own still answers correctly.

        The page path passes the preference in; a direct caller does not. Both
        must be honest, or a future caller outside `_list_payload()` gets a
        plausible-looking "unstarred" for a chat the user starred.
        """
        group = self.env[GROUP].sudo().create({"name": FOLDER, "user_id": self.owner.id})
        session = self._sessions(1, "Lone")
        self._star_every(session, group)

        row = session.with_user(self.owner)._as_list_item(2)

        self.assertTrue(row["favourite"])
        self.assertTrue(row["pinned"])
        self.assertEqual(row["group_id"], group.id)
        self.assertEqual(row["group_name"], FOLDER)
        self.assertEqual(row["message_count"], 2)
