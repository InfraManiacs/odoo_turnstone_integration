"""The obvious `_without_runs()` fix is a no-op — and this file still says why.

THE BUG, THE FIX THAT LOOKS LIKE THE FIX, AND THE FIX THAT IS THE FIX

`turnstone_trigger_schedule._without_runs()` used to drop every record that
already had a run for this window's idempotency key:

    taken = run.search([
        ("automation_id", "=", rule.id),
        ("idempotency_key", "in", keys),
    ])

**No state filter.** With `schedule_interval_minutes > 0` that self-heals at the
next bucket, because the next window mints a new key. With
`schedule_interval_minutes == 0` the key is `schedule:<model>,<id>:0` forever, so
a record whose only run is `failed` was "already fired for" permanently, and the
scanner never looked at it again. That was the bug OTI-6020 measured and
`TestScheduleWindowZero` is where it is proven and fixed.

The fix a reader reaches for is one line: narrow that `taken` search to
`WINDOW_STATES`, so a run that **failed** is not "already fired for". It reads as
the whole fix, and **it is not** — which is what this file exists to record.

WHY UN-FILTERING ALONE IS NOT ENOUGH (the finding this file keeps)

Dropping the `failed` key gets the record past `_without_runs()` — and that is
the end of the effect. It reaches `_enqueue()`, which calls
`_open_for_event(rule, <the same key>)`, which calls `_find_by_key()`. That
lookup is **keyed, not state-filtered, on purpose** (OTI-5991): a failed run is
still this event's run. So `_open_for_event()` returns the existing `failed` row
with `created=False`, `_enqueue()` returns it untouched, and nothing is ever
written to `queued`. The drain searches `state = 'queued'`, so it never claims
the run, never attempts it, and no prompt reaches the server. The run stays
`failed` forever, exactly as before — only now the scan looks busier.

**So the record must be re-armed, not merely un-filtered.** The real fix is two
halves (OTI-6022):

1. `_without_runs()` narrows `taken` to `WINDOW_STATES`, **for bucket 0 only** —
   the window that can never mint a new key. With a window the next bucket fires
   a new run, so that path is left exactly as it was (OTI-6020's CASE 1 asserts
   it and needed no edit).
2. `_fire_rule()` takes the row `_enqueue()` answers with and, when it is still
   `failed`, calls `_rearm_for_retry()` — `_lock_for_retry()`, then
   `failed -> queued` — before returning it. `attempt_count` is not reset, so
   `MAX_DRAIN_ATTEMPTS` still bounds it; at the ceiling the tick adds nothing and
   the run stays `failed` with its reason for a person to read.

Both halves are load-bearing, and the second is the one a one-line-fix author
does not write. Anything that queues a `failed` run without moving it to
`queued` has changed the bookkeeping and the outcome not at all.

WHAT THIS FILE ASSERTS NOW, AND WHY IT IS THE POST-#6022 BASELINE

This file is a **measurement** suite: it names the behaviour the naive fix is
measured against, rather than testing a product promise of its own. OTI-6021
wrote its two control cases against the *bug's baseline* — "the real scanner
queues nothing" — and #6022 removed that baseline. They are therefore rewritten
here to assert what replaced it, and they agree with OTI-6022's own
`test_schedule_window_zero.py` from the other direction:

* ``test_the_control_the_real_scanner_rearms_the_record_once_with_the_same_key``
  — the real scanner hands the record back **once**, as the **same row**, under
  the **same key**, re-armed to `queued`; and
* ``test_the_control_the_rearmed_record_is_drained_once_and_never_duplicated`` —
  that queued row is the one the drain attempts, so the record is genuinely
  retried, and it is still exactly **one** run for its key.

Between them every claim the ticket impossible-to-miss list makes is asserted:
*once* (a second tick adds nothing, and the key has exactly one run), *the same
key* (asserted on both `_enqueue()`'s argument and the row's stored key), and
*re-armed* (the state a scan returns is `queued`, never `failed`).

A control that only said "it is queued" would leave "queued how many times,
under which key, and is the row it returns actually live" unasserted — which is
precisely the defect class this file was written to catch, so all three are
asserted explicitly rather than implied.

The naive fix itself is **not modelled here any more**, and that is deliberate: a
model of a change that is not in the tree measures a product that no longer
exists, and OTI-6022's landed code would have to be patched *back out* for the
model to mean what it used to. The finding survives where it is useful — in this
docstring, and in the guard below — without a second, drifting copy of
`_without_runs()`/`_fire_rule()` to keep true.

ONE CLASS, NAMED FOR THE TEST COMMAND

`--test-tags /turnstone_integration:TestScheduleNaiveFixIsNoop` matches a CLASS
by name, so both cases are methods of one class. A filter naming a class that
does not exist collects nothing and exits 0, so read the count and the case
names in the log, not only the verdict.

RUNNING IT

    OTI_TEST_REQUIRE_TESTS=1 OTI_TEST_SUBNET=<free /24> \\
        scripts/test-odoo.sh /turnstone_integration:TestScheduleNaiveFixIsNoop
"""

from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged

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

        The step these controls have to *name* is "`_open_for_event()` answers
        the existing failed run with `created=False`", and `created` is not
        visible from outside: `_enqueue()` swallows it into a debug log line. A
        spy is the only way to assert on the answer rather than on its
        consequence — and the answer is what proves the key did **not** change
        on the way to the re-arm.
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

    def _runs_for_key(self, rule, key):
        return self.env[RUN].sudo().search([
            ("automation_id", "=", rule.id),
            ("idempotency_key", "=", key),
        ])

    # -- control 1: the record is queued once, as the same row, same key ----

    def test_the_control_the_real_scanner_rearms_the_record_once_with_the_same_key(self):
        """The real scanner queues the record once, with the key it already held.

        This case used to assert the **bug's baseline** — \"the real scanner
        queues nothing\", because `_without_runs()` dropped the record before
        `_enqueue()` ever saw it. OTI-6022 removed that baseline, so what is
        asserted now is what replaced it, in the terms the finding is written in:

        * the scan reaches `_enqueue()` **once**, for this one record;
        * it presents **the same key** the failed run already holds — the record
          plus its (absent) window, unchanged;
        * `_open_for_event()` answers the **same row** with `created=False`, so
          no second run is opened: one key is one run, always (OTI-5991); and
        * what comes back is that row **re-armed to `queued`**, never still
          `failed` — which is the half the one-line filter could not produce and
          the reason this file exists at all.

        Then a second tick in the same (and only) bucket adds nothing, because
        the re-armed run now holds the key and `queued` is in `WINDOW_STATES`.
        That is *once* in the scanner's own terms, not merely one row on disk.
        """
        rule = self._rule()
        record = self._rate()
        now = fields.Datetime.now()
        run = self._failed_schedule_run(rule, record, now)

        key = TurnstoneTriggerSchedule.event_key(record, NO_WINDOW_BUCKET)
        self.assertEqual(
            run.idempotency_key, key,
            "with no window the key is the record, so this failed run is what "
            "every later tick has to answer to",
        )

        patcher, seen = self._spy_open_for_event()
        with patcher:
            again = self._tick(now=now)

        self.assertEqual(
            len(seen), 1,
            "the real scanner reaches `_enqueue()` exactly once: the narrow "
            "filter kept the one due record and there is one of them",
        )
        self.assertEqual(
            seen[0]["key"], key,
            "and it presents the same key the failed run already holds — the "
            "record plus its (absent) window, unchanged. `_without_runs()` "
            "un-filtering it did not mint a new event.",
        )
        self.assertEqual(
            seen[0]["run"], run.id,
            "`_open_for_event()` answered with the existing row, not a new one: "
            "one key is one run, always (OTI-5991)",
        )
        self.assertFalse(
            seen[0]["created"],
            "`created=False` is the contract for `this event already has its "
            "row`, and it is why un-filtering alone wrote nothing to `queued`",
        )
        self.assertEqual(
            seen[0]["state"], "failed",
            "the row `_enqueue()` answered with was still `failed` at that "
            "point — the re-arm happens at the call site, after the answer",
        )

        self.assertEqual(
            again.ids, [run.id],
            "the real scanner queues the record, once — the same run it was "
            "answered with, now re-armed. It used to return nothing here.",
        )
        run.invalidate_recordset()
        self.assertEqual(
            run.state, "queued",
            "re-armed `failed -> queued` through `_lock_for_retry()`: a row "
            "left `failed` is one the drain never reads, which is the whole of "
            "the finding this file records",
        )
        self.assertEqual(
            set(again.mapped("state")), {"queued"},
            "and every run a scan returns is live for the drain — a run that "
            "came back still `failed` would be claiming an event nothing will "
            "ever attempt",
        )
        self.assertEqual(
            self._runs_for_key(rule, key).ids, [run.id],
            "still the record's only run for that key — `once` means one row, "
            "not one row per tick",
        )

        # The "once", in the scanner's own terms: the re-armed run now holds the
        # key in a state `_without_runs()` counts, so the next tick queues
        # nothing. This is not the bug coming back — it is the run being already
        # on its way, which is exactly what the filter is for.
        self.assertEqual(
            self._tick(now=now).ids, [],
            "a second tick adds nothing: the re-armed run holds the key, and "
            "`queued` is one of `WINDOW_STATES`",
        )
        self.assertEqual(
            self._runs_for_key(rule, key).ids, [run.id],
            "so the record still has exactly one run after two ticks",
        )

    # -- control 2: that run is drained once, and never duplicated ---------

    def test_the_control_the_rearmed_record_is_drained_once_and_never_duplicated(self):
        """The re-armed row is the one the drain attempts — and it is still one run.

        This case replaces "the naive fix queues nothing at all, so the drain
        never attempts the record" (:344). With the record re-armed, the drain
        **does** claim it, and that is the observable difference between the
        shipped fix and the one-line filter: `_drain_queue()` searches
        `state = 'queued'` only, so a run left `failed` is invisible to it.

        The attempt still fails — the rule is still "whoever triggered it" with
        nobody behind the crank, and this ticket's fixture deliberately leaves it
        that way — so `attempt_count` is still 0, because `_fail_run()` refuses
        before anything is tried and counts nothing. The proof that it was
        attempted at all is `_drain_queue()`'s return value: the run it claimed
        and handed to `_attempt_launch()`. A green here cannot mean "nothing
        fired": the row is re-armed, claimed and refused, in that order.
        """
        rule = self._rule()
        record = self._rate()
        now = fields.Datetime.now()
        run = self._failed_schedule_run(rule, record, now)
        key = run.idempotency_key

        rearmed = self._tick(now=now)
        self.assertEqual(
            rearmed.ids, [run.id],
            "the real scanner re-arms the record's failed run rather than "
            "dropping it — this is the baseline the naive fix never reached",
        )
        run.invalidate_recordset()
        self.assertEqual(run.state, "queued", "and that is what makes it visible")

        attempted = self.env[RUN]._drain_queue()
        self.assertEqual(
            attempted.ids, [run.id],
            "so the drain does attempt the record: same row, same key. Under "
            "the one-line filter this list was empty and the record was as "
            "silenced as before.",
        )
        run.invalidate_recordset()
        self.assertEqual(
            run.state, "failed",
            "it is refused again, by the same misconfiguration this fixture "
            "built in — the fix makes the record retryable, it does not make a "
            "\"whoever triggered it\" rule runnable unattended",
        )
        self.assertEqual(
            run.attempt_count, 0,
            "`_fail_run()` refuses before anything is tried and deliberately "
            "counts nothing, so `MAX_DRAIN_ATTEMPTS` is not spent on a refusal "
            "that never reached the server",
        )
        self.assertEqual(
            self.mock.workstreams(), [],
            "and nothing reached the server: the refusal happens before any HTTP, "
            "so this is a retry that was made, not a prompt that was delivered",
        )

        # The "never duplicated" half: two ticks and a drain later, the record's
        # event still has exactly one run. A re-arm that opened a fresh row, or
        # a filter that let the same key through twice, would show up here.
        self.assertEqual(
            self._runs_for_key(rule, key).ids, [run.id],
            "the record's event still has exactly one run — the recovery "
            "re-uses the row, it does not open a second one",
        )
        self.assertEqual(
            self.env[RUN].sudo().search([("automation_id", "=", rule.id)]).ids,
            [run.id],
            "and the rule has no other run at all, on any key",
        )
