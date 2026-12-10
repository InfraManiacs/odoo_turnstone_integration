from odoo import _, api, fields, models
from odoo.exceptions import UserError

# The storage key `turnstone.automation._automation_user()` already reads for the
# identity runs nobody triggered fall back to. Declared here so the field and
# the validator share one source for the key rather than each spelling it out.
AUTOMATION_USER_PARAM = "turnstone_integration.automation_user_id"


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    turnstone_connection_id = fields.Many2one(
        "turnstone.connection",
        string="Default Turnstone Server",
        config_parameter="turnstone_integration.default_connection_id",
        help="Used for new chat sessions when the user does not pick one.",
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
    turnstone_default_automation_user_id = fields.Many2one(
        "res.users",
        string="Default Automation User",
        config_parameter=AUTOMATION_USER_PARAM,
        help="The identity runs nobody triggered fall back to. A rule set to "
             "\"Automation User\" and a launch with no triggering user both "
             "resolve through this value (see "
             "turnstone.automation._automation_user); the referenced user must "
             "exist and be active, or saving refuses the setting.",
    )

    @api.constrains("turnstone_default_automation_user_id")
    def _check_turnstone_default_automation_user(self):
        """Refuse a referenced user that is gone or inactive.

        `_automation_user()` already refuses a missing id at run time, but a
        bad setting left to fail only on the next unattended run is a setting
        that quietly breaks at the worst moment. Checking here means an
        administrator who picks an archived user learns it on Save, not in a
        run log hours later.
        """
        for settings in self:
            user = settings.turnstone_default_automation_user_id
            if not user:
                continue
            if not user.exists() or not user.active:
                raise UserError(_(
                    "The default automation user must be an existing, active "
                    "user. Clear the field or pick another before saving."
                ))

    def set_values(self):
        """Push the drain interval onto its cron row after the settings are saved.

        `ir.config_parameter` is where the value is stored, but `ir.cron`'s own
        `interval_number` is what the scheduler reads. Writing the parameter
        alone would change nothing until somebody edited the cron by hand — a
        setting that quietly does nothing — so the two are kept in step here.
        """
        result = super().set_values()
        self.env["turnstone.automation.run"]._sync_drain_interval()
        return result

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
