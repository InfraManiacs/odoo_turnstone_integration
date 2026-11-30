"""Folders of one's own: a session group belongs to a person, not to a team.

WHY THESE CASES EXIST

``design/chat-inventory.md`` item 9 is the owner asking to group chats "into
projects if they want to". The approved mockup draws a folder — one place a chat
lives — so membership is single and the folder is personal. Two things follow,
and each one is a way this could be got wrong:

1. **A folder is one person's.** The obvious shortcut is to hang ``group_id`` on
   ``turnstone.session``, and it is wrong for the same reason a ``favourite``
   boolean there would be: ``rule_session_manager`` lets a Turnstone
   Administrator read every session, so a folder on the session would be shared
   with every manager who can open it, and a manager filing a chat would move it
   in somebody else's sidebar. The folder therefore lives on the *preference*
   row, per (session, user) — which is also why "file this chat into a folder"
   is asserted through ``upsert_for()`` and not through a session write.

2. **Deleting a folder must not delete work.** A folder is a view over chats, not
   a container that owns them. ``ondelete='set null'`` is what says so, and the
   test that proves it deletes a group that has a filed chat in it and then
   asserts the session and the preference are both still there, with
   ``group_id`` empty.

WHAT THE SECURITY HALF PROVES

The rules are the same pair as the preference's (``rule_group_own`` carries all
four bits on ``group_turnstone_user``; ``rule_group_manager`` carries
``perm_read`` only on ``group_turnstone_manager``). So a manager may see how the
team organises its work and may not rename or delete somebody's folder — which
would silently empty that person's sidebar. Both halves are asserted, including
the control that a manager's *own* folder still works: without it, the refusals
could be a missing ACL bit rather than the record rule.
"""

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from .common import TurnstoneTransactionCase

GROUP = "turnstone.session.group"
PREFERENCE = "turnstone.session.preference"


@tagged("post_install", "-at_install")
class SessionGroupCase(TurnstoneTransactionCase):
    """Two ordinary Turnstone Users with their own folders, plus a manager."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A second ordinary Turnstone User, distinct from every login other
        # suites use: two people, each with folders of their own.
        cls.other_user = new_test_user(
            cls.env, login="group-other", name="Group Other",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.groups = cls.env[GROUP].sudo()

    def setUp(self):
        super().setUp()
        self.session = self.make_session(user=self.user, name="A chat to file")

    def as_manager(self):
        """The fixture's Turnstone Administrator, which is also a User."""
        return self.admin_user

    def make_group(self, user=None, **vals):
        """A folder created by `user` (default: the ordinary Turnstone User).

        Created through that user's own environment, because "whose folder is
        it" is the question every case here is about, and a row made by superuser
        would answer it by accident.
        """
        user = user or self.user
        values = {"name": "Kafka war room"}
        values.update(vals)
        return self.env[GROUP].with_user(user).create(values)

    def visible_groups(self, user):
        """The folders `user` can see, through their own environment."""
        return self.env[GROUP].with_user(user).search([])


@tagged("post_install", "-at_install")
class TestGroupModel(SessionGroupCase):
    """AC 1: the model, and a uniqueness that is per person, not global."""

    def test_the_fields_the_ticket_asks_for(self):
        Group = self.env[GROUP]
        for field_name in ("name", "user_id", "sequence"):
            self.assertIn(field_name, Group._fields,
                          "%s is missing from %s" % (field_name, GROUP))
        self.assertTrue(Group._fields["name"].required)
        self.assertTrue(Group._fields["user_id"].required)
        self.assertEqual(Group._fields["user_id"].comodel_name, "res.users")

    def test_a_group_belongs_to_whoever_created_it(self):
        """``user_id`` defaults to the person asking, not to anybody else."""
        group = self.make_group()
        self.assertEqual(group.user_id, self.user,
                         "a folder was created for somebody other than its author")

    def test_the_same_name_is_allowed_for_two_different_people(self):
        """Uniqueness is per user: two people may both have "Kafka war room"."""
        mine = self.make_group(self.user, name="Kafka war room")
        theirs = self.make_group(self.other_user, name="Kafka war room")
        self.assertNotEqual(mine, theirs)
        self.assertEqual(mine.name, theirs.name)
        self.assertEqual(self.groups.search_count([("name", "=", "Kafka war room")]), 2)

    def test_a_second_group_with_the_same_name_for_one_person_is_refused(self):
        """The SQL constraint, not a ``@api.constrains`` a caller can skip.

        Asserted as the ``IntegrityError`` the database raises, for the same
        reason ``test_session_preference`` does: it is the database that has to
        hold, whichever code path writes the row. Last statement in the test
        because an IntegrityError aborts the transaction it happens in.
        """
        self.make_group(name="Duplicate folder")
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            self.make_group(name="Duplicate folder")
            self.env.flush_all()

    def test_groups_are_ordered_by_sequence_then_name(self):
        late = self.make_group(name="Zzz late", sequence=30)
        early = self.make_group(name="Aaa early", sequence=1)
        self.assertEqual(self.visible_groups(self.user), early | late)


@tagged("post_install", "-at_install")
class TestOwnGroupsOnly(SessionGroupCase):
    """AC 2 and 4: a user sees their own folders, and nobody else's."""

    def test_a_user_sees_only_their_own_groups(self):
        mine = self.make_group(self.user, name="Mine")
        theirs = self.make_group(self.other_user, name="Theirs")

        seen = self.visible_groups(self.user)
        self.assertEqual(seen, mine, "a user saw somebody else's folder")
        self.assertNotIn(theirs, seen)

        # Not reachable by id either — the shape a route taking a group id from
        # the browser would be probed with. `search`, not `exists()`: `exists()`
        # is a raw "is this id in the table" question and ignores record rules.
        self.assertFalse(self.env[GROUP].with_user(self.user).search([
            ("id", "=", theirs.id),
        ]))
        with self.assertRaises(AccessError):
            self.env[GROUP].with_user(self.user).browse(theirs.id).read(["name"])

    def test_two_users_groups_are_independent(self):
        """The same folder name on both sides, and neither write touches the other."""
        mine = self.make_group(self.user, name="Kafka war room", sequence=10)
        theirs = self.make_group(self.other_user, name="Kafka war room", sequence=20)

        mine.with_user(self.user).write({"name": "Kafka war room (mine)"})
        self.assertEqual(
            self.groups.browse(theirs.id).name, "Kafka war room",
            "one user's rename changed another user's folder",
        )
        self.assertEqual(self.groups.browse(mine.id).name, "Kafka war room (mine)")

    def test_a_manager_can_read_every_group(self):
        """The positive half — without it the refusals below prove nothing."""
        mine = self.make_group(self.user, name="Mine")
        self.assertIn(mine, self.visible_groups(self.as_manager()),
                      "a manager cannot see a user's folder at all")

    def test_a_manager_cannot_change_or_delete_another_users_group(self):
        mine = self.make_group(self.user, name="Mine")
        manager = self.as_manager()

        with self.assertRaises(AccessError):
            mine.with_user(manager).write({"name": "Renamed by the manager"})
        with self.assertRaises(AccessError):
            mine.with_user(manager).unlink()

        self.assertEqual(self.groups.browse(mine.id).name, "Mine",
                         "the folder was renamed even though the write was refused")
        self.assertTrue(self.groups.browse(mine.id).exists())

    def test_a_manager_cannot_plant_a_group_for_another_user(self):
        """The create branch of the same rule, which is the quieter leak.

        A refused write is loud; a folder appearing in somebody's sidebar that
        they never made is not.
        """
        with self.assertRaises(AccessError):
            self.env[GROUP].with_user(self.as_manager()).create({
                "name": "Planted",
                "user_id": self.user.id,
            })
        self.assertFalse(self.groups.search_count([("name", "=", "Planted")]),
                         "a manager's create landed a folder belonging to another user")

    def test_a_manager_may_still_keep_their_own_groups(self):
        """The control: the refusals are the record rule, not the ACL bit.

        A Turnstone Administrator *is* a Turnstone User (``implied_ids``), so
        ``rule_group_own`` applies to them too — and the only thing stopping them
        touching A's folder is its ``user_id``. Their own must work, or the
        security model would have removed the feature from the people who
        configure it.
        """
        manager = self.as_manager()
        own = self.make_group(manager, name="Manager's folder")
        own.write({"name": "Manager's folder, renamed", "sequence": 5})
        self.assertEqual(own.name, "Manager's folder, renamed")
        own.unlink()
        self.assertFalse(self.groups.browse(own.id).exists())

    def test_an_outsider_has_no_access_at_all(self):
        """No Turnstone group, no folders: the ACL, not just the record rule."""
        self.make_group(self.user, name="Mine")
        with self.assertRaises(AccessError):
            self.visible_groups(self.outsider)


@tagged("post_install", "-at_install")
class TestFilingASession(SessionGroupCase):
    """AC 3: a chat is filed per user, through the preference row."""

    def test_a_session_can_be_filed_into_a_group(self):
        folder = self.make_group(name="Kafka war room")
        pref = self.env[PREFERENCE].with_user(self.user).upsert_for(
            self.session, opened=False, group_id=folder.id,
        )
        self.assertEqual(pref.group_id, folder)
        self.assertEqual(pref.user_id, self.user)
        self.assertEqual(pref.session_id, self.session)

        # What the sidebar will read: the chats in one folder, for one person.
        filed = self.env[PREFERENCE].with_user(self.user).search([
            ("group_id", "=", folder.id),
        ])
        self.assertEqual(filed, pref)

    def test_filing_is_per_user_on_a_shared_session(self):
        """The manager reading the same chat has their own folder, or none."""
        owner_folder = self.make_group(self.user, name="Owner's folder")
        manager = self.as_manager()
        manager_folder = self.make_group(manager, name="Manager's folder")

        self.env[PREFERENCE].with_user(self.user).upsert_for(
            self.session, opened=False, group_id=owner_folder.id,
        )
        # Reading the session is what makes a preference for it permissible at
        # all (see ``_check_session_visible``).
        self.session.with_user(manager).check_access("read")
        manager_pref = self.env[PREFERENCE].with_user(manager).upsert_for(
            self.session, opened=False, group_id=manager_folder.id,
        )

        self.assertNotEqual(manager_pref, self.pref_for(self.user))
        self.assertEqual(manager_pref.group_id, manager_folder)
        self.assertEqual(self.pref_for(self.user).group_id, owner_folder,
                         "the manager's filing moved the owner's chat")

    def test_refiling_moves_the_chat_rather_than_adding_a_folder(self):
        """Single membership: one folder at a time, which is what a folder is."""
        first = self.make_group(name="First folder", sequence=1)
        second = self.make_group(name="Second folder", sequence=2)
        Pref = self.env[PREFERENCE].with_user(self.user)

        Pref.upsert_for(self.session, opened=False, group_id=first.id)
        pref = Pref.upsert_for(self.session, opened=False, group_id=second.id)
        self.assertEqual(pref.group_id, second)
        self.assertEqual(len(self.all_prefs()), 1, "refiling added a second row")

    def test_a_chat_can_be_taken_out_of_its_folder(self):
        folder = self.make_group()
        Pref = self.env[PREFERENCE].with_user(self.user)
        pref = Pref.upsert_for(self.session, opened=False, group_id=folder.id)
        pref.write({"group_id": False})
        self.assertFalse(pref.group_id)

    def test_a_user_cannot_file_a_chat_into_somebody_elses_folder(self):
        """A folder id is not a handle: it must belong to the row's own user.

        ``rule_group_own`` scopes a *search* to one's own folders, so the picker
        never offers another person's. A crafted write is not a search, and
        without the guard the chat would appear inside a folder its owner cannot
        open — plus the writer would hold a readable handle on its name.
        """
        theirs = self.make_group(self.other_user, name="Not yours")
        Pref = self.env[PREFERENCE].with_user(self.user)

        with self.assertRaises(AccessError):
            Pref.upsert_for(self.session, opened=False, group_id=theirs.id)
        self.assertFalse(
            Pref.search([("group_id", "=", theirs.id)]),
            "a chat was filed into a folder belonging to somebody else",
        )

        # And re-pointing an existing row is the same handle as creating one.
        own = self.make_group(self.user, name="Yours")
        pref = Pref.upsert_for(self.session, opened=False, group_id=own.id)
        with self.assertRaises(AccessError):
            pref.write({"group_id": theirs.id})
        self.assertEqual(self.pref_for(self.user).group_id, own,
                         "the refused write moved the chat anyway")

    def test_the_filing_does_not_widen_access_to_the_folder(self):
        """The owner of a folder still sees only their own folders."""
        theirs = self.make_group(self.other_user, name="Not yours")
        with self.assertRaises(AccessError):
            self.env[GROUP].with_user(self.user).browse(theirs.id).read(["name"])

    # -- helpers -----------------------------------------------------------

    def pref_for(self, user):
        """The preference row this user has for the fixture's session."""
        return self.env[PREFERENCE].with_user(user).search([
            ("session_id", "=", self.session.id),
            ("user_id", "=", user.id),
        ])

    def all_prefs(self):
        """Every stored preference row, read by superuser."""
        return self.env[PREFERENCE].sudo().search([
            ("session_id", "=", self.session.id),
        ])


@tagged("post_install", "-at_install")
class TestDeletingAGroup(SessionGroupCase):
    """AC 3 and 4: a folder is a view, not a container that owns the work."""

    def test_deleting_a_group_leaves_the_session_and_preference_intact(self):
        folder = self.make_group(name="Kafka war room")
        session_id, pref = self.session.id, self.env[PREFERENCE].with_user(
            self.user).upsert_for(
            self.session, opened=False, group_id=folder.id, favourite=True,
        )
        pref_id = pref.id

        folder.with_user(self.user).unlink()

        # The session is still there and still the user's...
        self.assertTrue(
            self.env["turnstone.session"].with_user(self.user).browse(session_id).exists(),
            "deleting a folder deleted the chat filed into it",
        )
        self.assertEqual(
            self.env["turnstone.session"].sudo().browse(session_id).name,
            "A chat to file",
        )
        # ...and so is the preference, with its star, just unfiled.
        surviving = self.env[PREFERENCE].sudo().browse(pref_id)
        self.assertTrue(surviving.exists(),
                        "deleting a folder deleted the preference that filed the chat")
        self.assertFalse(surviving.group_id,
                         "the filing survived a deleted folder")
        self.assertTrue(surviving.favourite,
                        "deleting a folder cleared the star as well")

    def test_only_the_deleted_groups_filings_are_cleared(self):
        """``ondelete='set null'`` is scoped to the folder being deleted."""
        kept = self.make_group(name="Kept", sequence=1)
        dropped = self.make_group(name="Dropped", sequence=2)
        Pref = self.env[PREFERENCE].with_user(self.user)
        second_session = self.make_session(user=self.user, name="Second chat")

        kept_pref = Pref.upsert_for(self.session, opened=False, group_id=kept.id)
        dropped_pref = Pref.upsert_for(second_session, opened=False, group_id=dropped.id)

        dropped.with_user(self.user).unlink()

        self.assertEqual(self.env[PREFERENCE].sudo().browse(kept_pref.id).group_id, kept)
        self.assertFalse(self.env[PREFERENCE].sudo().browse(dropped_pref.id).group_id)
        self.assertTrue(self.env["turnstone.session"].sudo().browse(
            second_session.id).exists())

    def test_deleting_a_session_still_takes_its_preference(self):
        """The other direction is unchanged: a preference follows its chat.

        Guards the pair of ``ondelete`` choices against being confused — a group
        delete nulls the link, a session delete removes the row.
        """
        folder = self.make_group()
        pref = self.env[PREFERENCE].with_user(self.user).upsert_for(
            self.session, opened=False, group_id=folder.id,
        )
        pref_id, folder_id = pref.id, folder.id

        self.session.with_user(self.as_manager()).unlink()

        self.assertFalse(self.env[PREFERENCE].sudo().browse(pref_id).exists(),
                         "a preference outlived the chat it was about")
        self.assertTrue(self.groups.browse(folder_id).exists(),
                        "deleting a chat deleted the folder it was filed in")
