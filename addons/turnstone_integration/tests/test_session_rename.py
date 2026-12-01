"""A conversation can be named by the person who owns it, and the name stays.

WHY THIS FILE EXISTS

``turnstone.session.name`` was already writable — the ACL grants write to every
Turnstone User and ``rule_session_own`` grants it per record — and
``_detail_vals`` already refuses to overwrite anything but the placeholder. What
was missing was a way to *reach* those facts: no route, so no client could set a
name. OTI-5866 adds ``/turnstone/session/rename`` and this file is what pins the
three claims that route makes:

1. **the owner can rename**, through the route the OWL client calls;
2. **the name survives a sync poll** — every later ``sync_from_server()`` leaves
   it alone instead of restoring "New session";
3. **nobody else can**, and nothing about access was widened to make (1) work.

WHAT THE SURVIVAL CASES WOULD CATCH

Survival is *already* structurally true on ``release/automation``: ``_detail_vals``
gates title adoption on the name still reading as the placeholder, so once a name
is set the comparison is false forever. These cases therefore do not fail against
the pre-ticket code, and it would be dishonest to present them as though they
did. They are a **regression guard** on a property the rename route now depends
on, and the obvious future "fix" they exist to stop is the tempting one: making
the remote title authoritative ("the server knows the title, so just write it").
That change renames every conversation a user organised, silently, on the next
poll, and ``test_the_renamed_title_survives_a_sync_poll`` fails the moment it
lands.

Each survival case is paired with the case that proves it is not vacuous:

* the remote title in the fixture is **different** from the chosen name, so a
  sync that quietly did nothing could not be mistaken for a sync that respected
  the choice;
* ``test_a_draft_still_adopts_the_servers_title`` asserts the adoption still
  happens for a session nobody has named. Without it, the survival cases would
  also pass if title adoption had been deleted outright, which is the other way
  to "fix" a rename bug and would leave every draft called "New session".

WHY HttpCase

The ticket's claim is route-shaped — "a user can rename their own session" is a
statement about what the client can reach, not about what ``write()`` does inside
an environment a test built by hand. ``make_jsonrpc_request`` posts to the real
dispatcher, so ``auth="user"``, ``_session()``'s browse + ``check_access`` and
the record rules all run as they do for the OWL client.
"""

from unittest.mock import patch

from odoo.tests import HttpCase, new_test_user, tagged

from .common import MOCK_BASE_URL, MOCK_TOKEN, MockTurnstone, _mock_only_urlopen

#: Distinct logins from every other suite in this module, so sharing a database
#: with them cannot hit a unique-constraint surprise.
RENAME_OWNER = "rename-owner"
RENAME_OTHER = "rename-other"
RENAME_MANAGER = "rename-manager"
RENAME_OUTSIDER = "rename-outsider"

#: Pinned workstream ids, so a fixture reads as the arrangement it is. Each case
#: gets its own id because ``setUp`` resets the mock, but the ids still name the
#: session's role in the case.
RENAME_WS = "ws-rename-own"
OTHER_WS = "ws-rename-other"
DRAFT_WS = "ws-rename-draft"

#: What Turnstone derived from the first turn. Deliberately not the name any case
#: chooses: a sync that wrongly adopted it would be visible in the assertion.
SERVER_TITLE = "Turnstone's own title"

#: The name a user picks. Nothing like the server's title, for the same reason.
CHOSEN = "Quarterly close checklist"


@tagged("post_install", "-at_install")
class TestSessionRename(HttpCase):
    """Renaming through the route, and the poll that must not undo it."""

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
            login=RENAME_OWNER,
            name="Rename Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        #: A second Turnstone User — someone who has every right to be here,
        #: just not on this conversation. An outsider refused by `_require_user`
        #: would test a different thing and hide a rule-scoping bug behind it.
        cls.other = new_test_user(
            cls.env,
            login=RENAME_OTHER,
            name="Rename Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.manager = new_test_user(
            cls.env,
            login=RENAME_MANAGER,
            name="Rename Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.outsider = new_test_user(
            cls.env,
            login=RENAME_OUTSIDER,
            name="Rename Outsider",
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

    def rename(self, session_id, name):
        return self.rpc("/turnstone/session/rename", session_id=session_id, name=name)

    def open_session(self, session_id):
        """Open a conversation in the chat: `session/get` with sync on."""
        return self.rpc("/turnstone/session/get", session_id=session_id, sync=True)

    # -- arranging state ----------------------------------------------------

    def seed_remote(self, ws_id, title=SERVER_TITLE):
        """A workstream on the mock, with a title the sync will read."""
        return self.mock.seed_transcript(
            ws_id,
            [{"role": "user", "content": "what changed this week?"}],
            title=title,
        )

    def make_session(self, ws_id=None, user=None, name="Fixture session"):
        """A session owned by `user`, pointing at `ws_id` when it has one."""
        values = {
            "name": name,
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": (user or self.owner).id,
        }
        if ws_id:
            values["ws_id"] = ws_id
        # sudo: the fixture plants records for users other than the one it is
        # about, which is what "somebody else's session" means.
        return self.env["turnstone.session"].sudo().create(values)

    def stored_name(self, session_id):
        return self.env["turnstone.session"].sudo().browse(session_id).name

    # -- AC 1: the owner renames, through the route -------------------------

    def test_the_owner_renames_their_own_conversation(self):
        """The route exists, works for its owner, and answers with the new name.

        The payload is the whole session plus the sidebar rows, because the two
        surfaces that draw a title — the conversation header and the rail — must
        not be able to disagree about what the user just typed.
        """
        self.seed_remote(RENAME_WS)
        session = self.make_session(RENAME_WS)
        self.login(self.owner)

        payload = self.rename(session.id, CHOSEN)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["session"]["name"], CHOSEN)
        self.assertEqual(self.stored_name(session.id), CHOSEN)
        listed = {row["id"]: row["name"] for row in payload["sessions"]}
        self.assertEqual(
            listed.get(session.id), CHOSEN,
            "the sidebar row must carry the new name, not the old one",
        )

    def test_the_rename_is_recorded(self):
        """A rename is an act somebody did, so the trail says who and what.

        Not decoration: the audit table exists because Turnstone sees one
        identity (the server token) and cannot answer "who named this", which is
        the same question a rename raises.
        """
        self.seed_remote(RENAME_WS)
        session = self.make_session(RENAME_WS)
        self.login(self.owner)

        self.rename(session.id, CHOSEN)

        entry = self.env["turnstone.audit.log"].search([
            ("session_id", "=", session.id),
            ("action", "=", "session_rename"),
        ])
        self.assertEqual(len(entry), 1, "one rename, one audit row")
        self.assertEqual(entry.user_id, self.owner)
        # Both names, because "renamed to X" does not answer "what was it".
        self.assertIn(CHOSEN, entry.detail or "")
        self.assertIn("Fixture session", entry.detail or "")

    def test_a_blank_name_is_refused(self):
        """Empty is not a name, and the old one is kept rather than blanked.

        A conversation's name is the only handle the rail offers, so replacing it
        with "" produces a row nobody can find. Refusing says so; silently keeping
        the old name would let the client show a change that did not happen.
        """
        self.seed_remote(RENAME_WS)
        session = self.make_session(RENAME_WS, name="Still here")
        self.login(self.owner)

        payload = self.rename(session.id, "   ")

        self.assertIn("error", payload, "whitespace is not a name")
        self.assertEqual(self.stored_name(session.id), "Still here")

    def test_renaming_a_draft_that_has_no_workstream_works(self):
        """A draft is still a conversation, and renaming it is free.

        It must not need a ``ws_id``: nothing about naming a local row is a
        statement to the server, which is exactly why this route is cheap.
        """
        session = self.make_session(None, name="New session")
        self.login(self.owner)

        payload = self.rename(session.id, CHOSEN)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(self.stored_name(session.id), CHOSEN)

    # -- AC 1 / AC 3: the name survives the poll ---------------------------

    def test_the_renamed_title_survives_a_sync_poll(self):
        """The claim this ticket is built on, asserted rather than assumed.

        The sync reads a real detail response from the mock, and that response
        carries a title (``SERVER_TITLE``) that differs from the chosen name. So
        this fails if the poll overwrites the user's title with the server's, and
        it also fails if the poll writes nothing at all from a response it never
        received — which a fixture with no title could not tell apart.

        Three polls, not one: the first sync is the one that adopts a draft's
        title, and a fix that special-cased "only the first poll" would pass a
        single-poll assertion.
        """
        self.seed_remote(RENAME_WS, title=SERVER_TITLE)
        session = self.make_session(RENAME_WS, name="New session")
        self.login(self.owner)
        self.rename(session.id, CHOSEN)

        for poll in range(3):
            payload = self.open_session(session.id)

            self.assertNotIn("error", payload, payload.get("error"))
            self.assertEqual(
                payload["session"]["name"], CHOSEN,
                "poll %d renamed the user's conversation: the remote title %r "
                "was adopted over the chosen name %r"
                % (poll + 1, SERVER_TITLE, CHOSEN),
            )
            self.assertEqual(self.stored_name(session.id), CHOSEN)

    def test_a_draft_still_adopts_the_servers_title(self):
        """The paired case, so the survival assertion cannot pass vacuously.

        A session nobody has named is a draft called "New session", and adopting
        Turnstone's own title is the whole reason the placeholder is worth having.
        If title adoption were deleted to make the case above green, this one goes
        red.
        """
        self.seed_remote(DRAFT_WS, title=SERVER_TITLE)
        session = self.make_session(DRAFT_WS, name="New session")
        self.login(self.owner)

        payload = self.open_session(session.id)

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(payload["session"]["name"], SERVER_TITLE)

    # -- AC 2: nobody else can -------------------------------------------------

    def test_another_user_cannot_rename_someone_elses_conversation(self):
        """AC 2, with the session still visible to its owner afterwards.

        The negative assertion alone would also pass if the request had simply
        failed for an unrelated reason, so the case proves the row still exists
        and is still readable by the person it belongs to.
        """
        self.seed_remote(OTHER_WS)
        session = self.make_session(OTHER_WS, name="Owner's title")
        self.login(self.other)

        payload = self.rename(session.id, "Somebody else's title")

        self.assertIn("error", payload, "another user renamed a session")
        self.assertEqual(self.stored_name(session.id), "Owner's title")

        # The row was not touched, and its owner can still open it: the refusal
        # is a refusal, not a deletion.
        self.login(self.owner)
        self.assertEqual(self.open_session(session.id)["session"]["name"], "Owner's title")

    def test_a_user_without_the_turnstone_group_cannot_rename(self):
        """AC 3: no widening. The route sits behind the same group as the rest.

        An internal user with no Turnstone group is refused before any record is
        browsed, so "rename needs a chat user" is not a claim about which rule
        happened to match first.
        """
        self.seed_remote(OTHER_WS)
        session = self.make_session(OTHER_WS, name="Owner's title")
        self.login(self.outsider)

        payload = self.rename(session.id, "Outsider's title")

        self.assertIn("error", payload, "an outsider without the group renamed a session")
        self.assertEqual(self.stored_name(session.id), "Owner's title")

    def test_a_manager_may_rename_any_conversation(self):
        """The pre-existing rule, unchanged: managers write every session.

        Here so "another user cannot rename" cannot be satisfied by tightening
        access past what ``rule_session_manager`` already grants — the ticket says
        no widening and no narrowing.
        """
        self.seed_remote(OTHER_WS)
        session = self.make_session(OTHER_WS, name="Owner's title")
        self.login(self.manager)

        payload = self.rename(session.id, "Manager's title")

        self.assertNotIn("error", payload, payload.get("error"))
        self.assertEqual(self.stored_name(session.id), "Manager's title")

    # -- AC 3: the route writes the name and nothing else -------------------

    def test_the_route_writes_the_name_and_nothing_else(self):
        """AC 3, at the field level: rename is not a general-purpose write.

        Every field a sync owns is Turnstone's to state. A route that let a
        client set ``state`` or ``ws_id`` would make Odoo a second writer of a
        mirror whose value is that it says what the server answered — so the
        payload the route returns must show them untouched.
        """
        self.seed_remote(RENAME_WS)
        session = self.make_session(RENAME_WS, name="Fixture session")
        before = self.env["turnstone.session"].sudo().browse(session.id)
        state, ws_id, kind = before.state, before.ws_id, before.kind
        self.login(self.owner)

        payload = self.rename(session.id, CHOSEN)

        self.assertNotIn("error", payload, payload.get("error"))
        after = self.env["turnstone.session"].sudo().browse(session.id)
        self.assertEqual(after.name, CHOSEN)
        self.assertEqual(after.state, state, "a rename changed the session state")
        self.assertEqual(after.ws_id, ws_id, "a rename changed the workstream")
        self.assertEqual(after.kind, kind, "a rename changed the kind")
