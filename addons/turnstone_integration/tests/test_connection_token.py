"""Replacing a connection's API token from the form.

The form used to show `api_token` itself, password-masked and pre-filled. In a
browser that made replacing the token a trap: clicking into the field put the
caret after the hidden old token, a paste was appended to it, and the row was
saved as old+new — which Turnstone rejects. Nothing on screen showed why. It
also sent the token to the browser.

The form now shows `api_token_hint` (which token is set) and takes a
replacement in `api_token_new`, which is always empty and written through to
`api_token`. These cases pin that contract: a replacement replaces, an empty
one keeps, the form never carries the token, and a failed check's verdict is
stored and reported rather than lost with a raise.
"""

from odoo.exceptions import AccessError
from odoo.tests import tagged

from .common import MOCK_TOKEN, TurnstoneTransactionCase


@tagged("standard", "-at_install", "post_install")
class TestConnectionToken(TurnstoneTransactionCase):

    def test_replacement_replaces_instead_of_appending(self):
        self.connection.write({"api_token_new": "ts_replacement-token"})
        self.assertEqual(self.connection.api_token, "ts_replacement-token")

    def test_replacement_is_stripped(self):
        """A token copied from a terminal often carries a newline or a space."""
        self.connection.write({"api_token_new": "  ts_pasted-token\n"})
        self.assertEqual(self.connection.api_token, "ts_pasted-token")

    def test_empty_replacement_keeps_the_token(self):
        self.connection.write({"api_token_new": False, "name": "Renamed"})
        self.assertEqual(self.connection.api_token, MOCK_TOKEN)
        self.connection.write({"api_token_new": "   "})
        self.assertEqual(self.connection.api_token, MOCK_TOKEN)

    def test_replacement_field_always_reads_empty(self):
        self.connection.write({"api_token_new": "ts_replacement-token"})
        self.connection.invalidate_recordset(["api_token_new"])
        self.assertFalse(self.connection.api_token_new)

    def test_create_from_the_form_field(self):
        """`api_token` is required; the form sends only `api_token_new`."""
        conn = self.env["turnstone.connection"].create({
            "name": "Made from the form",
            "base_url": "http://made-from-form.invalid:8099",
            "api_token_new": " ts_new-connection-token ",
        })
        self.assertEqual(conn.api_token, "ts_new-connection-token")

    def test_hint_shows_a_prefix_not_the_token(self):
        self.connection.write({"api_token_new": "ts_7b52504e1d4dceca8fe414d1"})
        self.assertEqual(self.connection.api_token_hint, "ts_7b525… (set)")
        self.assertNotIn("1d4dceca", self.connection.api_token_hint)

    def test_token_fields_are_manager_only(self):
        for field in ("api_token_hint", "api_token_new"):
            with self.assertRaises(AccessError):
                self.connection.with_user(self.user).read([field])
        self.connection.with_user(self.admin_user).read(["api_token_hint", "api_token_new"])

    def test_form_never_carries_the_token(self):
        arch = self.env["turnstone.connection"].with_user(self.admin_user).get_views(
            [(False, "form")]
        )["views"]["form"]["arch"]
        self.assertNotIn('name="api_token"', arch)
        self.assertIn('name="api_token_new"', arch)
        self.assertIn('name="api_token_hint"', arch)

    def test_failed_check_stores_its_verdict(self):
        """A failed check is reported, not raised, so its verdict is kept.

        Raising rolled the request back, status write included, and the row
        went on reading "OK — connected" over a token that had expired.
        """
        self.connection.sudo().write({"status": "OK — connected", "status_ok": True})
        self.connection.write({"api_token_new": "ts_a-token-that-was-revoked"})
        action = self.connection.action_test_connection()
        self.assertEqual(action["params"]["type"], "danger")
        self.assertFalse(self.connection.status_ok)
        self.assertNotEqual(self.connection.status, "OK — connected")
