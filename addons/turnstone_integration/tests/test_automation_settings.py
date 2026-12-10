"""The default automation user on the Turnstone settings page.

Three claims, each asserted through the settings plumbing rather than by
restating the XML: the field exists on ``res.config.settings``, saving the
settings page persists it under ``turnstone_integration.automation_user_id``,
and a referenced user that is missing or inactive is refused before it becomes
the identity of the next unattended run.
"""

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.turnstone_integration.models.res_config_settings import (
    AUTOMATION_USER_PARAM,
)


@tagged("standard", "-at_install", "post_install")
class AutomationSettingsCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.settings = cls.env["res.config.settings"].create({})
        cls.active_user = new_test_user(
            cls.env, login="automation-settings-active",
            name="Automation Settings Active",
            groups="base.group_user",
        )
        cls.inactive_user = new_test_user(
            cls.env, login="automation-settings-inactive",
            name="Automation Settings Inactive",
            groups="base.group_user",
        )
        cls.inactive_user.active = False

    def _save(self, **vals):
        settings = self.env["res.config.settings"].create(vals)
        settings.execute()
        return settings

    def _saved_user_id(self):
        raw = self.env["ir.config_parameter"].sudo().get_param(AUTOMATION_USER_PARAM)
        return int(raw) if raw else False

    def test_field_exists_on_settings(self):
        self.assertIn(
            "turnstone_default_automation_user_id",
            self.env["res.config.settings"]._fields,
        )

    def test_saving_settings_persists_the_automation_user(self):
        saved = self._save(turnstone_default_automation_user_id=self.active_user.id)

        self.assertEqual(saved.turnstone_default_automation_user_id, self.active_user)
        self.assertEqual(self._saved_user_id(), self.active_user.id)
        self.assertEqual(
            self.env["turnstone.automation"]._automation_user(), self.active_user,
        )

    def test_inactive_user_is_refused(self):
        with self.assertRaises(UserError):
            self._save(turnstone_default_automation_user_id=self.inactive_user.id)
        self.assertFalse(self._saved_user_id())

    def test_missing_user_is_refused(self):
        with self.assertRaises((UserError, KeyError, ValueError)):
            self._save(turnstone_default_automation_user_id=999999)
        self.assertFalse(self._saved_user_id())