"""Whose star is it: a preference belongs to one (session, user) pair.

WHY THESE CASES EXIST

The chat's sidebar has no favourite, no pin and no cross-device "where was I".
``design/chat-inventory.md`` item 8 puts that state in a table of its own rather
than in a boolean on ``turnstone.session``, and the reason is a security
argument rather than a tidiness one: ``rule_session_manager`` lets a Turnstone
Administrator read every session — deliberately, because answering "what did the
agent do yesterday" is the manager's job — so a ``favourite`` on the session
would be one value shared by its owner and every manager who can see it. A
manager starring a chat would star it in somebody else's sidebar, and un-starring
it would silently take it out of theirs.

WHO THE "TWO USERS" ARE, AND WHY

The pair that can both open one session is its **owner and a manager** — a
session's owner is the only ordinary user who can read it
(``rule_session_own``). So that is the pair the independence case uses, and it is
the pair the requirement is actually about: the manager sees the chat in their
list and holds their own opinion of it. A second ordinary user is used for the
opposite case — they must not be able to point a preference at a session they
cannot read at all, which is the handle-shaped leak the record rules do NOT
close on their own (they scope a row to ``user_id``, not to the session).

WHAT EACH CLASS PROVES

* **two people, one session** — A stars it, the manager looking at the same
  session has no star and their own row; the manager's pin does not touch A's
  row. Move the state onto the session and this goes red.
* **``upsert_for()``** — one call on open, one row, a timestamp that moves
  forward and is not stamped by a favourite toggle. The ticket asks for the
  helper specifically, so it is exercised, not assumed.
* **a manager** — may READ every preference (the positive half, without which
  the refusals prove nothing) and may not write, delete or create another
  user's row. The refusals are proved to be *record rules* and not a missing ACL
  bit by the control at the end: a manager starring their own chat still works.
* **no widened session access** — a preference row must not become a readable
  handle on somebody else's session, which is OTI-5825's shape and is closed in
  ``create()`` rather than left to whichever route writes the first row.
"""

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from .common import TurnstoneTransactionCase

PREFERENCE = "turnstone.session.preference"


@tagged("post_install", "-at_install")
class SessionPreferenceCase(TurnstoneTransactionCase):
    """A's session, A, a manager who may read it, and an outsider to it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A second ordinary Turnstone User who is NOT a manager: the person a
        # session id must not be a handle for. Distinct login from every other
        # suite sharing the database.
        cls.other_user = new_test_user(
            cls.env, login="preference-other", name="Preference Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.preferences = cls.env[PREFERENCE].sudo()

    def setUp(self):
        super().setUp()
        # One session, owned by A (the fixture's ordinary Turnstone User).
        self.session = self.make_session(user=self.user, name="Shared chat")

    def as_manager(self):
        """The fixture's Turnstone Administrator, which is also a User."""
        return self.admin_user

    def pref_for(self, user):
        """The row this user has for the fixture's session, as that user."""
        return self.env[PREFERENCE].with_user(user).search([
            ("session_id", "=", self.session.id),
            ("user_id", "=", user.id),
        ])

    def all_rows(self):
        """Every stored row for the session, read by superuser."""
        return self.env[PREFERENCE].sudo().search([
            ("session_id", "=", self.session.id),
        ])


@tagged("post_install", "-at_install")
class TestTwoUsersOneSession(SessionPreferenceCase):
    """AC 3: a favourite is one person's, and the other person has their own."""

    def test_a_users_favourite_is_theirs_alone(self):
        pref = self.env[PREFERENCE].with_user(self.user).upsert_for(
            self.session, favourite=True, opened=False,
        )
        self.assertTrue(pref.favourite)
        self.assertEqual(pref.user_id, self.user)
        self.assertEqual(pref.session_id, self.session)

        # The manager reads the SAME session and sees no favourite: either no
        # row, or their own — never the owner's.
        self.assertFalse(self.pref_for(self.as_manager()).exists(),
                         "the manager has a preference row they never made")
        self.assertNotIn(
            self.as_manager(), self.all_rows().user_id,
            "the owner's write created the manager's row",
        )

    def test_a_second_user_sees_no_favourite_on_the_same_session(self):
        """A stars it; the manager looking at the same session sees nothing starred.

        This is the case a boolean on ``turnstone.session`` cannot pass, so it is
        the one that keeps the state in this table. The manager is the second
        user on purpose: they are the only other person who can open this chat.
        """
        manager = self.as_manager()
        self.env[PREFERENCE].with_user(self.user).upsert_for(
            self.session, favourite=True, opened=False,
        )
        # Reading the session as the manager is what makes the row permissible
        # for them at all (see ``_check_session_visible``).
        self.session.with_user(manager).check_access("read")

        manager_pref = self.env[PREFERENCE].with_user(manager).upsert_for(
            self.session, opened=False,
        )
        self.assertFalse(manager_pref.favourite,
                         "the manager inherited the owner's favourite")
        self.assertEqual(manager_pref.user_id, manager)
        self.assertNotEqual(manager_pref, self.pref_for(self.user))

        # And the manager's own pin leaves the owner's row untouched.
        manager_pref.write({"favourite": True, "pinned": True})
        owner_pref = self.pref_for(self.user)
        self.assertTrue(owner_pref.favourite)
        self.assertFalse(owner_pref.pinned,
                         "the manager pinning the chat pinned it for the owner")

        self.assertEqual(len(self.all_rows()), 2,
                         "one preference row per (session, user), not one per session")

    def test_a_user_only_ever_sees_their_own_rows(self):
        """The own-rows rule, read side, with no manager in the way."""
        self.env[PREFERENCE].with_user(self.user).upsert_for(
            self.session, favourite=True, opened=False,
        )
        self.env[PREFERENCE].with_user(self.as_manager()).upsert_for(
            self.session, pinned=True, opened=False,
        )

        a_rows = self.env[PREFERENCE].with_user(self.user).search([])
        self.assertEqual(len(a_rows), 1, "A sees more than their own preference")
        self.assertEqual(a_rows.user_id, self.user)
        self.assertTrue(a_rows.favourite)
        self.assertFalse(a_rows.pinned)

        # The other row cannot be reached by id either, which is the shape a
        # route taking a preference id from the browser would be probed with.
        #
        # Asserted with `search` and with a read, NOT with `exists()`:
        # `exists()` is a raw SQL question ("is this id in the table") and
        # deliberately ignores record rules, so it answers True for a row the
        # caller may not read. Using it here would assert the wrong thing and
        # would pass whatever the rules said.
        other_row = self.pref_for(self.as_manager())
        as_a = self.env[PREFERENCE].with_user(self.user)
        self.assertFalse(
            as_a.search([("id", "=", other_row.id)]),
            "A found the manager's preference row by id",
        )
        with self.assertRaises(AccessError):
            as_a.browse(other_row.id).read(["favourite"])

    def test_the_unique_constraint_is_in_the_database(self):
        """A second row for the same pair is refused by the database itself.

        Not a ``@api.constrains`` that a caller can skip: this asserts the
        ``IntegrityError`` the SQL constraint raises, which is what makes
        ``upsert_for()``'s lost-race branch meaningful.
        """
        self.env[PREFERENCE].with_user(self.user).upsert_for(
            self.session, opened=False,
        )
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            self.env[PREFERENCE].sudo().create({
                "session_id": self.session.id,
                "user_id": self.user.id,
                "favourite": True,
            })
            self.env.flush_all()


@tagged("post_install", "-at_install")
class TestOpenedAccumulates(SessionPreferenceCase):
    """``upsert_for()``: one call on open, one row, a moving timestamp."""

    def test_the_first_open_creates_the_row_and_the_second_moves_the_time(self):
        Pref = self.env[PREFERENCE].with_user(self.user)

        first = Pref.upsert_for(self.session)
        self.assertTrue(first.exists(), "opening a chat left no preference row")
        self.assertTrue(first.last_opened_at)
        opened_at = first.last_opened_at

        second = Pref.upsert_for(self.session)
        self.assertEqual(second, first, "opening again added a row instead of reusing it")
        self.assertEqual(len(self.all_rows()), 1)
        self.assertGreaterEqual(second.last_opened_at, opened_at,
                                "last_opened_at went backwards")

    def test_starring_does_not_count_as_opening(self):
        """The sidebar's ★ must not reorder the recents list."""
        Pref = self.env[PREFERENCE].with_user(self.user)
        row = Pref.upsert_for(self.session)
        self.assertTrue(row.last_opened_at)
        row.write({"last_opened_at": False, "favourite": False})

        starred = Pref.upsert_for(self.session, opened=False, favourite=True)
        self.assertTrue(starred.favourite)
        self.assertFalse(starred.last_opened_at,
                         "a favourite toggle stamped last_opened_at")

        # ...and an open after that still stamps it, without clearing the star.
        opened = Pref.upsert_for(self.session)
        self.assertTrue(opened.last_opened_at)
        self.assertTrue(opened.favourite, "opening cleared the star")

    def test_session_id_and_user_id_cannot_be_smuggled_in_through_vals(self):
        """The pair is decided by the arguments, so a route cannot pass them on."""
        Pref = self.env[PREFERENCE].with_user(self.user)
        with self.assertRaises(ValueError):
            Pref.upsert_for(self.session, user_id=self.other_user.id)
        with self.assertRaises(ValueError):
            Pref.upsert_for(self.session, session_id=self.session.id)


@tagged("post_install", "-at_install")
class TestManagerCannotWriteAnothersRow(SessionPreferenceCase):
    """AC 2: a manager reads every preference and writes none but their own."""

    def setUp(self):
        super().setUp()
        # A's row, created by superuser so the manager acts on a row that is
        # already there rather than on one somebody had to be allowed to make.
        self.a_row = self.preferences.create({
            "session_id": self.session.id,
            "user_id": self.user.id,
            "favourite": True,
        })

    def test_a_manager_can_read_every_preference(self):
        """The positive half — without it the refusals below prove nothing."""
        as_manager = self.env[PREFERENCE].with_user(self.as_manager())
        self.assertIn(self.a_row, as_manager.search([
            ("session_id", "=", self.session.id),
        ]), "a manager cannot see a user's preference at all")

        payload = as_manager.browse(self.a_row.id).read(["favourite", "user_id"])
        self.assertTrue(payload[0]["favourite"])
        self.assertEqual(payload[0]["user_id"][0], self.user.id)

    def test_a_manager_cannot_change_another_users_preference(self):
        with self.assertRaises(AccessError):
            self.a_row.with_user(self.as_manager()).write({"favourite": False})

        self.assertTrue(
            self.preferences.browse(self.a_row.id).favourite,
            "the star was removed even though the write was refused",
        )

    def test_a_manager_cannot_delete_another_users_preference(self):
        with self.assertRaises(AccessError):
            self.a_row.with_user(self.as_manager()).unlink()
        self.assertTrue(self.preferences.browse(self.a_row.id).exists())

    def test_a_manager_cannot_plant_a_preference_for_another_user(self):
        """The create branch of the same rule, which is the quieter leak.

        A refused write is loud. A create of somebody else's row is not: it
        appears in that user's sidebar as a star they never set.
        """
        # Remove A's existing row first, or the unique constraint would answer
        # before the record rule does and the test would pass for the wrong
        # reason.
        self.a_row.unlink()
        self.assertFalse(self.preferences.search_count([
            ("session_id", "=", self.session.id),
        ]))

        with self.assertRaises(AccessError):
            self.env[PREFERENCE].with_user(self.as_manager()).create({
                "session_id": self.session.id,
                "user_id": self.user.id,
                "favourite": True,
            })
        self.assertFalse(self.preferences.search_count([
            ("session_id", "=", self.session.id),
        ]), "a manager's create landed a row belonging to another user")

    def test_a_manager_may_still_star_their_own_chat(self):
        """The control: the refusals above are the record rule, not the ACL.

        A Turnstone Administrator *is* a Turnstone User (``implied_ids``), so
        ``rule_preference_own`` applies to them too — and the only thing that
        stops them writing A's row is its ``user_id``. Their own row must work,
        or the security model would have removed the feature from the people who
        configure it.
        """
        manager = self.as_manager()
        manager_session = self.make_session(user=manager, name="Manager chat")
        pref = self.env[PREFERENCE].with_user(manager).upsert_for(
            manager_session, favourite=True, opened=False,
        )
        self.assertEqual(pref.user_id, manager)
        self.assertTrue(pref.favourite)
        pref.write({"favourite": False})
        self.assertFalse(pref.favourite)

    def test_a_manager_may_star_the_owners_session_in_their_own_row(self):
        """The two halves together, on one session.

        The manager cannot touch A's star, and can still have a star of their
        own on the same chat — which is exactly the shape a boolean on the
        session could not express.
        """
        manager = self.as_manager()
        with self.assertRaises(AccessError):
            self.a_row.with_user(manager).write({"favourite": False})

        own = self.env[PREFERENCE].with_user(manager).upsert_for(
            self.session, favourite=True, opened=False,
        )
        self.assertNotEqual(own, self.a_row)
        self.assertTrue(own.favourite)
        self.assertTrue(self.preferences.browse(self.a_row.id).favourite,
                        "the manager's star landed on the owner's row")


@tagged("post_install", "-at_install")
class TestPreferenceDoesNotWidenSessionAccess(SessionPreferenceCase):
    """A preference row must not become a handle on somebody else's chat.

    The rule on this model is ``user_id = me``, which says nothing about the
    session a row points at. Without the guard in ``create()``, a user could
    create their own preference against a session id they guessed and read the
    session's title back through ``session_id`` — the same shape as the parent
    link leak fixed in OTI-5825.
    """

    def test_a_user_cannot_point_a_preference_at_a_session_they_cannot_read(self):
        other_session = self.make_session(
            user=self.other_user, name="Other private chat")

        with self.assertRaises(AccessError):
            self.env[PREFERENCE].with_user(self.user).create({
                "session_id": other_session.id,
                "user_id": self.user.id,
            })

        self.assertFalse(
            self.env[PREFERENCE].with_user(self.user).search([
                ("session_id", "=", other_session.id),
            ]),
            "a preference row was planted against a session the user cannot read",
        )

    def test_the_same_call_through_the_helper_is_refused_too(self):
        """``upsert_for()`` refuses a session the caller cannot open.

        A route resolves the session id through the caller's own environment
        (and gets an AccessError from ``_check_session_visible``), so a guessed
        id cannot become a row either way.
        """
        other_session = self.make_session(
            user=self.other_user, name="Another private chat")
        # `search`, not `exists()`: `exists()` is a raw "is this id in the
        # table" question and ignores record rules.
        self.assertFalse(self.env["turnstone.session"].with_user(self.user).search([
            ("id", "=", other_session.id),
        ]))

        invisible = self.env["turnstone.session"].with_user(self.user).browse(
            other_session.id)
        with self.assertRaises(AccessError):
            self.env[PREFERENCE].with_user(self.user).upsert_for(invisible)

    def test_repointing_a_row_is_guarded_like_creating_one(self):
        """``write()`` on an existing row is the same handle as a create."""
        pref = self.env[PREFERENCE].with_user(self.user).upsert_for(self.session)
        other_session = self.make_session(
            user=self.other_user, name="Reach for it")
        with self.assertRaises(AccessError):
            pref.write({"session_id": other_session.id})

    def test_cascading_from_the_session_removes_the_preferences(self):
        """``ondelete='cascade'``: a deleted chat takes its stars with it."""
        self.env[PREFERENCE].with_user(self.user).upsert_for(self.session)
        self.env[PREFERENCE].with_user(self.as_manager()).upsert_for(self.session)
        self.assertEqual(len(self.all_rows()), 2)
        session_id = self.session.id

        # Unlinked as the manager: the row being gone is the point, not who
        # removed it, and an ordinary user does not delete sessions.
        self.session.with_user(self.as_manager()).unlink()

        self.assertFalse(
            self.preferences.search_count([("session_id", "=", session_id)]),
            "preferences outlived the session they were about",
        )
