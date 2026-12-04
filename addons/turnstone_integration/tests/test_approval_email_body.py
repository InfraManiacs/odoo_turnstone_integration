"""What the approval notice says (OTI-6010, decision 005 §2).

WHAT THIS FILE PROVES, AND WHY EACH PROOF IS SHAPED THE WAY IT IS

The notice has one job: tell a Turnstone administrator, in words, that an
automated session is stopped on a tool call — and what that call is trying to
do, or admit honestly that nothing assessed it. Three of the criteria are easy
to satisfy in a way that looks right and is not, so each is tested against the
thing that would actually be wrong:

1. **The statement is an assessment or an honest absence, never the tool.**
   The failure mode this catches is a body that puts the tool name in the
   sentence slot. So the judge-disabled case asserts the *exact* sentence —
   `intent not assessed (judge disabled)` — and, separately, asserts the tool
   name is NOT that sentence. A test that only checked "the tool appears in the
   notice" would pass with the defect present, because the tool appears in the
   Tool line either way.

2. **The no-email manager is skipped and logged, and the render still
   returns.** The trap is a render that raises for one unreachable recipient
   and therefore reaches nobody. So the case builds a manager with no email
   address, renders, and asserts (a) it returned, (b) that manager is in
   `skipped_recipient_ids`, (c) a warning naming them reached the log, and (d)
   the other, emailable manager is still a recipient.

3. **The automation user is never a recipient.** It is a machine identity; a
   mailbox notice for it is noise at best and a prompt-injection surface at
   worst. Asserted by putting the automation user IN the manager group and
   checking it is excluded from both lists.

4. **The body is a shipped template that takes the rendered statement.** Not a
   string in Python: the template record is looked up by xmlid, its body is
   asserted to contain the statement/facts/preview placeholders and the
   page-break that keeps the untrusted preview apart, and the rendered body is
   asserted to carry the statement and NOT the literal template source.

NO MOCK SERVER IS CONTACTED. Every claim here is about what Odoo derives from a
payload it already holds, so these cases extend a plain `TransactionCase`
rather than `TurnstoneTransactionCase` — the fixture's mock health check would
be a dependency the claims do not have (`tests/common.py` states the rule: use
the fixture when the claim is about a request going out).

Tagged `post_install` with `-at_install`: `TransactionCase` carries
`{'standard', 'at_install'}` and `@tagged` *adds*, so `post_install` alone would
run every case twice (`testing/odoo-test-runner-behaviour.md`).
"""

import json
import logging

from odoo.tests import TransactionCase, loader, new_test_user, tagged

from odoo.addons.turnstone_integration.models.turnstone_approval import (
    NOTICE_NOT_ASSESSED,
    NOTICE_TEMPLATE,
    _ID_WIDTH,
)

APPROVAL = "turnstone.approval"
SESSION = "turnstone.session"
RUN = "turnstone.automation.run"
RULE = "turnstone.automation"
TEST_MODULE = "odoo.addons.turnstone_integration.tests.test_approval_email_body"


def _cycle(cycle_id, *items, judge_pending=False):
    """One `PendingApprovalDetail` envelope, in the shape 1.8.3 sends.

    `items` are `(call_id, func_name, preview, verdict)` tuples. `verdict` is the
    item's `heuristic_verdict` — the plain string `"ask"` the mock really sends,
    or a dict when a test wants a judge verdict.
    """
    return {
        "cycle_id": cycle_id,
        "call_id": items[0][0] if items else "",
        "judge_pending": judge_pending,
        "items": [
            {
                "call_id": call_id,
                "header": "Approval required",
                "preview": preview,
                "func_name": func_name,
                "approval_label": func_name.split("__")[-1],
                "needs_approval": True,
                "heuristic_verdict": verdict,
            }
            for call_id, func_name, preview, verdict in items
        ],
    }


class NoticeCase(TransactionCase):
    """Two emailable managers, one manager with no email, a rule and a run."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env, login="notice-manager", name="Notice Manager",
            email="notice.manager@example.com",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.second = new_test_user(
            cls.env, login="notice-second", name="Second Manager",
            email="notice.second@example.com",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        # A manager with NO email address. `new_test_user` generates one from the
        # login unless told otherwise, so it is cleared explicitly — a generated
        # address would make this fixture test nothing.
        cls.emailless = new_test_user(
            cls.env, login="notice-emailless", name="No Email Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.emailless.write({"email": False})
        cls.owner = new_test_user(
            cls.env, login="notice-owner", name="Notice Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Notice Mock", "base_url": "http://mock-turnstone:8099",
            "api_token": "mock-token",
        })
        cls.agent = cls.env["turnstone.agent"].create({
            "name": "Notice Agent", "connection_id": cls.connection.id,
            "kind": "interactive",
        })
        cls.rule = cls.env[RULE].create({
            "name": "Nightly triage",
            "agent_id": cls.agent.id,
            "trigger_type": "manual",
            "prompt_template": "Triage this ticket.",
        })

    def setUp(self):
        super().setUp()
        # The automation user is a global parameter; a test that sets it must not
        # leak it into the next one. Cleared here rather than in tearDown so a
        # failing case still leaves a clean environment for the rest.
        self.env["ir.config_parameter"].sudo().set_param(
            "turnstone_integration.automation_user_id", False,
        )

    # -- fixtures ----------------------------------------------------------

    def make_session(self, user=None, pending=None, name="Automation session"):
        return self.env[SESSION].create({
            "name": name,
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": (user or self.owner).id,
            "ws_id": "ws-notice-%s" % name.replace(" ", "-").lower(),
            "state": "attention",
            "pending_approval_json": json.dumps(pending or []),
        })

    def make_run(self, session, rule=None):
        run = self.env[RUN].create({
            "automation_id": (rule or self.rule).id,
            "idempotency_key": "key-%s-%s" % (session.id, session.ws_id),
        })
        return run._mark_running()._mark_done(session)

    def notice(self, user=None, **kw):
        """The notice a user's browser/cron would render, through the real id.

        `render_notice()` is called on the browsed row exactly as #6011 will call
        it — by the synthetic id the table handed out — so a case cannot pass by
        bypassing the decode.
        """
        result = self.env[APPROVAL].with_user(user or self.manager).web_search_read(
            kw.pop("domain", []),
            {"id": {}, "session_id": {}, "cycle_id": {}, "tool_name": {},
             "automation_id": {}, "automation_run_id": {}},
        )
        row_id = result["records"][0]["id"]
        return self.env[APPROVAL].with_user(user or self.manager).browse(
            row_id
        ).render_notice()


@tagged("standard", "-at_install", "post_install")
class TestApprovalEmailBody(NoticeCase):
    """The whole notice, as ONE class — the name `--test-tags` matches.

    **Do not split this into a class per criterion.** Odoo's tag selector matches
    a test by its CLASS name, so `/turnstone_integration:TestApprovalEmailBody`
    collects every case in a class with that name and nothing else. Splitting
    into `TestApprovalEmailBodyStatement`, `…Recipients`, … makes the command
    collect nothing, and Odoo reports "0 failed of 0 tests" — a green run that
    proved nothing (OTI-5988 and OTI-5977 both hit this).

    The blocks below are labelled with the criterion each one proves.
    """

    # ================= criterion 5: the tests are actually collected =================

    def test_this_module_is_collected(self):
        """Ask Odoo's own loader, because the failure mode is silent.

        Without the import in `tests/__init__.py`, `--test-tags` matches nothing
        and the run is green because nothing ran. This asserts the loader finds
        this module and one of its cases by name, which is exactly what
        `--test-tags` does.
        """
        found = loader.get_test_modules("turnstone_integration")
        names = [mod.__name__ for mod in found]
        self.assertIn(TEST_MODULE, names, "the loader did not find this module")

        case_ids = [
            case.id()
            for mod in found
            for case in loader.get_module_test_cases(mod)
        ]
        self.assertIn(
            "%s.%s" % (TEST_MODULE, "TestApprovalEmailBody.test_the_statement_names_the_tool_and_the_automation"),
            case_ids,
        )

    # ================= criterion 1: automation, run, tool, statement =================

    def test_the_statement_names_the_tool_and_the_automation(self):
        """The notice names what fired, which run, which tool — and what it does.

        Every key the criterion lists is asserted by name, so a field that stops
        being filled fails here by name rather than as "the notice looked odd".
        """
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write",
                               "odoo_write(model='res.partner', ids=[7])", "ask")),
        ])
        run = self.make_run(session)

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertEqual(notice["automation"], self.rule.display_name)
        self.assertEqual(notice["run"], run.display_name)
        self.assertEqual(notice["tool"], "mcp__odoo__odoo_write")
        self.assertEqual(notice["session_name"], session.name)
        # The preview is evidence, kept separate from the statement.
        self.assertIn("res.partner", notice["preview"])
        self.assertEqual(notice["cycle_id"], "cycle-1")

    def test_a_judge_summary_is_the_statement(self):
        """When the judge DID run, its `intent_summary` is the sentence."""
        cycle = _cycle("cycle-1", ("call-1", "tool__a", "args", None))
        cycle["items"][0]["judge_verdict"] = {
            "intent_summary": "Rename partner 7 to the name in the ticket",
        }
        session = self.make_session(pending=[cycle])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertEqual(
            notice["statement"],
            "Rename partner 7 to the name in the ticket",
        )

    # ================= criterion 2: judge-disabled degrades honestly =================

    def test_judge_disabled_says_intent_not_assessed(self):
        """Production runs `judge.enabled: false`, so this is the normal case.

        The sentence is asserted EXACTLY. "not assessed", "unknown" or a blank
        would each be a different claim, and decision 005 asks for this one.
        """
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "args", None)),
        ])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertEqual(notice["statement"], NOTICE_NOT_ASSESSED)
        self.assertEqual(NOTICE_NOT_ASSESSED, "intent not assessed (judge disabled)")

    def test_the_statement_is_never_the_bare_tool_name(self):
        """The defect this whole ticket exists to prevent.

        A body that renders the tool name in the sentence slot passes a test
        that only checks the tool appears — it appears in the Tool line anyway.
        This asserts the two are DIFFERENT things, so swapping them fails here.
        """
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write", "args", None)),
        ])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertNotEqual(notice["statement"], notice["tool"])
        self.assertNotIn("odoo_write", notice["statement"],
                         "the tool name must not be presented as the intent")
        self.assertEqual(notice["statement"], NOTICE_NOT_ASSESSED)

    def test_a_heuristic_ask_marker_is_not_a_statement(self):
        """`heuristic_verdict: "ask"` is a tier marker, not an assessment.

        The mock and production both send this plain string (§4). Rendering it
        as the statement would claim the judge summarised a call it never looked
        at — so the notice falls back to the honest absence instead.
        """
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "args", "ask")),
        ])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertEqual(notice["statement"], NOTICE_NOT_ASSESSED)

    # ================= criterion 3: the audience, honestly =================

    def test_every_emailable_manager_is_a_recipient(self):
        """Decision 005 §2: every admin. Asserted on ids, not on a count."""
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "args", "ask")),
        ])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        recipients = set(notice["recipient_ids"])
        self.assertIn(self.manager.id, recipients)
        self.assertIn(self.second.id, recipients)

    def test_a_manager_with_no_email_is_logged_and_skipped(self):
        """No email is an operational fact, not a crash.

        The failure this catches is a render that raises for one unreachable
        recipient and so reaches nobody. It must return, list the manager as
        skipped, and say so in the log.
        """
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "args", "ask")),
        ])

        with self.assertLogs(
            "odoo.addons.turnstone_integration.models.turnstone_approval",
            level=logging.WARNING,
        ) as captured:
            notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertIsNotNone(notice, "the render must still return")
        self.assertIn(self.emailless.id, notice["skipped_recipient_ids"])
        self.assertNotIn(self.emailless.id, notice["recipient_ids"],
                         "a manager with no address is not an email recipient")
        self.assertIn(self.manager.id, notice["recipient_ids"],
                      "one unreachable manager must not drop the others")
        self.assertTrue(
            any("no email address" in message for message in captured.output),
            "the skipped manager must be logged, not silently dropped",
        )

    def test_the_automation_user_is_never_a_recipient(self):
        """It is a machine identity. No mailbox, no notice, no noise.

        The automation user is put INTO the manager group for this case, so the
        exclusion is proven to be by identity and not merely by group
        membership.
        """
        machine = new_test_user(
            self.env, login="notice-machine", name="Automation Machine",
            email="machine@example.com",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        self.env["ir.config_parameter"].sudo().set_param(
            "turnstone_integration.automation_user_id", machine.id,
        )
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "args", "ask")),
        ])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertNotIn(machine.id, notice["recipient_ids"])
        self.assertNotIn(machine.id, notice["skipped_recipient_ids"],
                         "the machine is not 'skipped' — it is not owed a notice")
        self.assertIn(self.manager.id, notice["recipient_ids"])

    # ================= criterion 4: the shipped template =================

    def test_the_body_template_exists_and_takes_the_statement(self):
        """A template record, not a Python string, and it carries the values.

        Asserted three ways: the xmlid resolves, its body names the placeholders
        the renderer supplies, and it holds the page break that keeps the
        untrusted preview apart from the statement.
        """
        template = self.env.ref(NOTICE_TEMPLATE, raise_if_not_found=False)
        self.assertTrue(template, "the notice template %s is missing" % NOTICE_TEMPLATE)
        self.assertEqual(template.model, APPROVAL)

        body = template.body_html or ""
        self.assertIn('t-out="statement"', body)
        self.assertIn('t-out="tool"', body)
        self.assertIn('t-out="preview"', body)
        self.assertIn('t-out="automation"', body)
        self.assertIn('t-out="run"', body)
        self.assertIn("page-break-after", body,
                      "the untrusted preview must sit after a page break")

    def test_the_rendered_body_carries_the_statement_not_the_template_source(self):
        """The render reaches the template and substitutes, rather than copying it.

        A body that still contained `t-out="statement"` would be the raw source
        shipped to a reader; a body with no statement would be a template the
        renderer never rendered. Both are caught here.
        """
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write",
                               "odoo_write(model='res.partner', ids=[7])", None)),
        ])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertIn(NOTICE_NOT_ASSESSED, notice["body"])
        self.assertNotIn("t-out=", notice["body"],
                         "the rendered body must not still be template source")
        self.assertIn("mcp__odoo__odoo_write", notice["body"])
        # The preview is escaped into the body; its text survives escaping.
        self.assertIn("res.partner", notice["body"])

    def test_the_subject_names_the_tool(self):
        """The subject is rendered too, so a mail client's list view is useful."""
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "mcp__odoo__odoo_write", "args", "ask")),
        ])

        notice = self.notice(domain=[("session_id", "=", session.id)])

        self.assertIn("mcp__odoo__odoo_write", notice["subject"])

    # ================= the honest empty answer =================

    def test_a_gone_cycle_renders_no_notice(self):
        """A row whose cycle has gone has nothing to say — and says nothing.

        The same honest answer `action_transcript()` gives, so a caller in the
        delivery half can treat `None` as "the approval is no longer waiting".
        """
        session = self.make_session(pending=[
            _cycle("cycle-1", ("call-1", "tool__a", "args", "ask")),
        ])
        notice = self.notice(domain=[("session_id", "=", session.id)])
        row_id = notice["row_id"]

        # Resolve the cycle the way an approve does: it leaves the payload.
        session.write({"pending_approval_json": "[]"})

        self.assertIsNone(
            self.env[APPROVAL].with_user(self.manager).browse(row_id).render_notice()
        )
