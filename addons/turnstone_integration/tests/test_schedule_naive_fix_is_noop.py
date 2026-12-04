"""The obvious `_without_runs()` fix is a no-op — measured, so nobody ships it.

THE BUG, AND THE FIX THAT LOOKS LIKE THE FIX

`turnstone_trigger_schedule._without_runs()` drops every record that already has
a run for this window's idempotency key:

    taken = run.search([
        ("automation_id", "=", rule.id),
        ("idempotency_key", "in", keys),
    ])

**No state filter.** With `schedule_interval_minutes > 0` that self-heals at the
next bucket, because the next window mints a new key. With
`schedule_interval_minutes == 0` the key is `schedule:<model>,<id>:0` forever, so
a record whose only run is `failed` is "already fired for" permanently, and the
scanner never looks at it again. (That is the bug; `TestScheduleWindowZero` is
where it is proven.)

The fix a reader reaches for is one line: narrow the `taken` search to
`WINDOW_STATES`, so a run that **failed** is not "already fired for". It reads
as the whole fix, and it is not. This suite exists to stop the next worker
writing it, believing it, and closing the ticket.

WHAT IT ACTUALLY DOES

Dropping the `failed` key gets the record past `_without_runs()` — and that is
the end of the effect. It reaches `_enqueue()`, which calls
`_open_for_event(rule, <the same key>)`, which calls `_find_by_key()`. That
lookup is **keyed, not state-filtered, on purpose** (OTI-5991): a failed run is
still this event's run. So `_open_for_event()` returns the existing `failed` row
with `created=False`, `_enqueue()` returns it untouched, and nothing is ever
written to `queued`. The drain searches `state = 'queued'`, so it never claims
the run, never attempts it, and no prompt reaches the server. The run stays
`failed` forever, exactly as before — only now the scan looks busier.

The real fix re-arms the failed run through `_lock_for_retry()`
(`failed → queued`), so the drain makes the attempt and `MAX_DRAIN_ATTEMPTS`
still bounds it. That is OTI-6022, and this file is what tells it apart from the
one-line version.

WHY THE NAIVE FIX IS MODELLED HERE, AND ONLY HERE

A test cannot prove what a change that is not in the tree does unless it applies
that change. So `_naive_without_runs()` below is a transcription of the product
method with the one-line change in it, patched over the real method for the
length of a case. The model lives in the test, never in `models/`: this ticket's
deliverable is a measurement, and a product change would defeat it.

Everything downstream of the filter is the **product's own code** — the real
`_fire_rule()` loop, the real `_enqueue()`, the real `_open_for_event()`, the
real drain. Only the eight lines that decide "is this record taken" are
modelled, which is exactly the boundary the fix is on.

THE GUARD THAT STAYS USEFUL AFTER THE REAL FIX LANDS

`test_a_failed_run_returned_by_a_real_scan_means_the_naive_fix_went_in_alone`
runs the **unpatched** scanner and asserts the invariant both correct
implementations satisfy and the naive fix breaks:

    a run the scanner hands back was queued by it — never one that is still
    `failed`

- today (the scanner drops the record): no run is returned, so it holds;
- OTI-6022, landed (the record is re-armed to `queued` before it is returned):
  it holds, and the guard needed no edit;
- the naive fix alone (the failed run comes back as "queued"): it fails, with
  the sentence the naive-fix author needs to read.

That is what makes this suite RED-proof by construction without pinning
today's behaviour: it is green for both acceptable states and red for the one
that is not. The model cases below are the *explanation* of why; this case is
the *guard*.

RUNNING IT

    OTI_TEST_REQUIRE_TESTS=1 OTI_TEST_SUBNET=10.98.100.0/24 \\
        scripts/test-odoo.sh /turnstone_integration:TestScheduleNaiveFixIsNoop

`--test-tags` matches a **class by name**, so one class — and read the count and
the case names in the log, because a filter naming a class that does not exist
collects nothing and exits 0.
"""

from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged

from odoo.addons.turnstone_integration.models.turnstone_automation_run import (
    WINDOW_STATES,
)
from odoo.addons.turnstone_integration.models.turnstone_trigger_schedule import (
    TurnstoneTriggerSchedule,
)

from .test_trigger_schedule import TriggerScheduleCase

RUN = "turnstone.automation.run"
RATE = "res.currency.rate"

#: The bucket a `schedule_interval_minutes == 0` rule always computes. Named
#: rather than written as a bare `0` in the assertions because it is a claim
#: about the key (`schedule:<model>,<id>:0`, forever), not a magic number.
NO_WINDOW_BUCKET = 0


def _naive_without_runs(self_model, rule, records, bucket):
    """`_without_runs()` with the naive fix in it: `failed` keys are not "taken".

    A transcription of the product method with **one** change — the `taken`
    search is narrowed to `WINDOW_STATES`, so a run that failed for this bucket
    stops counting as "already fired for". That is the entire fix a reader
    reaches for, and it is applied here, in the test, so its effect can be
    measured without shipping it.

    Note what the filter also does, because it is not what its author means: a
    `skipped` run is dropped from "taken" as well, for the same reason. Both are
    states the scanner is right to treat as handled-so-far and wrong to treat as
    permanently handled.
    """
    if not records:
        return records
    keys = [TurnstoneTriggerSchedule.event_key(record, bucket) for record in records]
    taken = self_model.env[RUN].sudo().search([
        ("automation_id", "=", rule.id),
        ("idempotency_key", "in", keys),
        ("state", "in", list(WINDOW_STATES)),
    ]).mapped("idempotency_key")
    if not taken:
        return records
    already = set(taken)
    return records.filtered(
        lambda record: TurnstoneTriggerSchedule.event_key(record, bucket) not in already
    )


@tagged("post_install", "-at_install")
class TestScheduleNaiveFixIsNoop(TriggerScheduleCase):
    """One class, because the test command names it (`--test-tags` matches classes)."""

    # -- fixtures ----------------------------------------------------------

    def _rule(self, **vals):
        """A `window == 0` schedule rule that cannot be started unattended.

        Both halves are load-bearing:

        * `schedule_interval_minutes = 0` makes the key the record forever
          (`schedule:<model>,<id>:0`), so the failed key is still this record's
          key on every later tick — no bucket boundary, no clock, no flake.
        * `run_as = "triggering_user"` with no triggering user is how a drained
          run lands `failed` **through the product's own launch path**
          (`_attempt_launch` refuses before a session exists and before any
          HTTP), so the failed row under test is not a fixture poking `write()`.
        """
        return super()._rule(
            schedule_interval_minutes=0,
            run_as="triggering_user",
            run_as_user_id=False,
            **vals
        )

    def _failed_schedule_run(self, rule, record, now):
        """The record's one run, `failed`, and nothing on the mock.

        The scan queues it and the drain makes one attempt as nobody; the rule's
        "Whoever triggered it" refuses that before a session and before the
        request, so the run lands `failed` with `attempt_count == 0` — the
        OTI-5988 shape ("tried and refused before anything was attempted"). No
        `state` is written by this fixture.
        """
        first = self._tick(now=now)
        self.assertEqual(len(first), 1, "the first tick queues the due record")
        self.assertEqual(first.state, "queued", "and the drain has not run yet")

        self.env[RUN]._drain_queue()
        first.invalidate_recordset()

        self.assertEqual(first.state, "failed", first.error)
        self.assertEqual(
            first.attempt_count, 0,
            "refused before anything was tried — an unattended run cannot run "
            "as \"whoever triggered it\"",
        )
        self.assertEqual(
            self.mock.workstreams(), [],
            "and nothing reached the server: the refusal happens before any HTTP",
        )
        return first

    def _spy_open_for_event(self):
        """Record every `_open_for_event()` answer. Returns `(patcher, log)`.

        The step this suite has to *name* is "`_open_for_event()` returns the
        existing failed run with `created=False`", and `created` is not visible
        from outside: `_enqueue()` swallows it into a debug log line. A spy is
        the only way to assert on the answer rather than on its consequence.
        """
        original = type(self.env[RUN])._open_for_event
        seen = []

        def spy(self_model, automation, idempotency_key, **kwargs):
            run, created = original(
                self_model, automation, idempotency_key, **kwargs
            )
            seen.append({
                "key": idempotency_key,
                "run": run.id,
                "created": created,
                "state": run.state,
            })
            return run, created

        return patch.object(type(self.env[RUN]), "_open_for_event", spy), seen

    def _naive_scan(self, now):
        """One real scan with only `_without_runs()` replaced by the naive fix."""
        schedule = type(self.env["turnstone.trigger.schedule"])
        with patch.object(schedule, "_without_runs", _naive_without_runs):
            return self._tick(now=now)

    def _runs_for_key(self, rule, key):
        return self.env[RUN].sudo().search([
            ("automation_id", "=", rule.id),
            ("idempotency_key", "=", key),
        ])

    # -- the control: today, the filter is what stops the record ------------

    def test_the_control_the_real_scanner_drops_the_record_before_enqueue_sees_it(self):
        """The bug's mechanism, as the baseline the naive fix is measured against.

        A record whose only run for this bucket is `failed` is dropped by
        `_without_runs()`, so `_enqueue()` is never called at all — that is why
        the one-line fix looks like it must help. The *bug* itself is
        `TestScheduleWindowZero`'s subject; this case exists so the next one can
        say "the difference is the filter and nothing else".
        """
        rule = self._rule()
        record = self._rate()
        now = fields.Datetime.now()
        run = self._failed_schedule_run(rule, record, now)

        key = TurnstoneTriggerSchedule.event_key(record, NO_WINDOW_BUCKET)
        self.assertEqual(
            run.idempotency_key, key,
            "with no window the key is the record, so this failed run is what "
            "every later tick would have to answer to",
        )

        patcher, seen = self._spy_open_for_event()
        with patcher:
            again = self._tick(now=now)

        self.assertEqual(again.ids, [], "the real scanner queues nothing")
        self.assertEqual(
            seen, [],
            "and `_enqueue()` is never reached: `_without_runs()` dropped the "
            "record before the loop that calls it",
        )

    # -- the naive fix: it gets past the filter, and no further -------------

    def test_the_naive_fix_does_reach_enqueue_with_the_same_key(self):
        """Step 1 of the proof: the filter drops the `failed` key, so it is handed over.

        Under the naive fix the record survives `_without_runs()` and reaches
        `_enqueue()` — with **the same** idempotency key the failed run already
        holds. That is the whole of what the one-line change buys, and it is why
        the next step decides the outcome.
        """
        rule = self._rule()
        record = self._rate()
        now = fields.Datetime.now()
        run = self._failed_schedule_run(rule, record, now)
        key = run.idempotency_key
        before = len(self._runs_for_key(rule, key))

        patcher, seen = self._spy_open_for_event()
        with patcher:
            again = self._naive_scan(now)

        self.assertEqual(len(seen), 1, "the record reached `_enqueue()`")
        self.assertEqual(
            seen[0]["key"], key,
            "and it presented the same key the failed run holds — the record "
            "plus its (absent) window, unchanged",
        )
        self.assertEqual(
            again.ids, [run.id],
            "the scan hands back the failed run as its answer, which is what a "
            "naive-fix author reads as \"it fired\"",
        )
        self.assertEqual(
            len(self._runs_for_key(rule, key)), before,
            "but no second run was created: one key is one run, always",
        )

    def test_open_for_event_answers_the_failed_run_with_created_false(self):
        """Step 2: `_find_by_key()` finds the failed run, so nothing is created.

        `_find_by_key()` has no state filter on purpose (OTI-5991) — a failed
        run **is** this event's run — so `_open_for_event()` answers
        `(the failed run, False)`. `created=False` is the contract for "this
        event already has its row"; `_enqueue()` obeys it and writes nothing.
        """
        rule = self._rule()
        record = self._rate()
        now = fields.Datetime.now()
        run = self._failed_schedule_run(rule, record, now)

        patcher, seen = self._spy_open_for_event()
        with patcher:
            self._naive_scan(now)

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["run"], run.id, "the answer is the existing row")
        self.assertFalse(
            seen[0]["created"],
            "`_open_for_event()` returned `created=False`: the record was not "
            "opened as an event, it was answered with the run it already had",
        )
        self.assertEqual(
            seen[0]["state"], "failed",
            "and that run is still `failed` — nothing moved it",
        )

    def test_nothing_is_queued_so_the_drain_never_attempts_the_record(self):
        """Step 3: nothing is `queued`, so the drain never looks at the run again.

        This is the consequence the one-line fix is supposed to produce and does
        not. `_drain_queue()` searches `state = 'queued'` only, so a run left
        `failed` is invisible to it: no attempt, no session, no prompt, no
        change of state. The record is exactly as silenced as before the fix.
        """
        rule = self._rule()
        record = self._rate()
        now = fields.Datetime.now()
        run = self._failed_schedule_run(rule, record, now)

        self._naive_scan(now)

        self.assertFalse(
            self.env[RUN].sudo().search([("state", "=", "queued")]),
            "the naive fix queues nothing at all",
        )
        attempted = self.env[RUN]._drain_queue()
        self.assertEqual(
            attempted.ids, [],
            "and the drain has nothing to attempt: it only ever reads `queued`",
        )
        self.assertEqual(
            self.mock.workstreams(), [],
            "so the record's prompt never reaches the server, however many "
            "ticks run",
        )

        run.invalidate_recordset()
        self.assertEqual(
            run.state, "failed",
            "the run is still `failed` with its original reason — the one-line "
            "fix changed the scanner's bookkeeping and the outcome not at all",
        )
        self.assertEqual(run.attempt_count, 0, "and counted no attempt")

    # -- the guard: red for the naive fix alone, green for both real states --

    def test_a_failed_run_returned_by_a_real_scan_means_the_naive_fix_went_in_alone(self):
        """The invariant a correct scanner keeps: it never hands back a dead run.

        A scan's return value means "these runs were queued for these events".
        Two implementations satisfy that, and both are green here:

        * the scanner drops the record because its run is `failed` (today); and
        * the scanner re-arms the failed run to `queued` before returning it,
          through `_lock_for_retry()` (OTI-6022).

        The naive fix satisfies neither: it returns the failed run as if it had
        queued it. So this case fails for exactly the change this ticket exists
        to refute, and needs no edit when the real fix lands.
        """
        rule = self._rule()
        record = self._rate()
        now = fields.Datetime.now()
        run = self._failed_schedule_run(rule, record, now)

        # Rule out a vacuous pass: the record must be genuinely due, and the
        # failed run must hold exactly the key the scan would fire it under.
        # Otherwise "nothing came back failed" could simply mean "nothing was
        # ever a candidate".
        due = self.env["turnstone.trigger.schedule"]._due_records(
            rule, self.env[RATE], rule.schedule_date_field, now,
        )
        self.assertEqual(
            due.ids, [record.id],
            "the record is due, so the scan genuinely considered it",
        )
        self.assertEqual(
            run.idempotency_key,
            TurnstoneTriggerSchedule.event_key(record, NO_WINDOW_BUCKET),
            "and the failed run holds the key this record would be fired under",
        )

        returned = self._tick(now=now)

        offenders = returned.filtered(lambda candidate: candidate.state == "failed")
        self.assertFalse(
            offenders,
            "The scanner returned run %(run)s as one of the runs it queued, and "
            "that run is still `failed` with key %(key)s. The run still exists "
            "with key %(key)s and `_open_for_event` returns it; dropping the "
            "failed key from the scanner does not re-queue it. "
            "Either re-arm it through `_lock_for_retry()` (failed -> queued) so "
            "the drain makes the attempt, or leave the record dropped — a run "
            "that comes back `failed` is a run nothing will ever attempt."
            % {
                "run": ",".join(str(run_id) for run_id in offenders.ids),
                "key": run.idempotency_key,
            },
        )
        if returned:
            self.assertEqual(
                set(returned.mapped("state")), {"queued"},
                "anything the scanner returns must be queued for the drain — "
                "that is what returning it claims",
            )
