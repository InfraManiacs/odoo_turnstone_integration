"""Sending the approval notice — once per cycle, to every manager (OTI-6011).

WHAT THIS FILE PROVES, AND WHY EACH PROOF IS SHAPED THE WAY IT IS

#6010 renders the notice; this ticket delivers it. The delivery has one failure
mode that looks exactly like success, and one that would look green while doing
nothing, so neither is tested by "the method ran":

1. **A cycle is announced once, to every manager.** The failure mode is a
   delivery that announces nothing at all — the original complaint — so the
   first case asserts an actual mail per emailable manager AND an actual bus
   notification per manager, read from where they land (`mail.mail`,
   `bus.bus`), not from a mock of the sender.

2. **A re-sync of an already-announced cycle sends NOTHING.** This is the bug
   the ticket calls out: the payload is re-sent unchanged by every sync, so a
   guard on the sync rather than on the cycle fires the notice on every poll
   tick. The case runs the detection twice against the SAME cycle and asserts
   the second run created zero mails, zero notices and zero bus messages. A
   green test that only checked "the first send happened" would pass with the
   defect present, so the second send is measured, not assumed.

3. **A manager added after the cycle was recorded is not retro-notified.** The
   case announces a cycle, adds a third manager to the group, re-syncs, and
   asserts the newcomer got nothing while the row names the set that WAS told.

4. **A manager with no email is logged, not raised over, and still gets the
   in-app notification.** The trap is a delivery that raises for one
   unreachable mailbox and therefore reaches nobody; so the case asserts the
   no-email manager is on `skipped_user_ids`, has a bus message, has no mail,
   and that a warning naming them reached the log.

5. **The automation user is never notified or emailed**, even when it is in the
   manager group — it is a machine identity, not a person.

WHERE THE DELIVERY FIRES FROM, AND WHY THAT IS NOT A CRON HERE

The notice fires from `turnstone.automation.run._notify_new_approvals()`, which
`_poll_one()` calls right after the sync that FIRST records the approval. These
cases call `notify_pending_approvals()` directly for the guard cases (so the
claim is about the delivery, not about the poll, which has its own suite) and
go through `_poll_one()` for the end-to-end case (so at least one case proves
the seam is wired). No new cron is created, and `data/ir_cron.xml` is untouched.

NO MOCK SERVER IS CONTACTED. A pending approval is planted as the stored payload
a sync would have written, so these cases extend a plain `TransactionCase`: the
claim is about what Odoo sends from a payload it already holds, not about a
request going out (`tests/common.py` states the rule).

Tagged `post_install` with `-at_install`: `TransactionCase` carries
`{'standard', 'at_install'}` and `@tagged` *adds*, so `post_install` alone would
run every case twice (`testing/odoo-test-runner-behaviour.md`).
"""

import json
import logging
from unittest.mock import patch

from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.turnstone_integration.models.turnstone_approval import (
    NOTICE_NOT_ASSESSED,
    _notice_bus_message,
)

APPROVAL = "turnstone.approval"
NOTICE = "turnstone.approval.notice"
SESSION = "turnstone.session"
RUN = "turnstone.automation.run"
RULE = "turnstone.automation"
BUS = "bus.bus"
MAIL = "mail.mail"
#: The logger the delivery code logs under, which is where the no-email warning
#: actually goes — `assertLogs` on the test module's own logger would capture
#: nothing and pass vacuously.
APPROVAL_LOGGER = "odoo.addons.turnstone_integration.models.turnstone_approval"

AUTOMATION_USER_PARAM = "turnstone_integration.automation_user_id"


def _cycle(cycle_id, func_name="mcp__odoo__odoo_write", verdict="ask"):
    """One `PendingApprovalDetail` envelope, in the shape 1.8.3 sends."""
    return {
        "cycle_id": cycle_id,
        "call_id": "call-%s" % cycle_id,
        "judge_pending": False,
        "items": [
            {
                "call_id": "call-%s" % cycle_id,
                "header": "Approval required",
                "preview": "odoo_write(model='res.partner', ids=[7], "
                           "values={'name': 'Acme'})",
                "func_name": func_name,
                "approval_label": func_name.split("__")[-1],
                "needs_approval": True,
                "heuristic_verdict": verdict,
            }
        ],
    }


class NotificationCase(TransactionCase):
    """Two emailable managers, one without an email, a rule and a run."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env, login="notify-manager", name="Notify Manager",
            email="notify.manager@example.com",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.second = new_test_user(
            cls.env, login="notify-second", name="Second Notify Manager",
            email="notify.second@example.com",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        # A manager with NO email address. `new_test_user` generates one from
        # the login unless told otherwise, so it is cleared explicitly — a
        # generated address would make this fixture test nothing.
        cls.emailless = new_test_user(
            cls.env, login="notify-emailless", name="No Email Manager",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        cls.emailless.write({"email": False})
        cls.owner = new_test_user(
            cls.env, login="notify-owner", name="Notify Owner",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        cls.connection = cls.env["turnstone.connection"].create({
            "name": "Notify Mock", "base_url": "http://mock-turnstone:8099",
            "api_token": "mock-token",
        })
        cls.agent = cls.env["turnstone.agent"].create({
            "name": "Notify Agent", "connection_id": cls.connection.id,
            "kind": "interactive",
        })
        cls.rule = cls.env[RULE].create({
            "name": "Notify triage",
            "agent_id": cls.agent.id,
            "trigger_type": "manual",
            "prompt_template": "Triage this ticket.",
        })

    def setUp(self):
        super().setUp()
        # The automation user is a global parameter; a test that sets it must
        # not leak it into the next one.
        self.env["ir.config_parameter"].sudo().set_param(
            AUTOMATION_USER_PARAM, False,
        )

    # -- fixtures ----------------------------------------------------------

    def make_session(self, pending=None, name="Notify session", ws_id=None):
        return self.env[SESSION].create({
            "name": name,
            "connection_id": self.connection.id,
            "agent_id": self.agent.id,
            "user_id": self.owner.id,
            "ws_id": ws_id or "ws-notify-%s" % name.replace(" ", "-").lower(),
            "state": "attention",
            "pending_approval_json": json.dumps(
                [_cycle("cycle-6011-1")] if pending is None else pending
            ),
        })

    def make_run(self, session):
        run = self.env[RUN].create({
            "automation_id": self.rule.id,
            "idempotency_key": "key-%s-%s" % (session.id, session.ws_id),
        })
        return run._mark_running()._mark_done(session)

    # -- what actually landed ---------------------------------------------

    def mails_to(self, manager):
        """The `mail.mail` rows addressed to one manager."""
        return self.env[MAIL].sudo().search([
            ("email_to", "=", manager.email),
        ])

    def outgoing_to(self, manager):
        """The MESSAGES one `mail.mail` row would actually send to a manager.

        `mail.mail` is a container, not a message: `_prepare_outgoing_list()`
        emits one entry for `email_to` AND one per `recipient_ids` partner. So
        counting `mail.mail` rows cannot tell "one email" from "two emails from
        one row" — the exact defect this helper exists to catch. It is the
        same call `send()` makes, so what it returns is what would go out.
        """
        outgoing = []
        for mail in self.mails_to(manager):
            outgoing.extend(mail._prepare_outgoing_list())
        return outgoing

    def bus_to(self, manager):
        """The bus messages aimed at one manager's own channel.

        `_bus_send()` on `res.users` targets the user's partner channel
        (`bus.listener.mixin._bus_channel()` returns `self.partner_id`), so the
        message lands on ``(db, res.partner, partner.id)``.

        **`cr.precommit.run()` is load-bearing.** Since Odoo 17 the bus does not
        insert on `_sendone()`: it appends to `cr.precommit.data` and creates
        the `bus.bus` rows when the transaction pre-commits. Reading `bus.bus`
        without flushing finds zero rows and a `assertTrue(...)` would fail for
        a reason that has nothing to do with the code under test — and, worse,
        a "the second send sent nothing" assertion would pass vacuously against
        a set that was empty the first time too.
        """
        self.env.cr.precommit.run()
        channel = json.dumps(
            [self.env.cr.dbname, "res.partner", manager.partner_id.id],
            separators=(",", ":"),
        )
        return self.env[BUS].sudo().search([
            ("channel", "=", channel),
            ("message", "ilike", "simple_notification"),
        ])

    def notices(self):
        return self.env[NOTICE].sudo().search([])


@tagged("post_install", "-at_install")
class TestApprovalNotification(NotificationCase):
    """The delivery half: once per cycle, every manager, no second send."""

    def test_the_first_sync_notifies_every_emailable_manager_once(self):
        """Criterion 1: one notification and one email per manager, once.

        Measured at the destination — an outgoing MESSAGE per emailable manager
        and a bus message per manager — because "the sender was called" passes
        even when the loop body silently skips every recipient, and a `mail.mail`
        row count passes even when one row would send two copies.
        """
        session = self.make_session()
        self.env[APPROVAL].notify_pending_approvals(session)

        self.assertEqual(len(self.notices()), 1, "one cycle, one notice row")
        for manager in (self.manager, self.second):
            with self.subTest(manager=manager.login):
                self.assertEqual(
                    len(self.outgoing_to(manager)), 1,
                    "%s was not emailed exactly once" % manager.login,
                )
                self.assertTrue(
                    self.bus_to(manager),
                    "%s got no Odoo notification" % manager.login,
                )

    def test_one_mail_row_sends_one_message_not_two(self):
        """Criterion 1, the trap: `email_to` AND `recipient_ids` is two emails.

        Odoo builds an outgoing message for `email_to` and ANOTHER for each
        `recipient_ids` partner, so a single `mail.mail` row addressed both ways
        delivers two copies. Counting rows would call that "one email per
        manager" and pass.
        """
        session = self.make_session()
        self.env[APPROVAL].notify_pending_approvals(session)

        self.assertEqual(len(self.mails_to(self.manager)), 1, "one mail row")
        self.assertEqual(
            len(self.outgoing_to(self.manager)), 1,
            "one mail row produced more than one outgoing message: the manager "
            "was emailed twice for one cycle",
        )

    def test_the_email_body_carries_the_notice_statement(self):
        """Criterion 1: the mail body is #6010's rendered notice, not a stub.

        The judge is disabled in this payload (the item's verdict is the
        heuristic `"ask"`), so the body must say the honest sentence — the same
        one #6010's renderer produces — rather than the tool name dressed up.
        """
        session = self.make_session()
        self.env[APPROVAL].notify_pending_approvals(session)

        mail = self.mails_to(self.manager)
        self.assertEqual(len(mail), 1)
        body = mail.body_html or ""
        self.assertIn(NOTICE_NOT_ASSESSED, body)
        self.assertIn("mcp__odoo__odoo_write", body)

    def test_the_emails_waiting_since_is_the_rows_not_the_tick(self):
        """OTI-6193: the email's 'Waiting since' reads the SAME first-seen value.

        The table's row and the notice's email must not disagree about when
        the approval started waiting. The cycle gets a notice row with a
        planted older `notified_at` and the session's `last_activity` is then
        re-stamped (what every poll tick does); the email rendered afterwards
        must carry the planted first-seen moment, not the tick's stamp.
        """
        session = self.make_session()
        row = self.env[APPROVAL]._rows_for(session)[0]
        self.env["turnstone.approval.notice"].sudo().create({
            "session_id": session.id,
            "cycle_id": row["cycle_id"],
            "notified_at": "2026-06-01 00:00:00",
        })
        session.last_activity = "2026-06-02 12:00:00"

        row = self.env[APPROVAL]._rows_for(session)[0]
        values = self.env[APPROVAL]._notice_vals(row)

        self.assertEqual(
            str(values["waiting_since"]), "2026-06-01 00:00:00",
            "the email's waiting-since must be the cycle's first-seen moment, "
            "the same value the table's row shows",
        )
        self.assertIn("2026-06-01", values["waiting_since_text"])

    def test_the_toast_names_the_automation_run_tool_and_intent(self):
        """OTI-6194: the toast identifies WHICH automation is stuck.

        The spec for the waiting notice (OTI-5982 path 2) asks it to name
        automation, run, tool and intent; the email already did, but the toast
        named only the tool and the intent, so an admin triaging from it with
        more than one automation running could not tell which one was parked.
        This case pins the toast payload (`_notice_bus_message`, which is what
        `_bus_send` carries as the bus message's `value`) against a fixture
        whose session has a rule AND a run behind it: all four facts must be in
        the title or the message, still ONE line, and the untrusted preview must
        stay OUT of both.
        """
        session = self.make_session(name="Toast named session")
        run = self.make_run(session)
        self.env[APPROVAL].notify_pending_approvals(session)

        row = self.env[APPROVAL]._rows_for(session)[0]
        values = self.env[APPROVAL]._notice_vals(row)
        # The fixture must actually wire session -> run -> rule, or this case
        # would pass on the empty-name fallback and prove nothing.
        self.assertEqual(values["automation"], self.rule.display_name)
        self.assertEqual(values["run"], run.display_name)

        message = _notice_bus_message(values)
        toast_text = "%s %s" % (message["title"], message["message"])
        for fact in (
            self.rule.display_name,
            run.display_name,
            "mcp__odoo__odoo_write",
            NOTICE_NOT_ASSESSED,
        ):
            self.assertIn(
                fact, toast_text,
                "the toast does not name %r; an admin cannot tell WHICH "
                "automation is waiting" % fact,
            )
        self.assertEqual(
            0, toast_text.count("\n"),
            "the toast must stay one line; it grew to %r" % toast_text,
        )
        # The untrusted preview is tool arguments; it belongs in the mail's
        # second page, never in a one-line toast.
        self.assertNotIn("res.partner", toast_text)
        self.assertNotIn("Acme", toast_text)

    def test_a_second_sync_of_the_same_cycle_sends_nothing(self):
        """Criterion 2: the guard is on the CYCLE, so a re-sync is a no-op.

        This is the case the ticket calls out as the one that matters. The
        payload is identical between the two calls — exactly what a poll tick
        five minutes later re-sends — so anything short of a stored per-cycle
        guard produces a second mail here.
        """
        session = self.make_session()
        self.env[APPROVAL].notify_pending_approvals(session)
        # Flush the deferred bus queue BEFORE the baseline: `bus.bus` rows only
        # exist after precommit, and a baseline taken before the flush would be
        # zero — which would make the "no second notification" assertion pass
        # against a set that was empty for the wrong reason.
        self.env.cr.precommit.run()
        first_bus = self.env[BUS].sudo().search_count([])
        first_mails = self.env[MAIL].sudo().search_count([])
        first_notices = len(self.notices())
        self.assertGreater(first_mails, 0, "the first send must actually send")
        self.assertGreater(first_bus, 0, "the first send must notify somebody")

        # The re-sync: same session, same payload, nothing changed.
        self.env[APPROVAL].notify_pending_approvals(session)
        self.env.cr.precommit.run()

        self.assertEqual(
            self.env[MAIL].sudo().search_count([]), first_mails,
            "the second sync sent another email for a cycle already announced",
        )
        self.assertEqual(
            self.env[BUS].sudo().search_count([]), first_bus,
            "the second sync sent another in-app notification",
        )
        self.assertEqual(len(self.notices()), first_notices, "a second notice row")

    def test_a_concurrent_claim_is_answered_as_already_announced(self):
        """Criterion 2, the race: the CONSTRAINT is the guard, not the search.

        Two pollers can both find no notice row before either inserts, so the
        pre-check in `_notify_one()` is not the guard — the unique constraint
        is. This case forces the losing side of that race: the guarding row
        exists, but `search()` is made to miss it (which is exactly what a
        concurrent transaction's uncommitted INSERT looks like), so the call
        reaches the INSERT and meets the constraint. It must be read as
        "already announced" — no exception, no second email.
        """
        session = self.make_session()
        self.env[NOTICE].sudo().create({
            "session_id": session.id,
            "cycle_id": "cycle-6011-1",
        })
        mails_before = self.env[MAIL].sudo().search_count([])
        real_search = type(self.env[NOTICE]).search

        def blind_search(records, *args, **kwargs):
            # Only blind the (session, cycle) guard lookup; everything else
            # (the post-conflict re-read) behaves normally.
            domain = args[0] if args else kwargs.get("args")
            if domain and any(
                isinstance(term, tuple) and term[0] == "cycle_id"
                for term in domain
            ):
                return self.env[NOTICE]
            return real_search(records, *args, **kwargs)

        with patch.object(type(self.env[NOTICE]), "search", blind_search):
            created = self.env[APPROVAL].notify_pending_approvals(session)

        self.assertFalse(created, "a claimed cycle was announced again")
        self.assertEqual(
            self.env[MAIL].sudo().search_count([]), mails_before,
            "the losing side of the claim race still sent an email",
        )
        self.assertEqual(len(self.notices()), 1, "the guarding row was duplicated")

    def test_a_different_cycle_is_a_new_decision(self):
        """Criterion 2, the other side: a DIFFERENT cycle is a new decision.

        The guard is per cycle, not per session — otherwise an automation that
        hit a second approval would never be announced again, which is the
        original defect returning under a green test.
        """
        session = self.make_session()
        self.env[APPROVAL].notify_pending_approvals(session)
        before = self.env[MAIL].sudo().search_count([])

        # The server resolves cycle 1 and parks on cycle 2: a new payload, as
        # the sync would write it.
        session.write({
            "pending_approval_json": json.dumps([_cycle("cycle-6011-2")]),
        })
        self.env[APPROVAL].notify_pending_approvals(session)

        self.assertGreater(
            self.env[MAIL].sudo().search_count([]), before,
            "a second, different approval cycle was not announced",
        )
        self.assertEqual(
            sorted(self.notices().mapped("cycle_id")),
            ["cycle-6011-1", "cycle-6011-2"],
        )

    def test_a_manager_added_after_the_cycle_is_not_retro_notified(self):
        """Criterion 3: no retro-notification; the told set is named on the row.

        The newcomer is added to the manager group AFTER the cycle was
        announced, then the session is re-synced. They must get nothing, and the
        notice row must name the managers who actually were told — which is what
        makes "who was told" a fact instead of an inference.
        """
        session = self.make_session()
        self.env[APPROVAL].notify_pending_approvals(session)
        notice = self.notices()
        self.assertEqual(len(notice), 1)
        told = notice.notified_user_ids
        self.assertIn(self.manager, told)
        self.assertIn(self.second, told)

        latecomer = new_test_user(
            self.env, login="notify-latecomer", name="Late Manager",
            email="notify.latecomer@example.com",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        # Re-sync after the group changed.
        self.env[APPROVAL].notify_pending_approvals(session)

        self.assertFalse(
            self.mails_to(latecomer),
            "a manager added after the cycle was recorded was retro-notified",
        )
        self.assertFalse(
            self.bus_to(latecomer),
            "a manager added after the cycle was recorded got the in-app notice",
        )
        self.assertNotIn(
            latecomer, self.notices().notified_user_ids,
            "the late manager was written onto the already-sent notice row",
        )

    def test_a_manager_without_email_is_logged_not_raised(self):
        """Criterion 4: no email does not raise; the in-app notice still goes.

        The trap is a loop that raises for the one unreachable mailbox and
        therefore reaches nobody. So this asserts the send returned, the
        no-email manager is on `skipped_user_ids`, they still have a bus
        message, they have no mail, and a warning naming them was logged.
        """
        session = self.make_session()
        with self.assertLogs(APPROVAL_LOGGER, level=logging.WARNING) as logs:
            self.env[APPROVAL].notify_pending_approvals(session)

        notice = self.notices()
        self.assertEqual(len(notice), 1)
        self.assertIn(
            self.emailless, notice.skipped_user_ids,
            "the no-email manager was not recorded as skipped",
        )
        self.assertTrue(
            self.bus_to(self.emailless),
            "the no-email manager got no in-app notice; the gap is the address, "
            "not the person",
        )
        self.assertFalse(
            self.mails_to(self.emailless),
            "a mail was addressed to a manager with no email",
        )
        self.assertTrue(
            any("No Email Manager" in line for line in logs.output),
            "no warning named the manager with no email address",
        )

    def test_the_automation_user_is_never_notified(self):
        """Criterion 5: the automation identity gets no mail and no toast.

        It is put IN the manager group on purpose: the exclusion must be by
        identity, not by an accident of who happens to be in the group.
        """
        automation_user = new_test_user(
            self.env, login="notify-automation", name="Automation Identity",
            email="automation@example.com",
            groups="base.group_user,turnstone_integration.group_turnstone_manager",
        )
        self.env["ir.config_parameter"].sudo().set_param(
            AUTOMATION_USER_PARAM, automation_user.id,
        )
        session = self.make_session()
        self.env[APPROVAL].notify_pending_approvals(session)

        self.assertFalse(
            self.mails_to(automation_user),
            "the automation user was emailed; it is not a person",
        )
        self.assertFalse(
            self.bus_to(automation_user),
            "the automation user was notified; it is not a person",
        )
        notice = self.notices()
        self.assertEqual(len(notice), 1)
        self.assertNotIn(automation_user, notice.notified_user_ids)
        self.assertNotIn(automation_user, notice.skipped_user_ids)
        # And the real managers were still told — the exclusion is not a
        # whole-loop short circuit.
        self.assertTrue(self.mails_to(self.manager))

    def test_the_poll_announces_a_cycle_it_records(self):
        """The seam: `_poll_one()` is where a cycle is first recorded.

        The guard cases above call the delivery directly; this one proves the
        delivery is actually WIRED to the poll, so the notice fires when an
        approval is first recorded rather than only when a test calls it. The
        poll is driven through its own `_poll_one()` with the sync replaced by
        the payload a real sync would have written — the mock server is not
        contacted, and `test_headless_poll` owns the "the sync really reads"
        claim.
        """
        session = self.make_session(name="Poll wired session")
        run = self.make_run(session)
        self.assertEqual(run.state, "done")

        def fake_sync(records, *args, **kwargs):
            # What the sync would have stored: the payload the server sent.
            records.write({
                "pending_approval_json": json.dumps([_cycle("cycle-6011-poll")]),
                "state": "attention",
            })

        # `patch.object` rather than assigning the class attribute by hand: a
        # hand-rolled try/finally leaves the mock on the shared class if the
        # body raises before the `finally` is reached, and every later case in
        # the run then polls through a fake sync.
        with patch.object(type(session), "sync_from_server", fake_sync):
            self.env[RUN]._poll_one(session)

        self.assertEqual(
            self.notices().mapped("cycle_id"), ["cycle-6011-poll"],
            "the poll recorded an approval and announced nothing",
        )
        self.assertTrue(
            self.mails_to(self.manager),
            "the poll recorded an approval and sent no email",
        )
