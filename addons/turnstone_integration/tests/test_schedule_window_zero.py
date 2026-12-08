"""A failed run under a `window == 0` schedule silences that record forever.

WHAT IS BEING PROVEN, AND WHY IT IS TWO CASES

`turnstone.trigger.schedule._without_runs()` (models/turnstone_trigger_schedule.py,
the `("idempotency_key", "in", keys)` search) drops a due record when **any** run
already exists for its key for this window. It has no state filter, and in
general that is right: one key is one event, and a `queued`, `running` or `done`
run for this window means the event has already been handled. A `failed` run
also holds the key, so it is dropped too.

What that costs depends entirely on whether the key can ever change:

* `schedule_interval_minutes > 0` — the key is
  `schedule:<model>,<id>:<bucket>` where `bucket = floor(now / window)`. Inside
  the bucket the failed run silences the record (correct: one run per window),
  but the **next bucket mints a new key**, so the next tick queues a fresh run.
  A failure costs one window, not the rule. CASE 1 pins that, because a fix for
  the zero case must not regress it.

* `schedule_interval_minutes == 0` — there is no window, so `bucket` is the
  constant `0` and the key is `schedule:<model>,<id>:0`, **forever**. Once that
  one run exists in any state — including `failed` — the record was dropped on
  every future tick, so the rule could never fire for it again. The run history
  kept the failure, the record stayed due, the scanner kept selecting it, and
  nothing was ever queued. CASE 2 is that failure, asserted as fixed: the record
  is re-armed and the automation really runs.

CASE 2 also asserts the *mechanism*, not just the symptom: the record is still
selected as due, `_without_runs()` no longer drops it, the run it is answered
with is re-armed `failed -> queued`, and the drain turns it into one workstream
on the mock. Otherwise a passing case could mean "the date moved" or "the domain
stopped matching". And it fixes the rule's configuration before the second tick,
so the recovery is proven end to end rather than only in the queue.

THE FAILURE IS A REAL ONE, NOT A FIXTURE WRITE

Both cases fail their first run the way #5991's suite does: the rule is set to
`run_as="triggering_user"` and the launch comes from the drain, which has no
user, so `_attempt_launch()` records `failed` with `attempt_count == 0` and sends
nothing. That is deterministic (no patched transport, no unreachable socket) and
it is written by the real launch path rather than by `write()` on the run.

THE RECOVERY IN CASE 1 IS ASSERTED ALL THE WAY TO THE SERVER

"Recovers on the next bucket" is only worth something if the second run actually
launches, so CASE 1 fixes the rule, drains, and drives the phase-two delivery —
`_deliver_pending()`, because a `TestCursor.commit()` clears `postcommit` instead
of running it (#5786). One workstream created on the mock is the proof the
automation ran again; a second row in Odoo's own run table would not be.

NO SECOND STATE LIST

This file declares no list of run states: `WINDOW_STATES` in
`turnstone_automation_run.py` is the one that exists, and a second would be a
second thing to keep true. It also does not reimplement the fix — it drives the
real scanner, the real `_enqueue()`, the real `_lock_for_retry()` and the real
drain, so what it proves is the product's behaviour and not a model of it.

ONE CLASS, NAMED FOR THE TICKET'S TEST COMMAND

`--test-tags /turnstone_integration:TestScheduleWindowZero` matches a CLASS by
name, so the two cases are two methods of one class. Split into
`TestCaseWindowRecovery` / `TestCaseWindowZeroNever`, the command would collect
nothing and Odoo would report "0 failed of 0 tests" — green, and proving nothing.

The fixtures are `TriggerScheduleCase`'s (a currency rate, a rule that watches
it, a tick, a bucket) rather than a copy: it is the same subject — the window —
and a second copy of "what a schedule rule is" would drift away from the first.
Its inherited `test_*` methods are not re-collected: Odoo reads a class's own
`__dict__`, and the parent's `__module__` is another module besides.
"""

from datetime import timedelta

from odoo import fields
from odoo.tests import tagged

from odoo.addons.turnstone_integration.models.turnstone_trigger_schedule import (
    TurnstoneTriggerSchedule,
)

from .test_trigger_schedule import TriggerScheduleCase

RUN = "turnstone.automation.run"
SCHEDULE = "turnstone.trigger.schedule"


@tagged("post_install", "-at_install")
class TestScheduleWindowZero(TriggerScheduleCase):
    """The two halves of the window: it recovers, or it never fires again."""

    # -- fixtures ----------------------------------------------------------

    def _due_rate(self):
        """A rate dated yesterday: due at every instant these cases tick at.

        `_window_start()` anchors on the current bucket, which can be up to one
        window in the past, so "today" is not safe here — a record dated today
        is not due at a bucket start that fell yesterday. Yesterday is due at
        every anchor and stays due, which is the point of CASE 2: the record
        never stops being due, so only the key can silence it.
        """
        return self._rate(
            when=fields.Date.context_today(self.env.user) - timedelta(days=1),
        )

    def _rule_for(self, rate, **vals):
        """A schedule rule pinned to `rate`'s own currency.

        The domain is the rule's, not the fixture's, so "which records are due"
        has one answer no matter what else in this transaction happens to hold a
        `res.currency.rate` row — the assertions below are about this record,
        not about how many rates a demo database ships.
        """
        values = {
            "name": "Schedule rule",
            "trigger_type": "schedule",
            "target_model_id": self.env["ir.model"]._get(rate._name).id,
            "schedule_date_field": "name",
            "target_domain": "[('currency_id', '=', %d)]" % rate.currency_id.id,
            "prompt_template": "This rate is due.",
        }
        values.update(vals)
        return self._rule(**values)

    def _failing_rule(self, rate, **vals):
        """A rule whose first launch is refused by the real launch path.

        `run_as="triggering_user"` with no user is the deterministic failure the
        drain produces for a cron: `_resolve_run_as_user(None)` raises before
        anything is tried, so the run lands `failed` with `attempt_count == 0`
        and the server is never contacted. No patching, and the failure is
        written by `_attempt_launch()` — not by a `write()` that would let this
        file prove anything it liked.
        """
        values = {
            "run_as": "triggering_user",
            "run_as_user_id": False,
        }
        values.update(vals)
        return self._rule_for(rate, **values)

    def _fix_and_launch(self, rule):
        """Give the rule a run-as user and deliver whatever that unblocks."""
        rule.write({
            "run_as": "fixed_user",
            "run_as_user_id": self.env.user.id,
        })

    def _fail_the_first_run(self, rule, now):
        """One tick, one drain, one real failure. Returns the failed run.

        The tick is the scanner's own entry point and the drain is the cron's,
        so this is the whole production path for "a due record fired and the
        launch was refused" — nothing is stubbed.
        """
        queued = self._tick(now=now)
        self.assertEqual(
            len(queued), 1,
            "the first tick must queue the due record; nothing else here is "
            "readable if it did not",
        )
        run = queued
        self.env[RUN]._drain_queue()
        self._deliver()

        run.invalidate_recordset()
        self.assertEqual(run.state, "failed", run.error)
        self.assertEqual(
            run.attempt_count, 0,
            "refused before anything was tried — the configuration failure the "
            "drain records for a rule that runs as its trigger",
        )
        self.assertEqual(self._creates(), [], "and nothing was sent")
        self.assertEqual(self.mock.workstreams(), [], "no workstream either")
        return run

    def _silenced_by(self, rule, rate, bucket):
        """The record ids `_without_runs()` keeps for `bucket` — the bug's line.

        Called directly so a case can tell "the scanner did not queue it" from
        "the filter removed it": the second is the mechanism, and the silent
        ticks in CASE 2 are its consequence.
        """
        return self.env[SCHEDULE]._without_runs(rule, rate, bucket).ids

    # -- CASE 1: a window recovers on the next bucket ----------------------

    def test_case_one_a_window_recovers_on_the_next_bucket_after_a_failure(self):
        """`schedule_interval_minutes > 0`: a failure costs one window, not the rule.

        The same failed run, the same record, and the only thing that changes is
        the bucket — which is exactly the contrast CASE 2 needs. Inside the
        bucket the failed run *does* silence the record (one run per window is
        the contract); the next bucket mints a new key, so the record is fresh
        again and the automation really runs.
        """
        window = 60
        rate = self._due_rate()
        rule = self._failing_rule(
            rate,
            name="Hourly rate reminder",
            schedule_interval_minutes=window,
        )
        now = self._window_start(window)
        bucket = self._bucket(rule, now)

        first = self._fail_the_first_run(rule, now)
        self.assertEqual(
            first.idempotency_key,
            TurnstoneTriggerSchedule.event_key(rate, bucket),
            "the key is the record plus the bucket it fell into",
        )

        # Inside the bucket: silenced, and correctly so — this window's event
        # already has its run.
        self.assertEqual(
            self._silenced_by(rule, rate, bucket), [],
            "a run for this window silences the record for the rest of the "
            "window, whatever state that run is in",
        )
        for minutes in (1, 59):
            self.assertEqual(
                self._tick(now=now + timedelta(minutes=minutes)).ids, [],
                "a tick %d minutes into the window is the same event" % minutes,
            )

        # The next bucket: a different key, so the failed run is not this
        # window's run and the record is due again.
        next_now = now + timedelta(minutes=window)
        next_bucket = self._bucket(rule, next_now)
        self.assertNotEqual(next_bucket, bucket, "the next bucket is a new window")
        self.assertEqual(
            self._silenced_by(rule, rate, next_bucket), [rate.id],
            "the next bucket's key has no run yet, so the failure does not "
            "reach it — this is the recovery",
        )

        second = self._tick(now=next_now)
        self.assertEqual(len(second), 1, "the next window fires again")
        self.assertNotEqual(second.id, first.id, "and it is a new run")
        self.assertEqual(
            second.idempotency_key,
            TurnstoneTriggerSchedule.event_key(rate, next_bucket),
        )

        # And it launches: the rule is fixed and the second window's run is the
        # one that reaches the server. One prompt, from the window that
        # recovered.
        self._fix_and_launch(rule)
        self.env[RUN]._drain_queue()
        self._deliver()
        second.invalidate_recordset()
        self.assertEqual(second.state, "done", second.error)
        self.assertEqual(
            len(self.mock.workstreams()), 1,
            "a window that recovered must actually run again — one workstream, "
            "from the second window, because the first run failed before trying",
        )

    # -- CASE 2: a zero window is silenced forever ------------------------

    def test_case_two_a_zero_window_refires_after_its_run_failed(self):
        """`schedule_interval_minutes == 0`: a failed run is re-armed, not obeyed.

        There is no window, so `bucket` is the constant `0` and the key is
        `schedule:<model>,<id>:0` for the life of the record. A `failed` run for
        that key must NOT mean "already fired for" (OTI-6020 measured what it
        cost when it did): the event was not handled, so the next tick puts that
        run back in the queue through `_lock_for_retry()` and the drain makes the
        attempt — the same row, the same key, `attempt_count` incremented.

        Both halves are asserted, because either alone is a false pass:

        * the *filter*: the record survives `_without_runs()` and reaches
          `_enqueue()`, which is what a naive one-line fix also achieves; and
        * the *re-arm*: the run `_enqueue()` hands back is `queued`, not
          `failed`, so the drain can see it. OTI-6021 proved a run left `failed`
          here is a run nothing will ever attempt.
        """
        rate = self._due_rate()
        rule = self._failing_rule(
            rate,
            name="Once ever",
            schedule_interval_minutes=0,
        )
        now = self._window_start(60)

        first = self._fail_the_first_run(rule, now)
        self.assertEqual(
            first.idempotency_key,
            "schedule:%s,%s:0" % (rate._name, rate.id),
            "with no window the bucket is the constant 0, so the key is the "
            "record alone — it cannot change, so there is no next event",
        )

        schedule = self.env[SCHEDULE]
        model = self.env[rate._name]
        later = now + timedelta(hours=1)
        self.assertEqual(
            self._bucket(rule, later), 0,
            "a zero window has exactly one bucket, whenever the tick runs",
        )
        self.assertIn(
            rate.id,
            schedule._due_records(rule, model, "name", later).ids,
            "the record is still due — the date has not moved and the domain "
            "still matches, so only the key could silence it",
        )
        # The half a naive fix gets: the failed key no longer drops the record.
        self.assertEqual(
            self._silenced_by(rule, rate, 0), [rate.id],
            "_without_runs() keeps the record: its only run for this key is "
            "`failed`, and a failed run did not handle the event",
        )

        # The half a naive fix does NOT get: the run is re-armed, not obeyed.
        # Still `failed` before the tick and configured correctly now, so the
        # attempt the re-arm makes is the one that succeeds.
        self._fix_and_launch(rule)
        first.invalidate_recordset()
        self.assertEqual(
            first.state, "failed",
            "nothing has touched the run yet — the tick is what re-arms it",
        )

        again = self._tick(now=later)
        self.assertEqual(
            again.ids, [first.id],
            "the tick hands back the run it re-armed: same row, same key, "
            "because one key is one run",
        )
        first.invalidate_recordset()
        self.assertEqual(
            first.state, "queued",
            "and it is `queued`, not left `failed`: the drain only ever reads "
            "`queued`, so a run returned still `failed` is one nothing will "
            "ever attempt (OTI-6021's guard)",
        )

        self.env[RUN]._drain_queue()
        self._deliver()
        first.invalidate_recordset()
        self.assertEqual(first.state, "done", first.error)
        self.assertEqual(
            first.attempt_count, 1,
            "the drain made a real attempt on the retried row",
        )
        self.assertEqual(
            len(self.mock.workstreams()), 1,
            "and the automation finally ran: one workstream, from the run that "
            "failed before anything was tried",
        )

        # One key, one run: the recovery re-uses the row, it does not open a
        # second one.
        self.assertEqual(
            self._runs_of(rule).ids, [first.id],
            "the record's event still has exactly one run",
        )
