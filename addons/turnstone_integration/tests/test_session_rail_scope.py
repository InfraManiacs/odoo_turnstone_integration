"""The chat rail is the caller's own sessions — for managers too.

WHY THIS FILE EXISTS

``_session_list()`` searches under the session record rules, and
``rule_session_manager`` is ``[(1, '=', 1)]`` on purpose: a Turnstone
Administrator may read every session, which is what makes the **Sessions table
view** and opening any session by id (deep links, ``action_open_chat``) work.
The consequence nobody wanted is that the *rail* — the sidebar of the chat
client — was also every session in the database. On a real deployment that is a
sea of other people's conversations, which is exactly how it was reported.

The owner's decision, verbatim: *"in the chat UI when a admin is looking at
sessions and stuff they should only see their own stuff... end of story now they
can jump into the sessions view (the table view) to see all sessions."*

So this is a **filter on one listing query**, not a permissions change:

* ``_session_list()`` now carries an explicit ``('user_id', '=', caller)`` term
  on every search, for everyone, managers included;
* the record rules are untouched, so a manager still reads every session;
* ``session/get`` (and therefore ``_as_dict()`` and ``action_open_chat``) is
  untouched, so an admin can still open somebody else's session by id;
* the ``turnstone.session`` list/search views are untouched — that IS the "see
  all sessions" surface now.

WHAT EACH CASE IS FOR

The two halves have to be asserted together or each passes for the wrong
reason: a suite that only checked "the admin's rail excludes it" would pass if
the rail had simply been emptied, and a suite that only checked "the admin can
still open it" would pass against the unfixed code.

* :meth:`TestChatRailScope.test_an_admins_rail_lists_only_their_own_sessions`
  — AC 1, with the other user's own rail as the control.
* :meth:`TestChatRailScope.test_the_same_admin_still_opens_that_session_by_id`
  — AC 2's first half, on a **live** session (a real sync, not a draft).
* :meth:`TestChatRailScope.test_include_id_does_not_lend_another_users_row`
  — the hint that used to widen the rail for a manager, now a hint only.
* :meth:`TestChatRailScope.test_the_admins_own_subagents_are_still_listed` /
  ``test_another_users_subagent_is_not_pulled_in`` — AC 3, both directions: the
  roll-up still works for the caller's own tree, and it cannot reach into
  somebody else's.
* :meth:`TestChatRailScope.test_the_sessions_table_view_still_lists_every_session`
  — AC 2's second half: the manager's "see all sessions" surface is untouched.
* :meth:`TestManagerReadAccessIsUnchanged` — the rule itself, asserted at the
  ORM, so "the filter is not a permissions change" is a measured statement and
  not a claim in a docstring.

WHY HttpCase

"the rail shows X" is a claim about what the OWL client receives:
``/turnstone/bootstrap`` is ``auth="user"`` and runs with the record rules live,
so ``make_jsonrpc_request`` is the honest way to ask. A ``TransactionCase``
calling ``_session_list()`` directly would skip the environment the rules read.

The fixture is the same shape as ``test_session_visibility``'s: the mock is
pinned by module attribute before anything can make a request, and a server that
does not identify as the mock is refused rather than tested.
"""

from unittest.mock import patch

from lxml import etree

from odoo.tests import HttpCase, new_test_user, tagged

from .common import MOCK_BASE_URL, MOCK_TOKEN, MockTurnstone, _mock_only_urlopen

#: Distinct logins from every other suite in this module, so sharing a database
#: with them cannot hit a unique-constraint surprise.
RAIL_MANAGER = "rail-scope-manager"
RAIL_OTHER = "rail-scope-other"

#: Pinned workstream ids, so a fixture reads as the arrangement it is.
MANAGER_WS = "ws-rail-manager"
MANAGER_CHILD_WS = "ws-rail-manager-child"
OTHER_WS = "ws-rail-other"
OTHER_CHILD_WS = "ws-rail-other-child"

#: The xmlids this file asks questions of. Read by xmlid rather than by
#: browsing, so a renamed view or rule fails here instead of quietly matching
#: some other record.
SESSION = "turnstone.session"
LIST_VIEW = "turnstone_integration.view_turnstone_session_list"
SEARCH_VIEW = "turnstone_integration.view_turnstone_session_search"
SESSION_ACTION = "turnstone_integration.action_turnstone_session"
RULE_OWN = "turnstone_integration.rule_session_own"
RULE_MANAGER = "turnstone_integration.rule_session_manager"

#: The owner column of the Sessions list. Named once because it is the column
#: that makes "all sessions, and whose they are" legible — if the table view
#: ever loses it, the manager's way to see everything is gone.
LIST_OWNER_COLUMN = "user_id"


def _transcript(count, prefix="turn"):
    """`count` alternating turns, the shape the mock normalises back."""
    return [
        {"role": "user" if index % 2 == 0 else "assistant",
         "content": "%s %d" % (prefix, index)}
        for index in range(count)
    ]


@tagged("post_install", "-at_install")
class TestChatRailScope(HttpCase):
    """The rail lists the caller's sessions; the table view still lists all."""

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

        #: A Turnstone Administrator: may read every session (and therefore is
        #: the user whose rail used to be a sea of other people's chats).
        cls.manager = new_test_user(
            cls.env,
            login=RAIL_MANAGER,
            name="Rail Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        #: An ordinary Turnstone User. Their session is the row the manager must
        #: no longer see in the rail — a real member of the same group, not an
        #: outsider refused earlier by `_require_user()`.
        cls.other = new_test_user(
            cls.env,
            login=RAIL_OTHER,
            name="Rail Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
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
        """Sign in for real, so the request carries a session cookie."""
        self.authenticate(user.login, user.login)

    def rpc(self, route, **params):
        """One JSON-RPC call, exactly as the OWL client makes it."""
        result = self.make_jsonrpc_request(route, params)
        # The request ran on its own cursor in another thread; drop what this
        # environment cached so an assertion cannot read a stale row.
        self.env.invalidate_all()
        return result

    def bootstrap(self, current_session_id=None):
        return self.rpc("/turnstone/bootstrap", current_session_id=current_session_id)

    def open_session(self, session_id):
        """Open a session in the chat, exactly as the OWL client does.

        ``sync=True`` because that is what ``openSession()`` sends, and it is
        the path a deep link takes: the record rules decide whether the read
        happens at all, and the sync then runs ``_check_owner()`` on the row it
        found.
        """
        return self.rpc("/turnstone/session/get", session_id=session_id, sync=True)

    @staticmethod
    def listed_ids(payload):
        return [row["id"] for row in payload.get("sessions") or []]

    # -- arranging state ----------------------------------------------------

    def make_session(self, user, name, ws_id=None, parent_ws_id=None, state=None):
        """A session owned by `user`, optionally nested under a parent ws id."""
        values = {
            "name": name,
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": user.id,
        }
        if ws_id:
            values["ws_id"] = ws_id
        if parent_ws_id:
            values["parent_ws_id"] = parent_ws_id
        session = self.env[SESSION].sudo().create(values)
        if state:
            session.write({"state": state})
        return session

    def arrange_two_people_with_a_session_each(self):
        """One session owned by the manager, one by the other user.

        The manager's is live on the mock as well, so the "still opens it by id"
        case can run a **real** sync rather than reading a draft. Both are
        returned so every case can assert the positive half (mine is listed) and
        the negative one (theirs is not) in the same breath.
        """
        self.mock.seed_transcript(MANAGER_WS, _transcript(2), title="Manager chat")
        self.mock.seed_transcript(OTHER_WS, _transcript(4), title="Other chat")
        mine = self.make_session(self.manager, "Manager chat", ws_id=MANAGER_WS)
        theirs = self.make_session(self.other, "Other chat", ws_id=OTHER_WS)
        return mine, theirs

    # -- AC 1: the rail is the caller's, for managers too -------------------

    def test_an_admins_rail_lists_only_their_own_sessions(self):
        """AC 1: a manager's rail is their own list, not the whole database.

        Both halves are asserted. ``assertNotIn`` alone would pass against a
        rail that returned nothing at all — or against a fixture that failed to
        create the other user's row — so the manager's own session must be
        listed, and the other user must still see their own.
        """
        mine, theirs = self.arrange_two_people_with_a_session_each()

        self.login(self.manager)
        payload = self.bootstrap()
        self.assertNotIn("error", payload, payload.get("error"))
        listed = self.listed_ids(payload)
        self.assertIn(mine.id, listed, "the manager's own chat left their rail")
        self.assertNotIn(
            theirs.id, listed,
            "another user's chat was in the manager's rail — the sea of crap",
        )

        # The control: the other user's rail is their own, so the exclusion
        # above is the scope and not a broken fixture.
        self.login(self.other)
        own = self.listed_ids(self.bootstrap())
        self.assertIn(theirs.id, own)
        self.assertNotIn(mine.id, own)

    def test_an_ordinary_users_rail_is_unchanged(self):
        """The owner term is not a behaviour change for people who already had
        one: an ordinary user's rail is still exactly their own sessions.

        Here because the explicit term is now on the query for everyone, and a
        term written as ``user_id = <wrong user>`` would show up first as an
        ordinary user losing their sidebar.
        """
        theirs = self.make_session(self.other, "Other chat")
        self.login(self.other)

        payload = self.bootstrap()

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(self.listed_ids(payload), [theirs.id])

    # -- AC 2a: the manager can still open it by id -------------------------

    def test_the_same_admin_still_opens_that_session_by_id(self):
        """AC 2: scoping the rail must not scope reading.

        ``/turnstone/session/get`` is the route a deep link and the Sessions
        list's "Open" button both reach, and it goes through ``_session()`` →
        ``check_access("read")`` → ``rule_session_manager``. That path is
        deliberately untouched, so this is the case that fails if somebody ever
        "fixes" the rail by tightening the rule instead of the query.

        The row is a **live** session with a transcript on the mock, so the sync
        runs too (``sync_from_server()`` → ``_check_owner()``, which a manager
        passes) rather than being skipped as it would be for a draft.
        """
        mine, theirs = self.arrange_two_people_with_a_session_each()
        self.login(self.manager)

        payload = self.open_session(theirs.id)

        self.assertNotIn("error", payload, payload.get("error"))
        session = payload["session"]
        self.assertEqual(session["id"], theirs.id)
        self.assertEqual(session["name"], "Other chat")
        self.assertEqual(
            [m["body"] for m in session["messages"]],
            ["turn 0", "turn 1", "turn 2", "turn 3"],
            "the manager could not read the conversation they are allowed to open",
        )
        # And it is still not in their rail: opening one is not listing one.
        self.assertNotIn(theirs.id, self.listed_ids(self.bootstrap()))

    def test_an_ordinary_user_still_cannot_open_it_by_id(self):
        """The other side of AC 2, unchanged: no widening.

        Without this, "the admin can open it" could be satisfied by removing the
        access check altogether. The ordinary user is a member of the same
        group, so this is the record rule answering and not ``_require_user()``.
        """
        mine, theirs = self.arrange_two_people_with_a_session_each()
        self.login(self.other)

        payload = self.open_session(mine.id)

        self.assertIn("error", payload, "an ordinary user read someone else's chat")

    def test_include_id_does_not_lend_another_users_row(self):
        """The hint rescues a row from outside the tiers, not from another owner.

        ``include_id`` exists because a subagent is usually closed by the time
        you open it, so the session you are standing on must stay listed even
        when it falls outside both windows. It used to also be — for a manager —
        a way to pull any session into the rail, because the search ran under
        the manager's rule and matched everything. The owner term closes that
        without changing what the hint is for, and the caller's own closed row
        still comes back through it.
        """
        mine, theirs = self.arrange_two_people_with_a_session_each()
        self.env[SESSION].sudo().browse(mine.id).write({"state": "closed"})
        self.login(self.manager)

        payload = self.bootstrap(current_session_id=theirs.id)

        self.assertNotIn("error", payload, payload.get("error"))
        listed = self.listed_ids(payload)
        self.assertNotIn(theirs.id, listed, "include_id lent the manager someone else's row")
        self.assertIn(mine.id, listed, "include_id stopped rescuing the caller's own row")

    # -- AC 3: the caller's own subagents still appear ----------------------

    def test_the_admins_own_subagents_are_still_listed(self):
        """AC 3: the roll-up still follows the caller's own sessions.

        A coordinator closes its children when it is done, so the roll-up exists
        precisely to bring back a child that the closed tier would not reach.
        The manager owns both ends here, which is the ordinary shape of "open my
        subagent".
        """
        parent = self.make_session(self.manager, "Coordinator", ws_id=MANAGER_WS)
        child = self.make_session(
            self.manager, "Subagent", ws_id=MANAGER_CHILD_WS,
            parent_ws_id=MANAGER_WS, state="closed",
        )
        self.login(self.manager)

        payload = self.bootstrap()

        self.assertNotIn("error", payload, payload.get("error"))
        listed = self.listed_ids(payload)
        self.assertIn(parent.id, listed)
        self.assertIn(child.id, listed,
                      "a closed subagent of the caller's own session vanished")

    def test_another_users_subagent_is_not_pulled_in(self):
        """AC 3's other half: the roll-up cannot reach into somebody else's tree.

        A child owned by the other user but pointing at the manager's workstream
        is not an arrangement the product produces — which is why it is worth
        pinning: if the roll-up searched on ``parent_ws_id`` alone, "show me my
        subagents" would be a way to list somebody else's session by ws id.
        """
        parent = self.make_session(self.manager, "Coordinator", ws_id=MANAGER_WS)
        foreign_child = self.make_session(
            self.other, "Other's subagent", ws_id=OTHER_CHILD_WS,
            parent_ws_id=MANAGER_WS,
        )
        self.login(self.manager)

        payload = self.bootstrap()

        self.assertNotIn("error", payload, payload.get("error"))
        listed = self.listed_ids(payload)
        self.assertIn(parent.id, listed)
        self.assertNotIn(foreign_child.id, listed,
                         "the roll-up listed another user's session")

    # -- AC 2b: the Sessions table view is the way to see everything --------

    def test_the_sessions_table_view_still_lists_every_session(self):
        """AC 2: the manager's "see all sessions" surface is exactly as it was.

        The rail was scoped because the table view already does this job. So the
        table must still: load through the menu's own action, declare the same
        columns it declared before, and — for a manager — return every user's
        rows. A filter that had been applied one layer down (to the rule) shows
        up here as a missing row.
        """
        mine, theirs = self.arrange_two_people_with_a_session_each()
        action = self.env.ref(SESSION_ACTION).sudo()
        self.assertEqual(action.res_model, SESSION)

        views = self.env[SESSION].with_user(self.manager).get_views(
            [(False, vtype) for vtype in action.view_mode.split(",")]
            + [(False, "search")],
            {"action_id": action.id, "load_filters": True, "toolbar": True},
        )
        arch = etree.fromstring(views["views"]["list"]["arch"])
        columns = [node.get("name") for node in arch.iter("field")]
        self.assertIn(
            LIST_OWNER_COLUMN, columns,
            "the Sessions list no longer shows whose session each row is",
        )
        declared = etree.fromstring(self.env.ref(LIST_VIEW).sudo().arch)
        missing = {
            node.get("name") for node in declared.iter("field")
        } - set(columns)
        self.assertEqual(
            missing, set(),
            "the Sessions list the client receives is not the one declared: %s" % missing,
        )

        # The rows: the manager's table is every user's sessions, not the rail.
        searched = self.env[SESSION].with_user(self.manager).search([])
        self.assertIn(mine.id, searched.ids)
        self.assertIn(
            theirs.id, searched.ids,
            "the manager's Sessions table lost another user's row — the filter "
            "was applied to the rules instead of the rail",
        )
        rows = self.env[SESSION].with_user(self.manager).browse(
            [theirs.id],
        ).web_read({"name": {}, LIST_OWNER_COLUMN: {"fields": {"display_name": {}}}})
        self.assertEqual(rows[0]["name"], "Other chat")
        self.assertEqual(
            rows[0][LIST_OWNER_COLUMN]["display_name"], self.other.name,
            "the table view cannot render the owner of another user's row",
        )

    def test_the_search_view_still_offers_the_mine_filter(self):
        """The search view is part of the surface that did not change.

        "My Sessions" is the filter an admin uses to answer the rail's own
        question from the table — one click, and the same list. Its domain is
        read from the shipped view, so a rename or a re-scope fails here.
        """
        view = self.env.ref(SEARCH_VIEW).sudo()
        self.assertEqual(view.model, SESSION)
        arch = etree.fromstring(view.arch)
        domains = {
            node.get("name"): node.get("domain")
            for node in arch.iter("filter") if node.get("name")
        }
        self.assertIn("mine", domains, "the Sessions search view lost its My Sessions filter")
        domain = eval(domains["mine"], {}, {"uid": self.manager.id})  # noqa: S307 - view XML
        self.assertEqual(domain, [("user_id", "=", self.manager.id)])

        mine, theirs = self.arrange_two_people_with_a_session_each()
        rows = self.env[SESSION].with_user(self.manager).search(domain)
        self.assertEqual(rows.ids, [mine.id])


@tagged("post_install", "-at_install")
class TestManagerReadAccessIsUnchanged(HttpCase):
    """The rule, at the ORM: scoping the rail is not a permissions change.

    The ticket's instruction is unusually specific about this — *"if you find
    yourself editing ``turnstone_security.xml``, you have taken the wrong turn"*
    — so the claim is measured rather than asserted in prose: both session rules
    still say what they said, and a manager still searches every session at the
    model layer, where no controller can be the thing doing the scoping.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env,
            login="rail-rule-manager",
            name="Rule Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.other = new_test_user(
            cls.env,
            login="rail-rule-other",
            name="Rule Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Rule server",
            "base_url": "http://127.0.0.1:9",
            "api_token": "not-a-real-token",
        })

    def make_session(self, user, name):
        return self.env[SESSION].sudo().create({
            "name": name,
            "connection_id": self.connection.id,
            "user_id": user.id,
        })

    def test_the_two_session_rules_still_say_what_they_said(self):
        """`rule_session_own` scopes a user; `rule_session_manager` scopes nobody.

        The manager rule's ``[(1, '=', 1)]`` is the whole reason the rail needed
        its own term, and the whole reason the table view works. Both are
        asserted by domain text because that text *is* the decision.
        """
        own = self.env.ref(RULE_OWN).sudo()
        manager = self.env.ref(RULE_MANAGER).sudo()
        self.assertEqual(own.model_id.model, SESSION)
        self.assertEqual(manager.model_id.model, SESSION)
        self.assertEqual(own.domain_force, "[('user_id', '=', user.id)]")
        self.assertEqual(
            manager.domain_force, "[(1, '=', 1)]",
            "rule_session_manager was narrowed — the table view and every deep "
            "link depend on it reading every session",
        )
        self.assertIn(
            self.env.ref("turnstone_integration.group_turnstone_manager"),
            manager.groups,
        )

    def test_a_manager_still_searches_every_users_session(self):
        """At the model layer, with no controller in the way."""
        mine = self.make_session(self.manager, "Manager's")
        theirs = self.make_session(self.other, "Other's")

        found = self.env[SESSION].with_user(self.manager).search([])

        self.assertIn(mine.id, found.ids)
        self.assertIn(theirs.id, found.ids)

    def test_an_ordinary_user_still_sees_only_their_own(self):
        """The `rule_session_own` half, so the case above cannot pass by the
        manager rule having been applied to everybody."""
        mine = self.make_session(self.manager, "Manager's")
        theirs = self.make_session(self.other, "Other's")

        found = self.env[SESSION].with_user(self.other).search([])

        self.assertIn(theirs.id, found.ids)
        self.assertNotIn(mine.id, found.ids)