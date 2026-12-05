"""A schedule rule's form says the scanner is off, and stops saying it when it is on.

THE DEFECT THIS FILE IS THE ACCEPTANCE FOR (OTI-6191)

The schedule scanner (`ir_cron_turnstone_run_schedules`) ships
`active="False"`, deliberately: `data/ir_cron.xml` explains the cost it avoids.
Its own comment promised that "an administrator turns it on when they write the
first one, **and the rule's own form says so**" — and the form said nothing. On
a clean install an administrator wrote a schedule rule, waited past the due
date, and nothing fired: no error, no hint, and the only way to find the missing
step was to read the cron XML.

WHY THE NOTE IS CONDITIONAL

A static paragraph would keep saying "the scanner ships off" after somebody
turned it on, and a note that lies is worse than no note: the next
administrator learns to ignore it. So visibility is driven by
`schedule_scanner_active`, a **non-stored** computed boolean on the rule that
reads the cron row as `sudo()`.

WHY IT HAS TO BE `sudo()`

`ir.cron` is a Settings-only model (`base/security/ir.model.access.csv` grants
it to `base.group_system`), while this form belongs to
`group_turnstone_manager`, who need not have Settings. Reading the cron as the
caller would make the note — or the whole form — disappear for exactly the
people it is for. Case 4 asserts that a Turnstone Administrator without
Settings reads the field anyway.

WHY THE FORM IS READ THROUGH `get_views`

The criterion is a claim about what a person **reading the form** can tell, so
the first case reads the arch through `get_views` — the same RPC the web client
makes — rather than the XML that was written. A note that only exists in the
source file is the defect again in a new place.

WHAT IS NOT HERE

No button, no action, no cron edit, no stored column: this ticket is the field
and the note. Case 5 asserts the schema claim in the schema itself.
"""

from lxml import etree

from odoo.tests import TransactionCase, new_test_user, tagged

RULE_MODEL = "turnstone.automation"
RULE_FORM_XMLID = "turnstone_integration.view_turnstone_automation_form"
SCANNER_CRON_XMLID = "turnstone_integration.ir_cron_turnstone_run_schedules"
TURNSTONE_MANAGER = "turnstone_integration.group_turnstone_manager"

#: The note's own `invisible` expression, spelled as the arch spells it. The
#: criterion is "shown exactly while the scanner is off, and only for a
#: schedule rule"; any other expression is a different claim, so a rewrite of
#: the note has to come back through this file.
NOTE_INVISIBLE = "trigger_type != 'schedule' or schedule_scanner_active"


def _arch(env, user, view_xmlid=RULE_FORM_XMLID):
    """The rule form as `user` receives it, parsed, after group processing."""
    view = env.ref(view_xmlid)
    result = env[RULE_MODEL].with_user(user).get_views([(view.id, "form")])
    return etree.fromstring(result["views"]["form"]["arch"])


def _notes(root):
    """The scanner notes in an arch: every div whose visibility is the note's.

    Found by the field that drives it rather than by its wording, so rewording
    the note does not break the test while removing the field does.
    """
    return [
        div for div in root.xpath("//div[@invisible]")
        if (div.get("invisible") or "").strip() == NOTE_INVISIBLE
    ]


@tagged("standard", "-at_install", "post_install")
class TestScheduleScannerNote(TransactionCase):
    """What an administrator can tell from a schedule rule's form."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env, login="scanner-note-manager",
            name="Scanner Note Manager",
            groups="base.group_user,%s" % TURNSTONE_MANAGER,
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Scanner note connection",
            "base_url": "http://turnstone.invalid:8099",
            "api_token": "not-a-real-token",
            "is_default": True,
        })
        cls.agent = cls.env["turnstone.agent"].create({
            "name": "Scanner note agent",
            "connection_id": cls.connection.id,
            "kind": "interactive",
        })
        cls.rule = cls.env[RULE_MODEL].with_user(cls.manager).create({
            "name": "Scanner note: overdue invoices",
            "trigger_type": "schedule",
            "target_model_id": cls.env["ir.model"]._get("res.partner").id,
            "schedule_date_field": "write_date",
            "prompt_template": "Summarise the overdue invoice.",
            "run_as": "fixed_user",
            "run_as_user_id": cls.manager.id,
            "agent_id": cls.agent.id,
        })

    def _cron(self):
        return self.env.ref(SCANNER_CRON_XMLID)

    def _set_scanner(self, active):
        """Switch the cron, then drop the rule's cached compute.

        The field is non-stored and has no dependencies, so Odoo caches what it
        computed for the rest of the request. In a browser the cron is switched
        in Settings and the form is loaded again by a later request; in one test
        transaction the equivalent is an explicit invalidation.
        """
        self._cron().sudo().write({"active": active})
        self.rule.invalidate_recordset(["schedule_scanner_active"])

    # -- 1. the computed value follows the cron's `active` flag --------------

    def test_the_field_follows_the_scanner_it_is_named_for(self):
        """Off while the cron is off, on after it is switched on — same record.

        This is criterion 5, and the second half is what makes it worth
        anything: a constant `False` would pass the first assertion and leave
        the note lying forever after somebody acted on it.
        """
        self._set_scanner(False)
        self.assertFalse(
            self.rule.schedule_scanner_active,
            "an inactive scanner must read as off",
        )

        self._set_scanner(True)
        self.assertTrue(
            self.rule.schedule_scanner_active,
            "an active scanner must read as on",
        )

        self._set_scanner(False)
        self.assertFalse(
            self.rule.schedule_scanner_active,
            "the field does not follow the cron back to off",
        )

    def test_the_field_names_the_scanner_and_reads_it_as_superuser(self):
        """The xmlid is the scanner, and the read is `sudo()`, not the caller's.

        Two facts one rename or one missing `sudo()` would break, and neither
        is visible on a form: the row this field reads must be the job whose
        code is `_run_due_schedules()`, and a Turnstone Administrator without
        Settings — who cannot read `ir.cron` themselves — must still read the
        boolean the note is decided by.
        """
        cron = self._cron()
        self.assertEqual(
            cron.model_id.model, "turnstone.trigger.schedule",
            "the xmlid resolves to a cron on %s, not the schedule scanner"
            % cron.model_id.model,
        )
        self.assertIn("_run_due_schedules", cron.code or "")

        self._set_scanner(False)
        self.assertFalse(
            self.rule.with_user(self.manager).schedule_scanner_active,
            "a Turnstone Administrator without Settings cannot read the "
            "note's state, so the note can never be shown to them",
        )

    # -- 2. the note is on the form, and its visibility is the two conditions -

    def test_the_form_carries_the_note_and_it_speaks_only_for_schedules(self):
        """The note is on the form, and it says what to do about it.

        Criterion 2: the arch the web client gets names the field that decides,
        hides the note for every trigger that is not `schedule`, and hides it
        again once the scanner is on. The wording is asserted too, because a
        note that does not name the scheduled action is a fact nobody can act
        on — this is the string an administrator searches for under
        Settings › Technical › Scheduled Actions.
        """
        self._set_scanner(False)
        root = _arch(self.env, self.manager)

        self.assertTrue(
            root.xpath("//field[@name='schedule_scanner_active']"),
            "the rule form does not carry the field the note is decided by",
        )
        notes = _notes(root)
        self.assertEqual(
            len(notes), 1,
            "expected exactly one scanner note with invisible=%r, found %s"
            % (NOTE_INVISIBLE, len(notes)),
        )
        text = "".join(notes[0].itertext())
        self.assertIn(
            "Turnstone: fire due automation schedules", text,
            "the note does not name the scheduled action to switch on",
        )
        self.assertIn(
            "Settings", text,
            "the note does not say where the scheduled action lives",
        )
        self.assertEqual(
            notes[0].xpath(".//button"), [],
            "the note carries a button; this ticket is the field and the note",
        )

    def test_the_note_is_hidden_for_every_trigger_that_does_not_schedule(self):
        """A record or webhook rule is never told about a scanner it does not use.

        Asserted through the same expression the client evaluates, because the
        arch cannot answer "for which trigger": `invisible` is evaluated in the
        browser. One trigger that must show it and five that must not.
        """
        self._set_scanner(False)
        expression = _notes(_arch(self.env, self.manager))[0].get("invisible")

        def shown(trigger, scanner_active):
            # The repository's own XML, read as an expression: `eval` here is
            # reading a fixture, not executing input.
            local = {
                "trigger_type": trigger,
                "schedule_scanner_active": scanner_active,
            }
            return not eval(expression, {"__builtins__": {}}, local)  # noqa: S307

        self.assertTrue(shown("schedule", False), "the note is hidden while it matters")
        for trigger in ("record_create", "record_write", "record_create_or_write",
                        "chatter_message", "webhook", "manual"):
            self.assertFalse(
                shown(trigger, False),
                "a %s rule is told about the schedule scanner" % trigger,
            )

    # -- 3. the note is gone once the scanner is on -------------------------

    def test_the_note_is_not_rendered_while_the_scanner_is_active(self):
        """Criterion 3: a note that lies is worse than none.

        The same expression, with the scanner on: `schedule` and active is the
        one combination the note must disappear in, on the same arch that
        carries it.
        """
        self._set_scanner(False)
        expression = _notes(_arch(self.env, self.manager))[0].get("invisible")
        self.assertTrue(
            eval(expression, {"__builtins__": {}},  # noqa: S307
                 {"trigger_type": "schedule", "schedule_scanner_active": True}),
            "the note is still shown for a schedule rule on an active scanner",
        )

        # And the state the expression reads really is `True` on a loaded form,
        # not merely a local in this test: the arch's field is computed from the
        # cron, and the cron is on.
        self._set_scanner(True)
        self.assertTrue(self.rule.schedule_scanner_active)

    # -- 4. no schema change ------------------------------------------------

    def test_the_field_is_not_a_column(self):
        """A schema claim, checked in the schema rather than promised in a comment.

        The module installed (this class only runs after install), and the
        field adds no column: `store` is False and the table has no such column.
        """
        field = self.env[RULE_MODEL]._fields["schedule_scanner_active"]
        self.assertFalse(field.store, "schedule_scanner_active is a stored field")
        self.env.cr.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'turnstone_automation' "
            "AND column_name = 'schedule_scanner_active'"
        )
        self.assertIsNone(
            self.env.cr.fetchone(),
            "the rule table gained a schedule_scanner_active column",
        )
