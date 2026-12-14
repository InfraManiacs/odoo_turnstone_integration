from odoo import _, api, fields, models
from odoo.exceptions import UserError


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    turnstone_connection_id = fields.Many2one(
        "turnstone.connection",
        string="Default Turnstone Server",
        config_parameter="turnstone_integration.default_connection_id",
        help="Used for new chat sessions when the user does not pick one.",
    )
    turnstone_automation_user_id = fields.Many2one(
        "res.users",
        string="Automation User",
        config_parameter="turnstone_integration.automation_user_id",
        help="The identity an automation run is made under when its rule's Run "
             "As is 'The automation user'. A cron or a webhook has no user of "
             "its own, so this is who such a run is attributed to, and whose "
             "access every permission check uses: the agent's groups, the "
             "server's allowed groups and the session's record rules.\n\n"
             "Leave it empty and a run that asks for it is refused rather than "
             "falling back to the superuser. A user who cannot use the agent a "
             "rule points at is refused when this is saved, because the failure "
             "would otherwise only show up as a run failing unattended.",
    )
    turnstone_default_automation_user_id = fields.Many2one(
        "res.users",
        string="Default Automation User",
        config_parameter="turnstone_integration.automation_user_id",
        help="Second settings entry for the same storage key. This field is "
             "validated on save and refuses an inactive or missing user.",
    )
    turnstone_poll_interval = fields.Integer(
        string="Refresh Interval (ms)",
        default=2000,
        config_parameter="turnstone_integration.poll_interval",
        help="How often the chat asks Turnstone for new output while an agent is "
             "working. Turnstone streams over SSE, but Odoo's client polls, so this "
             "is the trade between responsiveness and request volume.",
    )
    turnstone_show_tool_calls = fields.Boolean(
        string="Show Tool Activity",
        default=True,
        config_parameter="turnstone_integration.show_tool_calls",
        help="Show which tools an agent called between its messages. Turning this "
             "off hides what the agent actually did, which makes approvals harder "
             "to judge.",
    )
    turnstone_drain_interval_minutes = fields.Integer(
        string="Run Queue Interval",
        default=1,
        config_parameter="turnstone_integration.drain_interval_minutes",
        help="How often queued automation runs are picked up and launched, in "
             "minutes. A trigger adapter only queues a run; the cron does the "
             "launching, so this is the delay between an event and the agent "
             "starting on it.\n\n"
             "Lower is more responsive and more cron wakeups. 1 is the shortest "
             "interval Odoo's scheduler supports.",
    )

    def set_values(self):
        """Push the drain interval onto its cron row after the settings are saved.

        `ir.config_parameter` is where the value is stored, but `ir.cron`'s own
        `interval_number` is what the scheduler reads. Writing the parameter
        alone would change nothing until somebody edited the cron by hand — a
        setting that quietly does nothing — so the two are kept in step here.

        The automation user is validated *before* `super()` writes the
        parameter, so a refused save leaves the previously configured identity
        in place rather than storing one that cannot work.
        """
        self._check_automation_user()
        result = super().set_values()
        self.env["turnstone.automation.run"]._sync_drain_interval()
        return result

    def _check_automation_user(self):
        """Refuse an automation user who could not do the work they are for.

        `turnstone.automation._automation_user()` only refuses at *launch*, and
        that is by design: it must never fall back to the superuser. The cost is
        that a wrong identity would be discovered by a run failing unattended —
        a cron at 03:00, a webhook nobody is watching — so it is checked here,
        where a person is looking at the form and can fix it.

        Two walls, both the same ones a launch makes:

        * the Turnstone User group, without which no agent can be started at
          all — checked even when no rule exists yet, because that is exactly
          when an administrator is most likely to set this;
        * every active rule that runs as the automation user, through
          `_check_launch_allowed()`: the agent's group restriction, the
          server's allowed groups, and the rule's company. That method's
          message already says what is wrong; it is re-raised with the user's
          name in front, because "whose fault is this" is the first question a
          refused save raises.
        """
        candidate = self.turnstone_automation_user_id
        if not candidate:
            # Clearing it is allowed: the refusal stays, at launch.
            return True
        candidate = candidate.sudo()
        if not candidate.has_group("turnstone_integration.group_turnstone_user"):
            raise UserError(_(
                "%(user)s cannot be the Turnstone automation user: they are not "
                "in the Turnstone User group, so every unattended run would be "
                "refused. Add them to that group, or pick someone who has it.",
            ) % {"user": candidate.display_name})
        Rule = self.env["turnstone.automation"].sudo()
        for rule in Rule.search([("run_as", "=", "automation_user")]):
            try:
                rule._check_launch_allowed(candidate)
            except UserError as exc:
                raise UserError(_(
                    "%(user)s cannot be the Turnstone automation user, so "
                    "%(rule)s could never run: %(reason)s",
                ) % {
                    "user": candidate.display_name,
                    "rule": rule.name,
                    "reason": exc,
                }) from exc
        return True

    @api.constrains("turnstone_default_automation_user_id")
    def _check_turnstone_default_automation_user(self):
        candidate = self.turnstone_default_automation_user_id
        if not candidate:
            raise UserError(_("Pick a user for the default automation user."))
        if not candidate.active:
            raise UserError(_("The default automation user must be active."))

    def action_open_turnstone_connections(self):
        return {
            "type": "ir.actions.act_window",
            "name": _("Turnstone Servers"),
            "res_model": "turnstone.connection",
            "view_mode": "list,form",
        }

    def action_test_turnstone(self):
        self.ensure_one()
        if not self.turnstone_connection_id:
            raise UserError(_("Pick a Turnstone server first."))
        return self.turnstone_connection_id.action_test_connection()
