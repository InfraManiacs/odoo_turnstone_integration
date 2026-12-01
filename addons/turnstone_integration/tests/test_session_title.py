"""A conversation's title, on the path a user actually takes (OTI-5902).

WHY THIS FILE EXISTS

OTI-5896 reproduced "every conversation is untitled" and found the true cause was
not the one the ticket listed. `_detail_vals()` adopts Turnstone's own title, and
that adoption is correct — but it only fires while the name still reads as the
placeholder, because that gate is what makes a user's rename survive every poll
(OTI-5866). The two creation paths disagreed about the starting name:

* the Custom form seeded ``"New session"``, so the gate opened;
* the saved-Agent card seeded ``agent.name``, so the gate was false from the
  first instant and the session could **never** take a title.

The Agent card is the normal path (``startAgent()`` → ``/turnstone/session/new_from_agent``),
so every chat started from an agent was stamped with that agent's name for its
whole life, and the rail showed one ``Mock Chat Agent`` row after another.

WHAT THESE CASES PIN

1. **The Agent card adopts a title** — through the real route, with the title the
   mock derives from the first turn. This is the case that was impossible before
   the fix: with `session_new_from_agent` seeding `agent.name`, the name stays
   `Mock Chat Agent` no matter what the server says.
2. **A rename still survives every poll** — asserted on the Agent-card path too,
   because that is the path whose creation name changed. The gate was not
   widened; it was made reachable. `test_session_rename` still owns the general
   claim, and its survival case is what would fail if someone deleted the gate
   instead of opening it.
3. **The untitled case carries a usable fallback** — the row says the title is
   still a placeholder (`name_is_placeholder`) and carries the first user
   message (`preview`), which is what `railRowLabel` in
   `static/src/js/turnstone_local_state.js` stands in for. The client half of
   that precedence is driven with `node` in `test_chat_local_state`; this file
   proves the payload it reads is actually sent.

WHY HttpCase

The defect is about which ROUTE a session is created through, so the creation
has to go through the dispatcher: ``auth="user"``, ``_check_user_allowed`` and
the record rules all run as they do for the OWL client. A fixture that called
``create()`` by hand would have passed against the broken code.
"""

from unittest.mock import patch

from odoo.tests import HttpCase, new_test_user, tagged

from .common import MOCK_BASE_URL, MOCK_TOKEN, MockTurnstone, _mock_only_urlopen

#: Distinct logins from every other suite, so a shared database cannot hit a
#: unique-constraint surprise.
TITLE_OWNER = "title-owner"

#: Pinned workstream ids, one per case, so a fixture reads as the arrangement it
#: is. `setUp` resets the mock, so a reused id is not a collision.
TITLE_WS = "ws-title-agent"
LAZY_WS = "ws-title-lazy"

#: What Turnstone derives from the first turn. Nothing like the agent's name, so
#: a row that kept the agent's name is visibly wrong rather than plausibly right.
FIRST_TURN = "What is our Q3 revenue?"

#: The agent's name. The bug was that this ended up in the title slot forever.
AGENT_NAME = "Mock Chat Agent"

#: What a user types over the top. Different from both of the above.
CHOSEN = "Quarterly close checklist"


@tagged("post_install", "-at_install")
class TestSessionTitle(HttpCase):
    """Titles on the Agent-card path, and the fallback when there is none."""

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
            login=TITLE_OWNER,
            name="Title Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Mock Turnstone",
            "base_url": MOCK_BASE_URL,
            "api_token": MOCK_TOKEN,
            "is_default": True,
        })
        cls.agent = cls.env["turnstone.agent"].create({
            "name": AGENT_NAME,
            "connection_id": cls.connection.id,
            "kind": "interactive",
        })

    def setUp(self):
        super().setUp()
        self.mock.reset()

    # -- acting as a user ---------------------------------------------------

    def login(self):
        self.authenticate(TITLE_OWNER, TITLE_OWNER)

    def rpc(self, route, **params):
        """One JSON-RPC call, exactly as the OWL client makes it."""
        result = self.make_jsonrpc_request(route, params)
        # The request ran on its own cursor in another thread; drop what this
        # environment cached so an assertion cannot read a stale row.
        self.env.invalidate_all()
        return result

    def start_from_agent(self):
        """The path `startAgent()` takes. Returns the created session payload."""
        payload = self.rpc("/turnstone/session/new_from_agent", agent_id=self.agent.id)
        self.assertNotIn("error", payload, payload.get("error"))
        return payload

    def send(self, session_id, body):
        return self.rpc("/turnstone/session/send", session_id=session_id, body=body)

    def open_session(self, session_id):
        return self.rpc("/turnstone/session/get", session_id=session_id, sync=True)

    def rename(self, session_id, name):
        return self.rpc("/turnstone/session/rename", session_id=session_id, name=name)

    def stored(self, session_id):
        return self.env["turnstone.session"].sudo().browse(session_id)

    def row(self, payload, session_id):
        """The sidebar row for `session_id`, out of a payload that carries one."""
        return next(r for r in payload["sessions"] if r["id"] == session_id)

    # -- AC 1: the Agent card adopts a title --------------------------------

    def test_the_agent_card_starts_under_the_placeholder(self):
        """The precondition the whole fix rests on, asserted on its own.

        `session_new_from_agent` seeded `agent.name` and that single value made
        every later assertion in this file impossible. Pinning it separately
        means a regression is reported as "the card seeds the wrong name" rather
        than as a confusing "the title was never adopted".
        """
        self.login()
        payload = self.start_from_agent()

        self.assertEqual(payload["session"]["name"], "New session")
        self.assertNotEqual(payload["session"]["name"], AGENT_NAME,
                            "the Agent card must not stamp its own name on the chat")
        self.assertTrue(payload["session"]["name_is_placeholder"],
                        "and must say so, so the rail can stand a label in")
        # The agent is not lost: it is `agent_id`, which the rail draws as the
        # row's own meta line. That is what makes dropping it from the title safe.
        self.assertEqual(payload["session"]["agent_id"], self.agent.id)
        self.assertEqual(payload["session"]["agent_name"], AGENT_NAME)

    def test_a_session_started_from_the_agent_card_adopts_turnstones_title(self):
        """AC 1, on the path that could never adopt before.

        The first message goes through `_ensure_started(first_message=…)`, so the
        mock derives a title from it on the create and the same request's sync
        already sees it. Against the pre-fix code the name stays `Mock Chat
        Agent` forever, because `_detail_vals` compares against the placeholder
        and the agent's name is not it.
        """
        self.login()
        session = self.start_from_agent()["session"]

        sent = self.send(session["id"], FIRST_TURN)

        self.assertNotIn("error", sent, sent.get("error"))
        self.assertEqual(sent["session"]["name"], FIRST_TURN,
                         "the Agent-card chat did not adopt the title Turnstone derived")
        self.assertNotEqual(sent["session"]["name"], AGENT_NAME)
        self.assertFalse(sent["session"]["name_is_placeholder"],
                         "once adopted, the title slot is no longer a placeholder")

        # And it holds: adoption is once, not a fresh write on every poll.
        for poll in range(3):
            opened = self.open_session(session["id"])
            self.assertEqual(opened["session"]["name"], FIRST_TURN,
                             "poll %d changed the adopted title" % (poll + 1))

        # The sidebar row agrees with the header — the two surfaces must not
        # disagree about what the conversation is called.
        listed = self.rpc("/turnstone/bootstrap")
        self.assertEqual(self.row(listed, session["id"])["name"], FIRST_TURN)

    def test_the_backend_start_button_seeds_the_placeholder_too(self):
        """`turnstone.agent.action_start_session` is the same path from the form.

        It carried the same bug — it seeded `self.name` — so it gets the same
        fix, and this case is what stops the two writers drifting apart again.
        """
        session = self.agent.with_user(self.owner).action_start_session()
        chat = self.env["turnstone.session"].sudo().search(
            [("agent_id", "=", self.agent.id), ("user_id", "=", self.owner.id)],
            limit=1,
        )
        self.assertTrue(chat, "the button must open a session (%s)" % session)
        self.assertEqual(chat.name, "New session")
        self.assertNotEqual(chat.name, AGENT_NAME)
        self.assertTrue(chat._has_placeholder_name())

    # -- AC 2: a rename still survives every poll ---------------------------

    def test_a_rename_on_an_agent_card_chat_survives_every_poll(self):
        """AC 2, on the path whose creation name changed.

        The adoption gate was not widened and must not be: the tick that makes
        this pass is "the name no longer reads as the placeholder", which is also
        what keeps every organised conversation organised. Three polls, because a
        fix that special-cased the first one would pass a single-poll assertion,
        and the mock's title is different from the chosen name, so a sync that
        quietly did nothing could not be mistaken for one that respected it.
        """
        self.login()
        session = self.start_from_agent()["session"]
        self.send(session["id"], FIRST_TURN)
        renamed = self.rename(session["id"], CHOSEN)
        self.assertNotIn("error", renamed, renamed.get("error"))

        for poll in range(3):
            opened = self.open_session(session["id"])

            self.assertNotIn("error", opened, opened.get("error"))
            self.assertEqual(
                opened["session"]["name"], CHOSEN,
                "poll %d replaced the user's name with Turnstone's title %r"
                % (poll + 1, FIRST_TURN),
            )
            self.assertEqual(self.stored(session["id"]).name, CHOSEN)
        self.assertFalse(opened["session"]["name_is_placeholder"],
                         "a renamed conversation is not a placeholder")

    # -- AC 3: the untitled case carries a usable fallback ------------------

    def test_an_untitled_session_carries_the_first_message_not_the_agent_name(self):
        """AC 3: the row says something that tells two chats apart.

        The title slot falls back to what the person actually asked
        (`railRowLabel` in `turnstone_local_state.js`), and the payload it reads
        is what this case pins: `name_is_placeholder` true and `preview` set to
        the user's own turn. Against the pre-fix code the row would carry the
        agent's name as a REAL title — `name_is_placeholder` would be false and
        every chat of this agent would read identically.

        The workstream is seeded deliberately WITHOUT a title, which is the state
        a real server is in until it derives one: that is what "untitled" means
        in the UI, not "the record has no name".
        """
        self.mock.seed_transcript(
            LAZY_WS,
            [{"role": "user", "content": FIRST_TURN}],
            title=None,
        )
        session = self.env["turnstone.session"].sudo().create({
            "name": "New session",
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": self.owner.id,
            "ws_id": LAZY_WS,
        })
        self.login()

        opened = self.open_session(session.id)
        self.assertNotIn("error", opened, opened.get("error"))
        header = opened["session"]
        self.assertEqual(header["name"], "New session",
                         "with no title to adopt, the name is still the placeholder")
        self.assertTrue(header["name_is_placeholder"])
        self.assertNotEqual(header["name"], header["agent_name"],
                            "the header must not say the agent's name twice either")

        # `preview` is a RAIL-ROW field (`_as_list_item`), not a header one: the
        # fallback label is drawn in the list, which is where the complaint was.
        listed = self.row(self.rpc("/turnstone/bootstrap"), session.id)
        self.assertTrue(listed["name_is_placeholder"],
                        "the rail row must carry the flag, not just the header")
        self.assertEqual(listed["preview"], FIRST_TURN,
                         "and the first user message to stand in for the title")
        self.assertEqual(listed["agent_name"], AGENT_NAME,
                         "the agent's name is still drawn as the meta line")
        self.assertNotEqual(listed["name"], listed["agent_name"],
                            "which is exactly why it must not also be the title")

    def test_two_untitled_chats_of_one_agent_are_distinguishable(self):
        """The complaint was "the rail shows the same row over and over".

        Two sessions, one agent, nothing named: the rows differ by the fallback
        label and by nothing else, which is the point.
        """
        self.mock.seed_transcript(
            "ws-title-lazy-a", [{"role": "user", "content": FIRST_TURN}], title=None,
        )
        self.mock.seed_transcript(
            "ws-title-lazy-b", [{"role": "user", "content": CHOSEN}], title=None,
        )
        sessions = self.env["turnstone.session"].sudo()
        for ws_id in ("ws-title-lazy-a", "ws-title-lazy-b"):
            sessions |= sessions.create({
                "name": "New session",
                "connection_id": self.connection.id,
                "agent_id": self.agent.id,
                "user_id": self.owner.id,
                "ws_id": ws_id,
            })
        self.login()

        for session in sessions:
            self.open_session(session.id)
        listed = self.rpc("/turnstone/bootstrap")
        rows = [self.row(listed, s.id) for s in sessions]

        self.assertEqual([r["name"] for r in rows], ["New session", "New session"],
                         "neither has a title — that is the case being tested")
        self.assertEqual(sorted(r["preview"] for r in rows), sorted([FIRST_TURN, CHOSEN]),
                         "but the fallback label tells them apart")
        self.assertTrue(all(r["name_is_placeholder"] for r in rows))

    # -- the fallback only applies while the title slot is empty ------------

    def test_a_titled_row_does_not_claim_to_be_a_placeholder(self):
        """The other half of the precedence: a real title is never overridden.

        `railRowLabel` returns `row.name` whenever `name_is_placeholder` is
        false, so the flag has to be false for a row that Turnstone titled — with
        a preview still present, which is the shape that would otherwise let a
        fallback win.
        """
        self.login()
        session = self.start_from_agent()["session"]
        self.send(session["id"], FIRST_TURN)

        listed = self.row(self.rpc("/turnstone/bootstrap"), session["id"])

        self.assertEqual(listed["name"], FIRST_TURN)
        self.assertFalse(listed["name_is_placeholder"])
        self.assertTrue(listed["preview"], "the preview exists either way")
