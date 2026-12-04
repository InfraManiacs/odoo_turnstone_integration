"""A failed run must not block later runs — measured, and what `_find_by_key` really does.

OTI-5991's report: after any failed run of an automation exists, no further run of
that automation starts; "every new event finds the failed row, is told it is a
duplicate, and no run is created". The ticket named `_find_by_key()`'s missing
state filter as the cause, and asked for `("state", "in", WINDOW_STATES)` to be
added to it.

These cases measure that claim instead of assuming it, because two things in the
source say it cannot be true for the reason given:

1. **`_find_by_key()` is keyed, not rule-scoped.** Its two conditions are
   `automation_id` and `idempotency_key`. Every adapter mints a key per *event*
   (`chatter:<message id>`, `create:<model>,<id>`, `write:<model>,<id>:<token>`,
   `schedule:<model>,<id>:<bucket>`, a sender's delivery id, a fresh UUID for a
   manual launch), so a failed run on one event's key is not visible to any other
   event's lookup at all. A failure cannot reach "every later run of the rule".

2. **A failed run is the event's own row, and both launch paths retry it in
   place.** `_launch_for_record()` reads `created=False` and then asks
   `_lock_for_retry()` for the failed row instead of treating it as a duplicate;
   `_deliver_webhook()` does the same. So on the path every real caller uses, a
   failed run is retried rather than obeyed.

The last piece is why the named fix cannot work even in principle: one key has
exactly one run row, enforced by the unique constraint the ticket itself says must
stay. `_open_for_event()` catches the constraint's refusal inside a savepoint and
re-reads through `_find_by_key()` to answer "someone else got here first". If
`_find_by_key()` stopped returning a failed row, that re-read would find nothing,
the `IntegrityError` would be re-raised at the caller, and a retry would be a
crash — worse than the bug it was meant to fix. `test_the_identity_lookup_must_
still_return_the_failed_run` spells that out, and
`test_a_second_run_for_one_key_is_refused_by_the_constraint` proves the
constraint is still there and still has no predicate.

WHAT IS ASSERTED, THEREFORE

Not "a failed run stops being the run for its key" — that would mean a second row
for one key, which the constraint forbids. What is asserted is the contract the
report actually needs:

* the event whose run failed is **still launchable** (same row, retried in place),
  so a failure is not a lost event;
* a **later, different** event is launched normally after a failure;
* `queued` / `running` / `done` are still answered as duplicates, with no second
  remote create;
* the unique constraint is unchanged and still refuses a second run for one key;
* `_lock_for_retry()` and `action_retry()` (OTI-5988's path) still work, so the
  two fixes do not close each other.

One class, named for the ticket's test command
(`--test-tags /turnstone_integration:TestDedupeExcludesFailed`), for the reason
OTI-5988 recorded: `--test-tags` matches a class by name, so a split into classes
named per criterion collects nothing and reports "0 failed of 0 tests", which
looks green and proves nothing.
"""

from psycopg2 import IntegrityError

from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.turnstone_integration.models.turnstone_automation import (
    RUN_KEY_CONSTRAINT,
)
from odoo.addons.turnstone_integration.models.turnstone_automation_run import (
    WINDOW_STATES,
)

from .common import TurnstoneTransactionCase

RUN = "turnstone.automation.run"
RULE = "turnstone.automation"


@tagged("post_install", "-at_install")
class TestDedupeExcludesFailed(TurnstoneTransactionCase):
    """One class, because the test command names it (see the module docstring)."""

    # -- fixtures ----------------------------------------------------------

    def _rule(self, **vals):
        defaults = {
            "name": "Dedupe rule",
            "company_id": self.env.company.id,
            "agent_id": self.agent.id,
            # `manual`, like the drain's own fixtures: a live trigger would queue
            # runs behind these from the fixture's own writes, and every count in
            # this file would then be a count of the adapter.
            "trigger_type": "manual",
            # No `{{ }}`: a run with no trigger record still renders, so a
            # failure here is about the retry and not about the template.
            "prompt_template": "Check the queue.",
            "run_as": "fixed_user",
            "run_as_user_id": self.env.user.id,
        }
        defaults.update(vals)
        return self.env[RULE].create(defaults)

    def _deliver(self):
        """Run the phase-two delivery this transaction armed, as the commit would.

        A `TestCursor.commit()` clears `postcommit` instead of running it, so the
        hook that delivers a launch can never fire in a `TransactionCase`;
        `_deliver_pending()` is the same body the hook runs.
        """
        return self.env[RULE]._deliver_pending()

    def _launch(self, key, rule=None, record=None):
        """One launch of one event: claim it, arm it, deliver it. Returns the run."""
        run = (rule or self._rule())._launch_for_record(
            record, idempotency_key=key,
        )
        self._deliver()
        return run

    def _failed_launch(self, key):
        """A run that really failed through the launch path, and its rule.

        The refusal is a configuration problem the launch service reports as
        `failed` with `attempt_count == 0`: a rule set to "Whoever triggered it"
        cannot be started by a caller that is not a user. That is deterministic —
        no unreachable socket, no patched transport — and it is a real failed run
        written by `_attempt_launch()`, not a fixture poking `write()`.
        """
        rule = self._rule(run_as="triggering_user", run_as_user_id=False)
        run = self._launch(key, rule)
        self.assertEqual(run.state, "failed", run.error)
        self.assertEqual(run.attempt_count, 0, "nothing was tried")
        self.assertEqual(self.mock.workstreams(), [], "and nothing was sent")
        return run, rule

    def _queued(self, rule, key, **vals):
        values = {"automation_id": rule.id, "idempotency_key": key}
        values.update(vals)
        return self.env[RUN].sudo().create(values)

    def _creates(self):
        """Every workstream-create request the mock received."""
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/workstreams/new")
        ]

    # -- criterion 1: a failed run does not block the event or later events --

    def test_the_event_whose_run_failed_is_launched_again_on_the_same_key(self):
        """The report's own scenario: it failed, I fixed it, and it must run.

        This is the case a person actually reports. The first launch is refused,
        the rule is fixed, and the *same* event is presented again — it must
        reuse the failed row and deliver, not be answered with "duplicate".
        """
        run, rule = self._failed_launch("event:fixable")
        run_id = run.id

        rule.write({
            "run_as": "fixed_user",
            "run_as_user_id": self.env.user.id,
        })
        again = self._launch("event:fixable", rule)

        self.assertEqual(again.id, run_id,
                         "a failed run is the event's row; the retry reuses it")
        self.assertEqual(again.state, "done", again.error)
        self.assertEqual(again.attempt_count, 1,
                         "the retry counted the attempt the failure never made")
        self.assertEqual(len(self.mock.workstreams()), 1,
                         "and the event reached the server exactly once")

    def test_a_later_event_is_launched_normally_after_a_failure(self):
        """A failure on one event is not visible to any other event's key."""
        failed, rule = self._failed_launch("event:one")

        rule.write({"run_as": "fixed_user", "run_as_user_id": self.env.user.id})
        later = self._launch("event:two", rule)

        self.assertNotEqual(later.id, failed.id, "a new event is a new run")
        self.assertEqual(later.state, "done", later.error)
        self.assertEqual(len(self.mock.workstreams()), 1,
                         "the later event launched; the failed one did not")
        self.assertEqual(
            self.env[RUN].search_count([
                ("automation_id", "=", rule.id),
                ("idempotency_key", "=", "event:two"),
            ]),
            1,
        )

    def test_the_identity_lookup_must_still_return_the_failed_run(self):
        """Why the ticket's named fix would break the fix it needs to keep.

        `_find_by_key()` has no state filter on purpose: it answers "which run is
        this event", and a failed run **is** this event's run. Both launch paths
        use that answer to *retry* it (`_lock_for_retry()`), so filtering failed
        runs out here would make a retry look like an unseen event — and the only
        thing a caller can do with an unseen event is insert, which the unique
        constraint refuses. Measured: the row is found, `created=False` is the
        honest answer, and the lock claims it.
        """
        run, _rule = self._failed_launch("event:identity")
        runs = self.env[RUN].sudo()

        found = runs._find_by_key(run.automation_id, "event:identity")
        self.assertEqual(found.id, run.id,
                         "_find_by_key is the identity lookup: it must answer with "
                         "this event's run even when that run is failed")
        self.assertEqual(found.state, "failed")

        existing, created = runs._open_for_event(
            run.automation_id, "event:identity",
        )
        self.assertFalse(created, "one key has one run; the caller is told so")
        self.assertEqual(existing.id, run.id)

        claimed = runs._lock_for_retry(found)
        self.assertEqual(claimed.id, run.id,
                         "and that answer is exactly what lets the caller retry")
        self.assertEqual(
            self.env[RUN].search_count([
                ("automation_id", "=", run.automation_id.id),
                ("idempotency_key", "=", "event:identity"),
            ]),
            1,
            "still one run for one key",
        )

    def test_the_adapter_path_finds_the_failed_run_and_opens_no_second(self):
        """Every trigger adapter goes through `_enqueue()` → `_open_for_event()`.

        Record, chatter, schedule and website triggers all mint a key per event
        and hand it here. A failed run for that key is answered with itself and
        no second row is inserted — and, crucially, no `IntegrityError`: a caller
        told "not created" for a key whose only row is failed would have nowhere
        to go, because the constraint refuses a second row.
        """
        rule = self._rule(
            trigger_type="record_create",
            target_model_id=self.env["ir.model"]._get("res.partner").id,
            # The adapter's per-transaction bound lives in `cr.cache`, which a
            # `TransactionCase` shares across every case in the class.
            prompt_template="Look at the record.",
        )
        self.env["turnstone.trigger.record"]._forget_transaction_state()
        partner = self.env["res.partner"].create({"name": "Adapter Co"})
        adapter = self.env["turnstone.trigger.record"]
        key = "write:res.partner,%s:fixture-token" % partner.id

        first = adapter._enqueue(rule, partner, idempotency_key=key, matched=True)
        first._mark_running()
        first._mark_failed("the server was down")

        again = adapter._enqueue(rule, partner, idempotency_key=key, matched=True)

        self.assertEqual(again.id, first.id,
                         "the adapter's event already has its run")
        self.assertEqual(again.state, "failed")
        self.assertEqual(
            self.env[RUN].sudo().search_count([
                ("automation_id", "=", rule.id),
                ("idempotency_key", "=", key),
            ]),
            1,
            "one event, one row — the constraint would refuse a second anyway",
        )

        # And a different event on the same rule is unaffected by the failure.
        other = adapter._enqueue(
            rule, partner, idempotency_key=key + "-other", matched=True,
        )
        self.assertNotEqual(other.id, first.id,
                            "a different event is a different run")
        self.assertEqual(other.state, "queued")

    def test_a_failed_run_inside_the_window_does_not_suppress_the_next_event(self):
        """The rule's repeat window already excludes failed — same list, no second.

        `_window_duplicate()` filters `WINDOW_STATES`; `WINDOW_STATES` deliberately
        omits `failed`, because a failed run did not handle the event. Pinned here
        so a change to `_find_by_key()` cannot quietly arrive with a *second*
        state list: there is only ever one, and this is what it means.
        """
        self.assertEqual(WINDOW_STATES, ("queued", "running", "done"),
                         "the one state list, unchanged: failed is absent")
        partner = self.env["res.partner"].create({"name": "Window Co"})
        token = "res.partner,%s" % partner.id
        # A record rule, not `manual`: the launch renders the prompt against the
        # trigger record, so the rule has to watch the model it is given. The
        # partner is created before the rule exists, so the record adapter has
        # no rule to fire for its create and these are the only runs here.
        rule = self._rule(
            trigger_type="record_create",
            target_model_id=self.env["ir.model"]._get("res.partner").id,
            prompt_template="Look at the record.",
            dedupe_window_minutes=60,
            run_as="triggering_user",
            run_as_user_id=False,
        )
        first = self._launch("event:window-a", rule, record=partner)
        self.assertEqual(first.state, "failed")
        self.assertEqual(first.dedupe_token, token)

        # The window's own reader already excludes it — this is the correct
        # reader the ticket points at, measured rather than read.
        self.assertFalse(
            self.env[RUN].sudo()._window_duplicate(rule, token),
            "a failed run did not handle the event, so it is not inside the "
            "window that suppresses the next one",
        )

        rule.write({"run_as": "fixed_user", "run_as_user_id": self.env.user.id})
        second = self._launch("event:window-b", rule, record=partner)

        self.assertEqual(
            second.state, "done",
            "a failed run must not be read as 'already handled inside the "
            "window'; run.error was %r" % (second.error,),
        )

    # -- criterion 2: queued / running / done are still duplicates ----------

    def test_a_queued_run_is_a_duplicate_and_starts_nothing(self):
        rule = self._rule()
        run = self._queued(rule, "event:queued")

        existing, created = self.env[RUN].sudo()._open_for_event(
            rule, "event:queued",
        )
        self.assertFalse(created, "a claimed event is somebody else's launch")
        self.assertEqual(existing.id, run.id)

        answered = rule._launch_for_record(idempotency_key="event:queued")
        self._deliver()
        self.assertEqual(answered.id, run.id)
        self.assertEqual(answered.state, "queued",
                         "the launch left the queued run alone")
        self.assertEqual(self._creates(), [], "and sent nothing")

    def test_a_running_run_is_a_duplicate_and_starts_nothing(self):
        rule = self._rule()
        run = self._queued(rule, "event:running")
        run._mark_running()

        existing, created = self.env[RUN].sudo()._open_for_event(
            rule, "event:running",
        )
        self.assertFalse(created)
        self.assertEqual(existing.id, run.id)

        answered = rule._launch_for_record(idempotency_key="event:running")
        self._deliver()
        self.assertEqual(answered.id, run.id)
        self.assertEqual(answered.state, "running",
                         "a launch in flight is left alone, not raced")
        self.assertEqual(self._creates(), [])

    def test_a_done_run_is_a_duplicate_and_starts_nothing(self):
        rule = self._rule()
        run = self._launch("event:done", rule)
        self.assertEqual(run.state, "done", run.error)
        creates_after_first = self._creates()
        self.assertEqual(len(creates_after_first), 1)

        existing, created = self.env[RUN].sudo()._open_for_event(
            rule, "event:done",
        )
        self.assertFalse(created)
        self.assertEqual(existing.id, run.id)

        answered = rule._launch_for_record(idempotency_key="event:done")
        self._deliver()
        self.assertEqual(answered.id, run.id)
        self.assertEqual(answered.state, "done")
        self.assertEqual(
            len(self.mock.workstreams()), 1,
            "a done event is answered from its run, never re-sent",
        )
        self.assertEqual(
            len(self._creates()), len(creates_after_first),
            "the server was asked to create once, and the duplicate asked again "
            "for nothing",
        )

    # -- criterion 3: the unique constraint is unchanged --------------------

    def test_a_second_run_for_one_key_is_refused_by_the_constraint(self):
        """The constraint is what makes "one event, one row" true — and it stays.

        Asserted two ways, because each alone can pass while the other is wrong:
        the definition in `pg_constraint` (a plain UNIQUE on both columns, with no
        predicate that would let a filtered insert through), and the refusal the
        database actually raises when a second insert is attempted.

        The `IntegrityError` is the last statement: it aborts the transaction it
        happens in, which `test_session_group` and `test_session_preference`
        document for the same reason.
        """
        rule = self._rule()
        self._queued(rule, "event:unique")

        self.env.cr.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = %s",
            [RUN_KEY_CONSTRAINT],
        )
        rows = self.env.cr.fetchall()
        self.assertEqual(len(rows), 1,
                         "the run-key constraint is gone from the database")
        definition = rows[0][0]
        self.assertEqual(
            definition, "UNIQUE (automation_id, idempotency_key)",
            "the constraint must still be a plain UNIQUE on both columns; a "
            "predicate here would let a filtered caller insert a second run "
            "for one event. Found: %r" % definition,
        )
        self.assertNotIn("WHERE", definition,
                         "a partial unique index is not the constraint the "
                         "savepoint-and-re-read in _open_for_event relies on")

        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            self._queued(rule, "event:unique")
            self.env.flush_all()

    # -- criterion 4: the retry path (#5988) still works --------------------

    def test_the_retry_path_still_claims_a_failed_run_and_refuses_the_rest(self):
        """The two fixes must not close each other.

        `_lock_for_retry()` claims a failed run and nothing else; `action_retry()`
        is the person's path on top of it. If `_find_by_key()` ever stopped
        returning failed runs, this is the path that would lose its run.
        """
        rule = self._rule()
        run = self._queued(rule, "event:retry")
        run._mark_running()
        run._mark_failed("the server was down")
        runs = self.env[RUN].sudo()

        self.assertEqual(runs._lock_for_retry(run).id, run.id,
                         "a failed run is a retry candidate")
        self.assertFalse(runs._lock_for_retry(self._queued(rule, "event:q")),
                         "a queued run is not")

        self.assertTrue(run.action_retry())
        run.invalidate_recordset()
        self.assertEqual(run.state, "queued")
        self.assertEqual(run.attempt_count, 0,
                         "the person's retry clears the drain's attempt ceiling")
        self.assertEqual(
            self.env[RUN].search_count([("automation_id", "=", rule.id)]),
            2,
            "and it queues the existing row rather than creating another",
        )
