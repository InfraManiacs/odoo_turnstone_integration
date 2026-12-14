from odoo.exceptions import UserError
from odoo.tests import common


class TestAutomationSettings(common.TransactionCase):
    """Presence, persistence and validation of the Turnstone automation user setting."""

    def _settings(self):
        return self.env["res.config.settings"].create({})

    def _user(self, login, active=True):
        return self.env["res.users"].create({
            "name": login,
            "login": login,
            "active": active,
        })

    def test_field_exists_on_settings(self):
        settings = self._settings()
        self.assertTrue(settings._fields.get("turnstone_default_automation_user_id"))
        self.assertEqual(
            settings._fields["turnstone_default_automation_user_id"].comodel_name,
            "res.users",
        )

    def test_field_persists_through_config_parameter(self):
        user = self._user("turnstone.aut.test")
        settings = self._settings()
        settings.turnstone_default_automation_user_id = user.id
        settings.execute()

        stored = self.env["ir.config_parameter"].sudo().get_param(
            "turnstone_integration.automation_user_id")
        self.assertEqual(str(user.id), stored)
        self.env["ir.config_parameter"].sudo().search(
            [("key", "=", "turnstone_integration.automation_user_id")]).unlink()

    def test_missing_user_is_rejected(self):
        settings = self._settings()
        settings.turnstone_default_automation_user_id = False
        with self.assertRaises(UserError):
            settings.execute()

    def test_inactive_user_is_rejected(self):
        user = self._user("turnstone.aut.inactive", active=False)
        settings = self._settings()
        settings.turnstone_default_automation_user_id = user.id
        with self.assertRaises(UserError):
            settings.execute()