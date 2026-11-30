"""A session's parent link stops at somebody else's record rules.

``_as_dict()`` offers the chat a way back from a subagent: ``parent_session_id``
and ``parent_name``, resolved by ``_parent_session()`` from
``parent_ws_id``. That lookup used to run through ``sudo()``, so it found the
parent **whatever its owner** — and an ordinary user who owned a child session
whose parent was somebody else's coordinator was handed that person's Odoo
session id and title by an ordinary, permitted read of their *own* session.

Reproduced on ``release/automation`` by OTI-5825 (finding 3): the transcript was
still refused, but ``parent_name="B private"`` and ``parent_session_id=1`` came
back in the payload, and the id is a working handle for the next request. It was
the one finding in that investigation that was a genuine read past a record
rule.

The fix is to resolve the parent in the **caller's** environment and let the
session record rules answer: a user who cannot read the parent gets no "back"
link, which is the correct outcome rather than a lost feature. A manager keeps
the link, because ``rule_session_manager`` lets them read every parent anyway.

The cases here go through ``/turnstone/session/get`` — the real route the OWL
client calls, with ``auth="user"`` and the record rules live — because the
ticket's claim is about what a user *receives*, not about what a method returns
when it is called directly. Each positive case is paired with the negative one
that would have passed against the old code, so neither can pass vacuously:

* A owns a child of B's session: **no** parent id or name in A's payload;
* B, who owns the parent: the link is there;
* a manager: the link is there too, so the fix did not turn the feature off;
* A's own session's fields still resolve, so the ``sudo()`` that stayed put is
  still doing its job.
"""

from unittest.mock import patch

from odoo.tests import HttpCase, new_test_user, tagged

from .common import MOCK_BASE_URL, MOCK_TOKEN, MockTurnstone, _mock_only_urlopen

#: Distinct logins from the other suites, so sharing a database with them cannot
#: hit a unique-constraint surprise.
VISIBILITY_A = "visibility-a"
VISIBILITY_B = "visibility-b"
VISIBILITY_MANAGER = "visibility-manager"

#: The workstream ids are pinned rather than generated: the parent link is
#: matched on ``ws_id`` + connection, and naming them is what makes the fixture
#: read as the arrangement it is ("B's session is this one").
B_WS = "ws-b-private"
B_CHILD_WS = "ws-b-child"
A_CHILD_WS = "ws-a-child"

#: The title the leak was measured with — B's own words for their own work.
B_TITLE = "B private"


@tagged("post_install", "-at_install")
class TestSessionParentVisibility(HttpCase):
    """Whose session title may a user learn from their own session's payload.

    ``HttpCase`` rather than the ``TransactionCase`` fixture because the claim is
    route-shaped: the leak was measured through ``session/get``, and the fix has
    to hold there — through the controller's browse + ``check_access``, the
    record rules, and the JSON serialisation — not only when a method is called
    in an environment the test built by hand.
    """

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

        cls.user_a = new_test_user(
            cls.env,
            login=VISIBILITY_A,
            name="Visibility User A",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.user_b = new_test_user(
            cls.env,
            login=VISIBILITY_B,
            name="Visibility User B",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.manager = new_test_user(
            cls.env,
            login=VISIBILITY_MANAGER,
            name="Visibility Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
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
        self.authenticate(user.login, user.login)

    def open_session(self, session_id):
        """Open a session in the chat, exactly as the OWL client does."""
        result = self.make_jsonrpc_request(
            "/turnstone/session/get", {"session_id": session_id, "sync": True},
        )
        # The request ran on its own cursor in another thread; drop what this
        # environment cached so an assertion cannot read a stale row.
        self.env.invalidate_all()
        return result

    # -- arranging the leak's shape -----------------------------------------

    def make_session(self, user, ws_id, name, parent_ws_id=None):
        """A session owned by `user`, pinned to `ws_id`, with an optional parent."""
        values = {
            "name": name,
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "ws_id": ws_id,
            "user_id": user.id,
        }
        if parent_ws_id:
            values["parent_ws_id"] = parent_ws_id
        return self.env["turnstone.session"].sudo().create(values)

    def plant_child_of_another_users_session(self):
        """The arrangement the leak was measured with, and its two halves.

        B owns a coordinator workstream; A owns a child of it. Both exist on the
        mock as well, so the sync inside ``session/get`` finds them rather than
        treating them as gone.
        """
        self.mock.seed_transcript(
            B_WS, [{"role": "user", "content": "B's own question"}],
            kind="coordinator", title=B_TITLE,
        )
        self.mock.seed_transcript(
            A_CHILD_WS, [{"role": "user", "content": "A's own question"}],
            kind="interactive", parent_ws_id=B_WS,
        )
        parent = self.make_session(self.user_b, B_WS, B_TITLE)
        child = self.make_session(self.user_a, A_CHILD_WS, "A child", parent_ws_id=B_WS)
        return parent, child

    # -- the leak -----------------------------------------------------------

    def test_a_user_getting_their_own_child_learns_nothing_about_the_parent(self):
        """AC 1 and AC 3: the leak, as the investigation measured it.

        A reads A's **own** session — a permitted read — and the payload must not
        name B's session. This is the case that failed before the fix, with
        ``parent_name == "B private"`` and ``parent_session_id == <B's id>``.
        """
        parent, child = self.plant_child_of_another_users_session()
        self.login(self.user_a)

        payload = self.open_session(child.id)

        self.assertNotIn("error", payload, payload.get("error"))
        session = payload["session"]
        # The read itself is allowed: this is not a case that got refused
        # wholesale, which would hide a leak behind an AccessError.
        self.assertEqual(session["id"], child.id)
        self.assertIsNone(
            session["parent_session_id"],
            "AC 1: an ordinary user was handed another owner's session id",
        )
        self.assertIsNone(
            session["parent_name"],
            "AC 1: an ordinary user was handed another owner's session title",
        )
        # The field that legitimately says "this came from a coordinator" is
        # Turnstone's own ws id, which A's own mirror already carries. Naming it
        # here keeps the assertion above from being satisfied by dropping the
        # whole parent feature.
        self.assertEqual(session["parent_ws_id"], B_WS)

    def test_the_owner_of_the_parent_still_gets_the_link(self):
        """AC 2, the half that proves the feature was not simply removed.

        B opening B's own child (a child B commissioned) resolves the parent,
        because B may read it. If the fix had deleted the lookup instead of
        scoping it, this would be the case that failed.
        """
        parent, child = self.plant_child_of_another_users_session()
        self.mock.seed_transcript(
            B_CHILD_WS, [{"role": "user", "content": "B's child question"}],
            kind="interactive", parent_ws_id=B_WS,
        )
        b_child = self.make_session(
            self.user_b, B_CHILD_WS, "B child", parent_ws_id=B_WS,
        )
        self.login(self.user_b)

        payload = self.open_session(b_child.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["session"]["parent_session_id"], parent.id)
        self.assertEqual(payload["session"]["parent_name"], B_TITLE)

    def test_a_manager_still_gets_the_link(self):
        """AC 2: a manager reads every parent anyway, so the link survives.

        The parent here belongs to B and the child to A, so this is the manager
        reading a link across both owners — the case the ticket says must keep
        working ("managers keep the link").
        """
        parent, child = self.plant_child_of_another_users_session()
        self.login(self.manager)

        payload = self.open_session(child.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["session"]["parent_session_id"], parent.id)
        self.assertEqual(payload["session"]["parent_name"], B_TITLE)

    # -- the fields that had to keep working --------------------------------

    def test_the_sessions_own_fields_still_resolve(self):
        """AC 4: the ``sudo()`` that stayed put is still doing its job.

        ``_as_dict()`` still reads the session's own fields through ``sudo()``,
        and that is correct — the recordset is already access-checked by the
        controller. A fix that reached too far (dropping that ``sudo()`` as
        well) would break unrelated reads, so this case pins that the owner can
        still see the transcript and the linked record data on their own session.
        """
        parent, child = self.plant_child_of_another_users_session()
        self.env["turnstone.linked.record"].sudo().create({
            "session_id": child.id,
            "res_model": "res.partner",
            "res_id": self.user_a.partner_id.id,
            "operation": "create",
            "display_name_cache": "Visibility User A",
        })
        self.login(self.user_a)

        payload = self.open_session(child.id)

        self.assertNotIn("error", payload, payload.get("error"))
        session = payload["session"]
        self.assertEqual(session["name"], "A child")
        self.assertEqual(session["ws_id"], A_CHILD_WS)
        self.assertEqual(
            [m["body"] for m in session["messages"]],
            ["A's own question"],
            "AC 4: the owner's own transcript must still resolve",
        )
        self.assertEqual(
            [record["name"] for record in session["linked_records"]],
            ["Visibility User A"],
            "AC 4: the session's own linked records must still resolve",
        )