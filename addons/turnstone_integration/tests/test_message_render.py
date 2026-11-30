"""`_render` keeps every turn a person sent, including the textless ones.

The complaint behind this module is one sentence long: *"my own turn is gone"*.
For a text-only transcript the mirror was already right, which is why nothing
here caught it. A multimodal turn is sent as a content LIST — the words, if any,
live in a `{"type": "text", "text": ...}` part, and an image or file part carries
its payload under a different key — so an attachment-only turn rendered to
`body=""` and hit `_render`'s blank-row skip.

That skip was written for Turnstone's own plumbing (memory pointers, bookkeeping
rows) and was applied to **every** role, so the one row a user is certain they
sent was the row it removed. OTI-5825 reproduced it on four crafted messages:
two rows in the mirror, and one of the two dropped was the user's own image
attachment (finding 7; fix B in `discoveries/session-visibility-and-user-turns.md`).

Two halves of the fix, and both are asserted here because either one alone
leaves the complaint open:

* a textless **user** turn survives — a missing turn reads as data loss;
* it renders with a marker saying what it carried — an empty bubble reads as a
  turn the user never finished writing, which is barely better.

`_render` is a pure `@api.model` function over a recordset, so these cases need
no server, no mock and no network: they are about how the payload is READ, and a
crafted list is the whole input. `transaction.case` still needs a database
because `_render` sets `session_id`, hence `TransactionCase` rather than
`unittest.TestCase` — but nothing here starts a workstream or sends anything.
"""

from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestRenderKeepsUserTurns(TransactionCase):
    """The four-message regression, and the roles the skip is still for."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Render fixture Turnstone",
            "base_url": "http://render.invalid",
            "api_token": "render-token",
            "is_default": True,
        })
        cls.session = cls.env["turnstone.session"].create({
            "name": "Render fixture session",
            "connection_id": cls.connection.id,
        })
        cls.Messages = cls.env["turnstone.message"]

    def _render(self, messages):
        return self.Messages._render(self.session, messages)

    # -- the regression ----------------------------------------------------

    def test_four_messages_in_four_rows_out(self):
        """OTI-5825's probe, as a regression: 4 in, 4 out, user turn intact.

        The second message is the one that used to disappear — a user's image
        attachment with no text part. Asserting the count alone would pass while
        the wrong row was kept, so the roles and bodies are asserted too.
        """
        messages = [
            {"role": "user", "content": "a real question"},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ]},
            {"role": "user", "content": ""},
            {"role": "assistant", "content": "an answer"},
        ]

        rows = self._render(messages)

        self.assertEqual(
            len(rows), 4,
            "every message must reach the mirror: a dropped turn is the defect "
            "(OTI-5825 finding 7), not a rendering preference",
        )
        self.assertEqual(
            [row["role"] for row in rows],
            ["user", "user", "user", "assistant"],
        )
        self.assertEqual(rows[0]["body"], "a real question")
        self.assertEqual(rows[1]["body"], "(1 attachment)",
                         "the attachment-only turn must say what it carried")
        self.assertEqual(rows[3]["body"], "an answer")
        self.assertEqual([row["sequence"] for row in rows], [0, 1, 2, 3],
                         "sequence is the payload position, so a kept turn is "
                         "still numbered where it was sent")

    def test_a_textless_user_turn_is_never_an_empty_body(self):
        """An empty body is what the chat renders as nothing; the marker is not.

        The marker is deliberately not asserted verbatim beyond the count: what
        must hold is that the row has SOMETHING to show, because `if m.body` in
        the chat template is the difference between a bubble and no row at all.
        """
        rows = self._render([
            {"role": "user", "content": [{"type": "image_url", "image_url": "x"}]},
        ])

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["body"], "a kept turn with no body is not shown")
        self.assertIn("attachment", rows[0]["body"])

    def test_several_attachments_are_counted(self):
        """A count, not a boolean: "3 attachments" is what makes it identifiable."""
        rows = self._render([{"role": "user", "content": [
            {"type": "image_url", "image_url": "a"},
            {"type": "image_url", "image_url": "b"},
            {"type": "file", "file": {"filename": "notes.pdf"}},
        ]}])

        self.assertEqual(len(rows), 1)
        self.assertIn("3", rows[0]["body"])
        self.assertIn("attachments", rows[0]["body"])

    def test_a_part_list_with_text_keeps_its_text_and_gets_no_marker(self):
        """Text beside an image is the body; the image does not shadow it."""
        rows = self._render([{"role": "user", "content": [
            {"type": "text", "text": "what is wrong with this pod?"},
            {"type": "image_url", "image_url": "x"},
        ]}])

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["body"], "what is wrong with this pod?")
        self.assertNotIn("attachment", rows[0]["body"],
                         "a turn that HAS text must render as that text")

    def test_a_textless_user_turn_with_tool_names_keeps_them(self):
        """The skip only ever applied to rows with neither body nor tools."""
        rows = self._render([{
            "role": "user",
            "content": "",
            "tool_calls": [{"function": {"name": "pods_list"}}],
        }])

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tool_names"], "pods_list")

    # -- the skip is still a skip ------------------------------------------

    def test_system_plumbing_is_still_skipped(self):
        """Finding 7 is scoped, not removed: Turnstone's plumbing still goes.

        This is the half that must NOT change. A `system` row that is not an
        output-guard notice is the memory-pointer noise the filter exists for,
        and keeping it would put internals in the user's transcript.
        """
        rows = self._render([
            {"role": "system", "content": "memory: 3 facts at /var/lib/ts/mem"},
            {"role": "user", "content": "hello"},
        ])

        self.assertEqual([row["role"] for row in rows], ["user"],
                         "a non-guard system row must still be dropped")

    def test_an_output_guard_notice_is_still_kept(self):
        """The one `system` row that is conversation, kept and flagged."""
        rows = self._render([
            {"role": "system", "content": "Output guard: blocked a secret."},
        ])

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["is_guard_notice"])

    def test_a_textless_assistant_row_is_still_skipped(self):
        """Bookkeeping rows on other roles are filterable; only `user` is exempt.

        Without this the fix would be "render everything", which would put
        Turnstone's empty assistant rows in the thread as phantom bubbles.
        """
        rows = self._render([
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "still here"},
        ])

        self.assertEqual([row["role"] for row in rows], ["user"])

    def test_an_unknown_role_is_still_dropped(self):
        """Unchanged behaviour, asserted so the guard is not quietly widened."""
        rows = self._render([
            {"role": "developer", "content": "not a Turnstone role"},
            {"role": "user", "content": "hi"},
        ])

        self.assertEqual([row["role"] for row in rows], ["user"])

    def test_a_long_tool_result_is_still_stubbed(self):
        """Unchanged behaviour: the 280-character stub is not this ticket's."""
        rows = self._render([{"role": "tool", "content": "x" * 400}])

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["body"].endswith("…"))
        self.assertEqual(len(rows[0]["body"]), 281)
