"""The automation user is settable, and the setting is the one the launch reads.

`turnstone.automation._automation_user()` refuses every `run_as =
automation_user` run when `turnstone_integration.automation_user_id` is not
set — deliberately, because falling back to the superuser would make every
unattended run pass every check and leave the audit trail naming nobody. That
refusal is correct and stays. What was missing was any way to satisfy it: the
error told an administrator to "set the automation user in the Turnstone
settings" and the settings form had no such field.

This file is that setting's acceptance:

1. the field exists, is on the settings form, and writes **the same**
   `ir.config_parameter` key `_automation_user()` reads — a second key is a
   setting that looks saved and is read by nothing, so the key is asserted from
   both ends rather than from the field's own declaration;
2. saving it validates the person against the agent their rules use, and
   names them when they cannot — a wrong identity must be refused where
   somebody is looking at the form, not discovered by a cron failing at 03:00;
3. with it set, a `run_as = automation_user` rule launches for real: one
   workstream on the mock, and the session attributed to that user;
4. clearing it does not resurrect a fallback: `_automation_user()` refuses
   again, and refuses the same way.

The launch case goes over real HTTP to the mock Turnstone that
`scripts/test-odoo.sh` starts, through `TurnstoneTransactionCase`, whose
`setUpClass` pins `urllib.request.urlopen` to the mock's authority. "One run"
is asserted on Odoo's row and "one workstream" on the mock's own state, because
a recorded run would be true even if two workstreams existed.
"""

from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from .common import TurnstoneTransactionCase

#: The key the launch reads (`turnstone_automation._automation_user`) and the
#: key the setting must write. Spelled once, here, so a typo in either place
#: fails a test instead of shipping a setting connected to nothing.
AUTOMATION_USER_PARAM = "turnstone_integration.automation_user_id"

TURNSTONE_USER = "turnstone_integration.group_turnstone_user"


@tagged("post_install", "-at_install")
class TestAutomationUserSetting(TurnstoneTransactionCase):
    """The settings entry, its validation, and the launch it unblocks."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.automation_user = new_test_user(
            cls.env,
            login="turnstone-automation-user",
            name="Turnstone Automation Robot",
            groups="base.group_user,%s" % TURNSTONE_USER,
        )
        #: A user with no Turnstone group at all: they could never start a
        #: session, so they must be refused as the automation identity.
        cls.no_turnstone = new_test_user(
            cls.env,
            login="turnstone-automation-outsider",
            name="Turnstone Automation Outsider",
            groups="base.group_user",
        )
        #: A group this test owns, so the agent restriction is built here and
        #: cannot be satisfied by a group the fixture's users happen to carry.
        cls.privileged_group = cls.env["res.groups"].create({
            "name": "Automation Agent Operators",
        })

    def setUp(self):
        super().setUp()
        # The parameter is deployment-wide, so a case must not inherit the
        # previous one's identity. Clearing removes the row.
        self.env["ir.config_parameter"].sudo().set_param(AUTOMATION_USER_PARAM, "")

    # -- fixtures ----------------------------------------------------------

    def _settings(self, **vals):
        return self.env["res.config.settings"].create(vals)

    def _save(self, user, **vals):
        """Save the settings form with `user` as the automation identity."""
        settings = self._settings(turnstone_automation_user_id=user.id, **vals)
        settings.set_values()
        return settings

    def _param(self):
        return self.env["ir.config_parameter"].sudo().get_param(
            AUTOMATION_USER_PARAM,
        )

    def _rule_as_automation_user(self, agent=None, **vals):
        defaults = {
            "name": "Automation user rule",
            "company_id": self.env.company.id,
            "agent_id": (agent or self.agent).id,
            "trigger_type": "manual",
            "prompt_template": "Summarise today's queue.",
            "run_as": "automation_user",
        }
        defaults.update(vals)
        return self.env["turnstone.automation"].create(defaults)

    def _restricted_agent(self, group):
        return self.make_agent(
            name="Restricted automation agent",
            group_ids=[(6, 0, [group.id])],
        )

    # -- 1. the field, and the key it writes -------------------------------

    def test_the_field_is_on_the_settings_form(self):
        """A setting nobody can reach is the bug this ticket exists to fix."""
        arch = self.env.ref(
            "turnstone_integration.res_config_settings_view_form",
        ).arch
        self.assertIn(
            'name="turnstone_automation_user_id"', arch,
            "the Automation User field must be rendered on the settings form",
        )

    def test_the_field_is_bound_to_the_key_the_launch_reads(self):
        """The declaration, read from the field itself rather than by name."""
        field = self.env["res.config.settings"]._fields["turnstone_automation_user_id"]
        self.assertEqual(field.type, "many2one")
        self.assertEqual(field.comodel_name, "res.users")
        self.assertEqual(
            field.config_parameter, AUTOMATION_USER_PARAM,
            "the setting must write the key _automation_user() reads, or it is "
            "a setting that looks saved and is read by nothing",
        )

    def test_saving_the_setting_writes_the_parameter(self):
        self._save(self.automation_user)
        self.assertEqual(self._param(), str(self.automation_user.id))

    def test_automation_user_returns_the_saved_user(self):
        """Both ends of the same key: what is written is what is read."""
        self._save(self.automation_user)
        rule = self._rule_as_automation_user()
        self.assertEqual(
            rule._automation_user(), self.automation_user.sudo(),
            "the launch must resolve the identity the settings form saved",
        )

    def test_clearing_the_setting_removes_the_parameter(self):
        self._save(self.automation_user)
        settings = self._settings(turnstone_automation_user_id=False)
        settings.set_values()
        self.assertFalse(self._param(), "cleared means the row is gone")

    # -- 2. saving validates who they are ----------------------------------

    def test_a_user_outside_the_turnstone_group_is_refused_by_name(self):
        with self.assertRaises(UserError) as caught:
            self._save(self.no_turnstone)
        self.assertIn(self.no_turnstone.name, str(caught.exception),
                      "a refusal must name the person, or it cannot be acted on")

    def test_the_refused_user_is_not_stored(self):
        """A save that raises must not leave the parameter half-written."""
        self._save(self.automation_user)
        with self.assertRaises(UserError):
            self._save(self.no_turnstone)
        self.assertEqual(
            self._param(), str(self.automation_user.id),
            "the previous, working identity stays in place",
        )

    def test_a_user_who_cannot_use_the_rules_agent_is_refused(self):
        """The agent's own group restriction is the check a launch makes."""
        restricted = self._restricted_agent(self.privileged_group)
        rule = self._rule_as_automation_user(agent=restricted)

        with self.assertRaises(UserError) as caught:
            self._save(self.automation_user)

        message = str(caught.exception)
        self.assertIn(self.automation_user.name, message)
        self.assertIn(rule.name, message,
                      "the refusal must say which rule could never run")
        self.assertIn(restricted.name, message,
                      "and which agent the person is not allowed to use")

    def test_a_user_who_is_in_the_agents_group_is_accepted(self):
        """The same restriction, satisfied: not a blanket refusal."""
        restricted = self._restricted_agent(self.privileged_group)
        self._rule_as_automation_user(agent=restricted)
        self.automation_user.group_ids = [(4, self.privileged_group.id)]

        self._save(self.automation_user)
        self.assertEqual(self._param(), str(self.automation_user.id))

    def test_a_user_outside_the_rules_company_is_refused(self):
        other = self.env["res.company"].create({"name": "Other Co (automation user)"})
        other_connection = self.make_connection(
            name="Other Co mock", company_id=other.id,
        )
        other_agent = self.make_agent(
            name="Other Co agent", connection_id=other_connection.id,
        )
        rule = self._rule_as_automation_user(agent=other_agent, company_id=other.id)

        with self.assertRaises(UserError) as caught:
            self._save(self.automation_user)
        message = str(caught.exception)
        self.assertIn(self.automation_user.name, message)
        self.assertIn(rule.name, message)

    # -- 3. the rule launches once it is configured ------------------------

    def test_a_run_as_automation_user_rule_launches_once_configured(self):
        self._save(self.automation_user)
        rule = self._rule_as_automation_user()

        run = rule._launch_for_record(idempotency_key="evt-automation-user")
        self.assertEqual(run.state, "queued", run.error)
        self.assertTrue(run.session_id, "the run must name the session it will use")
        self.assertEqual(
            run.session_id.user_id, self.automation_user,
            "the session, and every record rule on it, belongs to the "
            "automation user",
        )

        self.env["turnstone.automation"]._deliver_pending()

        self.assertEqual(run.state, "done", run.error)
        workstreams = self.mock.workstreams()
        self.assertEqual(len(workstreams), 1, "exactly one workstream, made once")
        self.assertEqual(
            [m["content"] for m in workstreams[0]["messages"] if m["role"] == "user"],
            ["Summarise today's queue."],
        )

    def test_unconfigured_it_still_refuses_rather_than_running_as_root(self):
        """The refusal this ticket makes satisfiable is never removed.

        And it must be *shown*. Odoo 19's `_()` reads a local named `user` out
        of the caller's frame to find the language, so a refusal whose frame
        holds `user = None` raises `TypeError` instead and the run records that
        instead of the sentence an administrator needs.
        """
        rule = self._rule_as_automation_user()

        run = rule._launch_for_record(idempotency_key="evt-unconfigured")

        self.assertEqual(run.state, "failed")
        self.assertIn(
            "Set the automation user in the Turnstone settings", run.error,
            "the refusal must be the message that says what to do, not a "
            "TypeError from the frame walk `_()` does",
        )
        self.assertEqual(self.mock.workstreams(), [],
                         "a refused launch must make no remote call")
        with self.assertRaisesRegex(UserError, "Turnstone settings"):
            rule._automation_user()

    def test_clearing_the_setting_restores_the_refusal(self):
        """Configured, launched, then cleared: the next launch refuses again."""
        self._save(self.automation_user)
        rule = self._rule_as_automation_user()
        launched = rule._launch_for_record(idempotency_key="evt-before-clear")
        self.assertEqual(launched.state, "queued", launched.error)
        self.env["turnstone.automation"]._deliver_pending()
        self.assertEqual(launched.state, "done", launched.error)

        self._settings(turnstone_automation_user_id=False).set_values()

        refused = rule._launch_for_record(idempotency_key="evt-after-clear")
        self.assertEqual(refused.state, "failed")
        self.assertIn("Set the automation user in the Turnstone settings", refused.error)
