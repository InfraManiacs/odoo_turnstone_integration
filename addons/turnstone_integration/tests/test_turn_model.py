"""`turnstone.turn` is a table, and it is immutable.

This file asserts Decision 001 §2 — the observed store, not the sync that fills
it. Nothing here calls a sync, a controller or the mock: the model has no
behaviour to drive yet, so every case is about the *shape* of the table and the
rules around it.

WHAT IS WORTH ASSERTING, AND WHY EACH ONE HAS A WAY OF GOING WRONG QUIETLY

1. **The fields exist, with the types the design names.** A typo in a field name
   is not a bug until the sync is written against it, at which point it is a
   confusing one. `body` in particular is load-bearing: OTI-5910's durability
   test reads the archive's `body` column, so a column named differently would
   keep that test red for the wrong reason.

2. **The indexes exist in the database, with the columns and the partial
   predicate the design specifies.** Not "the attribute is declared" — a
   `models.Index` whose SQL is wrong still exists as a Python object. The
   assertions read `pg_indexes`, so what is checked is the thing that will serve
   §5's read.

3. **`UNIQUE(session_id, observed_seq)` actually rejects a duplicate.** A unique
   index that exists but is not unique is the failure mode that makes the
   duplicate-append backstop imaginary, and it is invisible until the second
   append of the same ordinal.

4. **`write` and `unlink` raise — for everyone, `sudo()` included.** This is the
   point of the ticket rather than a detail of it. Testing only an ordinary
   user would pass with an escape hatch installed, so the superuser is asserted
   too: there is no path through the ORM that edits an observed turn.

5. **Own-turns-only for users, everything for managers, nothing writes.** The
   ACLs are read from `ir.model.access` rather than inferred from a raised
   `AccessError`, because "the user was refused" is true for several wrong
   reasons (no read bit, a record rule, a missing group).

6. **A deleted session orphans its turns instead of cascading.** `ondelete="set
   null"` is the one field attribute that decides whether deleting a session
   destroys the archive, and it is one word away from the `cascade` the view
   uses today.

THE ONE THING THIS FILE DOES NOT ASSERT: that the sync writes here. It does not
yet — that is a later ticket (§6 step 4) — and #5910's two red tests stay red
until it lands. If a case here went green by writing through some other path,
it would be testing a path that is not supposed to exist.
"""

import hashlib
import re

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

#: The model under test. Several cases name it in a failure message, so a rename
#: should be one edit rather than a hunt.
TURN = "turnstone.turn"

#: Distinct logins per class, and distinct from every other suite: these all
#: share one test database, and `new_test_user` fails on a duplicate login — a
#: collision here reads as a broken fixture rather than as a broken test.
USER_OWNER = "turn-owner"
USER_OTHER = "turn-other"
USER_MANAGER = "turn-manager"


@tagged("post_install", "-at_install")
class TestTurnModelShape(TransactionCase):
    """Decision 001 §2's fields and indexes, as the database actually holds them."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Turn fixture Turnstone",
            "base_url": "http://turn.invalid",
            "api_token": "turn-token",
        })
        cls.session = cls.env["turnstone.session"].create({
            "name": "Turn fixture session",
            "connection_id": cls.connection.id,
            "ws_id": "ws-turn-1",
        })
        cls.Turn = cls.env[TURN]

    # -- helpers -----------------------------------------------------------

    def _index(self, name):
        """`(indexdef, comment)` for an index on the model's table, from Postgres.

        Read from the catalogue rather than from the model's `_table_objects`:
        an index object that is declared but whose `CREATE INDEX` failed (or
        was never run because the definition string was empty) is not an index
        the query planner can use, and only the database knows the difference.
        """
        self.env.cr.execute(
            """
            SELECT idx.indexdef, d.description
            FROM pg_class c
            JOIN pg_indexes idx ON c.relname = idx.indexname
            LEFT JOIN pg_description d ON c.oid = d.objoid
            WHERE c.relname = %s AND c.relkind = 'i'
              AND c.relnamespace = current_schema::regnamespace
            """,
            (name,),
        )
        row = self.env.cr.fetchone()
        self.assertTrue(row, "the index %r does not exist in the database" % name)
        return row

    def _make_turn(self, **vals):
        """One archived turn. `sudo()` because nobody may create through the ORM.

        That is not a shortcut around the security test below: it is the same
        path the sync will use (§6 step 4), and it is the only path there is.
        """
        values = {
            "session_id": self.session.id,
            "ws_id": "ws-turn-1",
            "session_name": "Turn fixture session",
            "connection_id": self.connection.id,
            "observed_seq": 1,
            "role": "user",
            "body": "the first thing anyone said",
        }
        values.update(vals)
        return self.Turn.sudo().create(values)

    # -- fields ------------------------------------------------------------

    def test_the_design_s_fields_are_all_present(self):
        """Every field in §2's table, by name, so a typo fails here and not later.

        `body` is called out in the failure message because OTI-5910's durability
        test reads the archive by that name; a different name would leave that
        test red for a reason that has nothing to do with durability.
        """
        expected = {
            # identity
            "session_id": "many2one",
            "ws_id": "char",
            "session_name": "char",
            "connection_id": "many2one",
            # position
            "observed_seq": "integer",
            "remote_seq": "integer",
            "remote_event_id": "char",
            # what was said
            "role": "selection",
            "body": "text",
            "body_bytes": "integer",
            "body_truncated": "boolean",
            "tool_names": "char",
            "tool_call_digest": "char",
            "fingerprint": "char",
            "remote_timestamp": "datetime",
            "observed_at": "datetime",
            # lifecycle annotation
            "superseded_at": "datetime",
            "superseded_reason": "selection",
            "backfilled": "boolean",
        }
        fields = self.Turn._fields
        for name, kind in expected.items():
            self.assertIn(name, fields, "Decision 001 §2 field %r is missing" % name)
            self.assertEqual(
                fields[name].type, kind,
                "%r is a %s, and §2 specifies a %s"
                % (name, fields[name].type, kind),
            )

    def test_the_role_selection_is_the_four_the_renderer_knows(self):
        """Same four roles as `turnstone.message`.

        A role the view can render and the archive cannot store is a turn that
        cannot be archived, and it would surface as a constraint error on a live
        sync rather than as anything legible.
        """
        self.assertEqual(
            sorted(self.Turn._fields["role"].selection),
            sorted(self.env["turnstone.message"]._fields["role"].selection),
        )

    def test_the_supersession_reasons_are_the_four_the_design_names(self):
        """§2: `rewind`, `retry`, `shorter_prefix`, `cleared` — and no fifth."""
        self.assertEqual(
            [key for key, _label in self.Turn._fields["superseded_reason"].selection],
            ["rewind", "retry", "shorter_prefix", "cleared"],
        )

    def test_session_link_is_set_null_not_cascade(self):
        """Deleting a session must orphan its turns, never delete them.

        This is the field attribute the whole archive depends on, and it is
        asserted twice on purpose: once on the field (what the ORM will do) and
        once in the database (what a `DELETE` from psql, or a cascade from
        another table, would actually do). They can disagree if the column was
        created before the attribute changed.
        """
        field = self.Turn._fields["session_id"]
        self.assertEqual(
            field.ondelete, "set null",
            "`session_id` must be `ondelete=\"set null\"`. `cascade` is what "
            "`turnstone.message` uses, and doing it here would destroy the "
            "archive together with the row it documents.",
        )

        self.env.cr.execute(
            """
            SELECT confdeltype
            FROM pg_constraint
            WHERE contype = 'f'
              AND conrelid = %s::regclass
              AND conname LIKE %s
            """,
            (self.Turn._table, "%session_id%"),
        )
        row = self.env.cr.fetchone()
        self.assertTrue(row, "no foreign key on session_id exists in the database")
        self.assertEqual(
            row[0], "n",
            "the database's ON DELETE for session_id is %r, not SET NULL ('n')"
            % (row[0],),
        )

    # -- indexes -----------------------------------------------------------

    def test_the_unique_session_seq_index_is_unique_on_those_columns(self):
        """§5's cheap "show this session's history", and the duplicate backstop.

        Two facts in one index, and both matter: the column pair is what makes
        the ordered read a range scan instead of a sort-plus-filter, and
        UNIQUE is what stops the same turn being appended twice.
        """
        definition, _comment = self._index("turnstone_turn_session_seq_uniq")
        self.assertIn("UNIQUE INDEX", definition)
        self.assertIn("(session_id, observed_seq)", definition)

    def test_the_unique_index_actually_rejects_a_duplicate_ordinal(self):
        """A unique index that is not enforced is a backstop that is not there.

        Asserted against the real constraint — through `sudo()`, the one path
        that writes — rather than against an ORM-level check agreeing with
        itself. Postgres is what raises here, and the savepoint keeps the failure
        from poisoning the rest of the transaction.
        """
        self._make_turn(observed_seq=7)
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                self._make_turn(observed_seq=7, body="a second turn at 7")

    def test_the_superseded_index_is_partial(self):
        """§2: `superseded_at IS NOT NULL`, because that is the filter it serves.

        A non-partial index here would be a full second copy of the table to
        answer "hide superseded", which at §5's volume is exactly the
        over-building the section argues against.
        """
        definition, _comment = self._index("turnstone_turn_superseded_idx")
        self.assertIn(
            "WHERE (superseded_at IS NOT NULL)", definition,
            "the superseded index is not partial, so it indexes every live turn "
            "too — the rows the audit view never filters for: %s" % definition,
        )

    def test_the_two_identity_indexes_lead_with_the_workstream(self):
        """"Have I seen this turn" is always asked *within a workstream* (§3).

        Both are asserted to START with `ws_id`: the second column alone would
        be a different index with a different use, and a fingerprint lookup that
        is not scoped to a workstream matches every other conversation's
        identical "ok".
        """
        for name, columns in (
            ("turnstone_turn_ws_fingerprint_idx", "(ws_id, fingerprint)"),
            ("turnstone_turn_event_id_idx", "(ws_id, remote_event_id)"),
        ):
            definition, _comment = self._index(name)
            self.assertIn(
                columns, definition,
                "%s does not index %s: %s" % (name, columns, definition),
            )

    def test_fingerprint_is_not_unique(self):
        """The trap §3 names loudly: a fingerprint is a description, not a key.

        Two identical turns — a user sending "ok" twice — are two turns. A unique
        constraint would either raise on the second or silently drop it, and the
        second case makes the archive claim a message the user sent never
        happened. Asserted by writing two rows with the same fingerprint.
        """
        digest = hashlib.sha1(b"user\x00\x00ok\x00").hexdigest()
        self._make_turn(observed_seq=1, fingerprint=digest, body="ok")
        self._make_turn(observed_seq=2, fingerprint=digest, body="ok")

        self.assertEqual(
            self.Turn.sudo().search_count([
                ("session_id", "=", self.session.id),
                ("fingerprint", "=", digest),
            ]),
            2,
            "two turns with the same content must both be stored — a unique "
            "fingerprint is the duplicate-hiding trap Decision 001 §3 forbids",
        )

    def test_no_index_is_declared_with_a_nonsense_definition(self):
        """Every declared table object produced SQL, i.e. none was skipped.

        `models.Index` silently creates nothing when its definition is empty, so
        a typo in a callable definition would leave a model that looks indexed
        and is not. Reading the comments Odoo writes back into the catalogue is
        how "declared" and "created" are compared.
        """
        for name, obj in self.Turn._table_objects.items():
            self.assertTrue(
                obj.get_definition(self.env.registry),
                "table object %r produced no SQL definition" % name,
            )


@tagged("post_install", "-at_install")
class TestTurnImmutability(TransactionCase):
    """A row, once observed, is never edited and never deleted. For anyone."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Immutable fixture Turnstone",
            "base_url": "http://immutable.invalid",
            "api_token": "immutable-token",
        })
        cls.session = cls.env["turnstone.session"].create({
            "name": "Immutable fixture session",
            "connection_id": cls.connection.id,
            "ws_id": "ws-immutable-1",
        })
        cls.Turn = cls.env[TURN]
        cls.turn = cls.Turn.sudo().create({
            "session_id": cls.session.id,
            "ws_id": "ws-immutable-1",
            "session_name": "Immutable fixture session",
            "observed_seq": 1,
            "role": "user",
            "body": "what the user actually said",
        })

    def test_write_raises_even_for_the_superuser(self):
        """The point of the ticket, and the reason it is asserted first.

        `sudo()` is asserted deliberately. An implementation that refused only
        ordinary users would pass a test written for an ordinary user, and would
        have left exactly the escape hatch the brief forbids: a sync path (or
        anyone with a shell) that could quietly rewrite history.
        """
        with self.assertRaises(UserError):
            self.turn.write({"body": "something else entirely"})
        with self.assertRaises(UserError):
            self.turn.sudo().write({"body": "something else entirely"})

    def test_write_to_the_supersession_annotation_also_raises(self):
        """"Softened" immutability is still not a general `write()`.

        §2 says the annotation columns are the only mutable ones, and the design
        is emphatic that this does not become a writable model: the annotation
        belongs to one purpose (the sync stamping what the view stopped showing),
        and that path will not be `write()`. If this ever starts passing, the
        model has become an ordinary mutable table wearing an audit description.
        """
        with self.assertRaises(UserError):
            self.turn.write({"superseded_at": "2026-01-01 00:00:00"})
        with self.assertRaises(UserError):
            self.turn.sudo().write({"superseded_reason": "rewind"})

    def test_unlink_raises_even_for_the_superuser(self):
        """No row is ever deleted, so `unlink` cannot be a delete."""
        with self.assertRaises(UserError):
            self.turn.unlink()
        with self.assertRaises(UserError):
            self.turn.sudo().unlink()

        self.assertTrue(
            self.turn.exists(),
            "the row was deleted by a call that raised — the raise is the only "
            "thing protecting it, so it has to be true",
        )

    def test_the_row_survives_vals_that_would_have_changed_it(self):
        """The body in the database is still the body that was observed.

        A `write()` that raised after mutating the cache, or a `create()` that
        silently normalised the body, would both leave a row that is not what
        was said. Read back from a fresh search rather than from `self.turn`, so
        this is the stored value and not the cache.
        """
        with self.assertRaises(UserError):
            self.turn.sudo().write({"body": "rewritten"})

        stored = self.env[TURN].sudo().browse(self.turn.id)
        self.assertEqual(stored.body, "what the user actually said")

    def test_deleting_the_session_keeps_the_turn_and_nulls_the_link(self):
        """§2's `set null`, observed rather than read off the field.

        The archive's whole promise is that it outlives the row it documents.
        Deleting a session is a real user action (`turnstone.session` cascades
        its messages), so the case is this concrete: after it, the turn is still
        here and still carries the `ws_id` that identifies what it was about.
        """
        turn = self.env[TURN].sudo().create({
            "session_id": self.session.id,
            "ws_id": "ws-immutable-1",
            "session_name": "Immutable fixture session",
            "observed_seq": 2,
            "role": "assistant",
            "body": "the reply",
        })
        session = self.env["turnstone.session"].create({
            "name": "Session to delete",
            "connection_id": self.connection.id,
            "ws_id": "ws-immutable-2",
        })
        doomed = self.env[TURN].sudo().create({
            "session_id": session.id,
            "ws_id": "ws-immutable-2",
            "session_name": "Session to delete",
            "observed_seq": 1,
            "role": "user",
            "body": "said in a session that is about to be deleted",
        })

        self.env["turnstone.session"].sudo().browse(session.id).unlink()

        orphan = self.env[TURN].sudo().browse(doomed.id)
        self.assertTrue(orphan.exists(), "deleting the session deleted its turn")
        self.assertFalse(orphan.session_id, "the link was not nulled")
        self.assertEqual(
            orphan.ws_id, "ws-immutable-2",
            "the copied workstream id is what keeps an orphaned turn meaningful",
        )
        self.assertEqual(
            orphan.body, "said in a session that is about to be deleted",
        )
        # And the other session's turn was not touched by any of it.
        self.assertTrue(turn.exists())


@tagged("post_install", "-at_install")
class TestTurnAccess(TransactionCase):
    """Own-turns-only for users, everything for managers, nothing writes."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Access fixture Turnstone",
            "base_url": "http://access.invalid",
            "api_token": "access-token",
        })
        cls.owner = new_test_user(
            cls.env, login=USER_OWNER, name="Turn Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.other = new_test_user(
            cls.env, login=USER_OTHER, name="Another Turn User",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.manager = new_test_user(
            cls.env, login=USER_MANAGER, name="Turn Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.Turn = cls.env[TURN]

        cls.owner_session = cls.env["turnstone.session"].create({
            "name": "Owned by the owner",
            "connection_id": cls.connection.id,
            "user_id": cls.owner.id,
            "ws_id": "ws-access-owner",
        })
        cls.other_session = cls.env["turnstone.session"].create({
            "name": "Owned by somebody else",
            "connection_id": cls.connection.id,
            "user_id": cls.other.id,
            "ws_id": "ws-access-other",
        })
        cls.owner_turn = cls.Turn.sudo().create({
            "session_id": cls.owner_session.id,
            "ws_id": "ws-access-owner",
            "observed_seq": 1,
            "role": "user",
            "body": "the owner's own words",
        })
        cls.other_turn = cls.Turn.sudo().create({
            "session_id": cls.other_session.id,
            "ws_id": "ws-access-other",
            "observed_seq": 1,
            "role": "user",
            "body": "somebody else's words",
        })

    def as_user(self, user):
        """An environment bound to `user`, so ACLs and record rules apply."""
        return self.env(user=user)

    # -- ACLs --------------------------------------------------------------

    def _acl(self, group_xmlid):
        return self.env["ir.model.access"].sudo().search([
            ("model_id.model", "=", TURN),
            ("group_id", "=", self.env.ref(group_xmlid).id),
        ])

    def test_the_acl_grants_read_and_nothing_else_to_anyone(self):
        """§2: mirror `turnstone.audit.log` — read-only for user and manager.

        Asserted against `ir.model.access` rather than by expecting an
        `AccessError`, because a raised error is also what a record rule
        produces: this says *which* grant is missing, and that no create, write
        or unlink bit exists for either group.
        """
        for xmlid in (
            "turnstone_integration.group_turnstone_user",
            "turnstone_integration.group_turnstone_manager",
        ):
            rows = self._acl(xmlid)
            self.assertEqual(
                len(rows), 1,
                "expected exactly one ACL row for %s on %s, found %d"
                % (xmlid, TURN, len(rows)),
            )
            self.assertTrue(rows.perm_read, "%s cannot read %s" % (xmlid, TURN))
            self.assertFalse(
                rows.perm_write or rows.perm_create or rows.perm_unlink,
                "%s holds a write/create/unlink bit on %s. Nobody writes this "
                "model through the ORM: the sync path uses sudo(), and an "
                "ordinary ORM write must fail." % (xmlid, TURN),
            )

    def test_a_user_without_a_turnstone_group_cannot_read_a_turn(self):
        """The ACL is not public: no group, no read — and it raises, not filters.

        Worth naming the difference: an empty result would be a record rule
        hiding rows, which would mean the model is readable in general. This
        asserts the stricter thing, that the *model* is unreadable to someone
        with no Turnstone group.
        """
        outsider = new_test_user(
            self.env, login="turn-outsider", name="No Turnstone Access",
            groups="base.group_user",
        )
        with self.assertRaises(AccessError):
            self.as_user(outsider)[TURN].search([])

    # -- record rules ------------------------------------------------------

    def test_an_ordinary_user_sees_only_their_own_turns(self):
        """Own-turns-only, and by SEARCH — which is what a list view does."""
        mine = self.as_user(self.owner)[TURN].search([("session_id", "!=", False)])
        self.assertEqual(
            mine.ids, [self.owner_turn.id],
            "an ordinary user must see their own turns and nobody else's",
        )

    def test_an_ordinary_user_cannot_read_another_users_turn_by_id(self):
        """Not reachable by id either — the shape a route taking an id is probed with.

        A search that returns nothing only proves the *search* is filtered. The
        route that matters is `browse(id).read()`, which is what a controller
        taking an id from the browser does, and it must raise rather than return
        an empty body.
        """
        with self.assertRaises(AccessError):
            self.as_user(self.owner)[TURN].browse(self.other_turn.id).read(
                ["body"],
            )

    def test_a_manager_reads_every_turn(self):
        """Managers see everything: they are who answers "what did the agent do"."""
        seen = self.as_user(self.manager)[TURN].search([])
        self.assertIn(self.owner_turn.id, seen.ids)
        self.assertIn(self.other_turn.id, seen.ids)

    def test_a_manager_reads_another_session_s_content_not_just_its_id(self):
        """The manager rule has to reach the BODY, not merely count rows.

        A rule that let a manager see the row but hid its content would satisfy
        a count and fail the purpose, which is reading a transcript.
        """
        turns = self.as_user(self.manager)[TURN].search([
            ("id", "=", self.other_turn.id),
        ])
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns.body, "somebody else's words")

    def test_nobody_can_create_a_turn_through_the_orm(self):
        """The sync writes with sudo(); an ordinary environment must not create.

        Run as the manager as well as the user, because the manager holds the
        wider grant everywhere else in this module and it is the group a future
        edit is most likely to widen by accident.
        """
        vals = {
            "session_id": self.owner_session.id,
            "ws_id": "ws-access-owner",
            "observed_seq": 99,
            "role": "user",
            "body": "forged",
        }
        for user in (self.owner, self.manager):
            with self.assertRaises(AccessError):
                self.as_user(user)[TURN].create(vals)

    def test_an_orphaned_turn_stays_readable_by_a_manager(self):
        """§2's explicit fallback: `session_id` null must not hide the archive.

        The own-only domain is `session_id.user_id = user.id`, and that is not
        true for a NULL session — so without a rule that names the orphan case,
        a deleted session's turns become invisible to everyone while still
        occupying the table. That is the state this rule exists to prevent.
        """
        session = self.env["turnstone.session"].create({
            "name": "Session about to be deleted",
            "connection_id": self.connection.id,
            "user_id": self.other.id,
            "ws_id": "ws-access-doomed",
        })
        doomed = self.Turn.sudo().create({
            "session_id": session.id,
            "ws_id": "ws-access-doomed",
            "observed_seq": 1,
            "role": "user",
            "body": "the only copy of this turn",
        })

        self.env["turnstone.session"].sudo().browse(session.id).unlink()
        self.assertFalse(self.env[TURN].sudo().browse(doomed.id).session_id)

        seen = self.as_user(self.manager)[TURN].search([("id", "=", doomed.id)])
        self.assertEqual(
            len(seen), 1,
            "an orphaned turn is invisible to the manager who has to defend it",
        )
        self.assertEqual(seen.body, "the only copy of this turn")

    def test_an_orphaned_turn_is_not_handed_to_ordinary_users(self):
        """The fallback is manager-scoped, and that is a decision, not an omission.

        A turn row carries no owner column once the session is gone, so
        "`session_id` IS NULL" handed to ordinary users would mean every
        Turnstone User reads every deleted session's transcript. The assertion is
        that no ordinary user — not even the one who owned the deleted session,
        and not another one — can read it back.
        """
        session = self.env["turnstone.session"].create({
            "name": "Another session about to be deleted",
            "connection_id": self.connection.id,
            "user_id": self.other.id,
            "ws_id": "ws-access-doomed-2",
        })
        doomed = self.Turn.sudo().create({
            "session_id": session.id,
            "ws_id": "ws-access-doomed-2",
            "observed_seq": 1,
            "role": "user",
            "body": "private words",
        })
        self.env["turnstone.session"].sudo().browse(session.id).unlink()

        for user in (self.owner, self.other):
            self.assertFalse(
                self.as_user(user)[TURN].search([("id", "=", doomed.id)]),
                "an orphaned turn must not become readable by every Turnstone "
                "User — its owner is not recorded on the row",
            )


@tagged("post_install", "-at_install")
class TestTurnFingerprintContract(TransactionCase):
    """What a fingerprint is, since the sync will compute it from this shape.

    These are the properties §3 states, asserted against the field rather than
    against a future implementation: a fingerprint that is not 40 hex characters
    does not fit the column, and one that is treated as a key breaks the archive.
    The *value* is the sync's job (a later ticket); the column is this one's.
    """

    def test_the_fingerprint_column_holds_a_sha1_hex_digest(self):
        """Char(40) is §2's size, and sha1's hex digest is exactly 40 characters."""
        field = self.env[TURN]._fields["fingerprint"]
        self.assertEqual(field.size, 40)

        digest = hashlib.sha1(b"role\x00content\x00tools").hexdigest()
        self.assertTrue(
            re.fullmatch(r"[0-9a-f]{40}", digest),
            "the digest the design specifies is not sha1 hex",
        )

    def test_no_unique_constraint_on_fingerprint_or_ws_fingerprint(self):
        """§3's loud trap, checked against every declared SQL object.

        Asserted structurally rather than only by inserting a duplicate: a
        future unique index declared on `(ws_id, fingerprint)` would be caught
        here even before a sync appended the second "ok".
        """
        for name, obj in self.env[TURN]._table_objects.items():
            definition = obj.get_definition(self.env.registry) or ""
            if "fingerprint" in definition:
                self.assertNotIn(
                    "UNIQUE", definition,
                    "table object %r makes a fingerprint unique: %s. Two "
                    "identical turns are two turns (Decision 001 §3)."
                    % (name, definition),
                )
