"""A person's retry: a failed run goes back in the queue, once, and is drained.

Before OTI-5988 a failed automation run was a dead end. It sat in the run history
with its reason, and the drain deliberately never touched it again once
`attempt_count >= MAX_DRAIN_ATTEMPTS` — which is right for the cron ("trying this
again is not going to help") and wrong for the person who has just fixed the
thing the error named. `action_retry()` is their way to say "try it now".

The five criteria are five groups of cases in `TestRetryFailedRun`:

1. **`action_retry()` takes `_lock_for_retry()` and moves `failed → queued` with
   `attempt_count` 0.** Including a spy that proves the existing lock is the one
   taken, because a second lock would be a second place to get "two retries, one
   launch" wrong.
2. **A Retry button on the run form and the run list, visible only on `failed`.**
   Asserted on the arch the web client actually receives (through `get_views`),
   for the manager the screens are for.
3. **Every other state refused, and a run whose rule is gone refused cleanly.**
4. **The same row, the same session, the same transcript.** No second run, no new
   session, no message added or restored.
5. **The drain picks a retried run up and counts the attempt.** A real
   `_drain_queue()` against the mock server: the run that was `failed` with
   `attempt_count == 0` ends `done` with `attempt_count == 1`, one workstream
   created, one run row.

ONE CLASS, NAMED FOR THE TICKET'S TEST COMMAND

`--test-tags /turnstone_integration:TestRetryFailedRun` matches a CLASS by name.
Split into five classes named for their criterion, the command collects nothing,
Odoo reports "0 failed of 0 tests", and the run looks green while proving
nothing — so the five criteria are five groups of cases inside one class.

WHY THE END-TO-END CASE FIXES A RULE RATHER THAN PATCHING THE LAUNCH

The point of the ticket is "I fixed the thing the error named, try again", so the
case does exactly that: a rule set to "Whoever triggered it" cannot launch from a
cron, the drain records `failed` with `attempt_count == 0`, the rule is given a
run-as user, the retry is pressed, and the *next* drain launches it for real
against the mock. Patching `_attempt_launch` would prove that the drain was
reached and not that the retry actually unblocked the launch.

The failure shape in that case is also the ticket's gotcha: a `failed` run with
`attempt_count == 0` is the honest "never got going" case, and resetting the
count to 0 must not be skipped because it is already 0.
"""

from unittest.mock import patch

from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import TurnstoneTransactionCase

RUN = "turnstone.automation.run"
RULE = "turnstone.automation"
MESSAGE = "turnstone.message"

RUN_FORM_VIEW = "turnstone_integration.view_turnstone_automation_run_form"
RUN_LIST_VIEW = "turnstone_integration.view_turnstone_automation_run_list"
RULE_FORM_VIEW = "turnstone_integration.view_turnstone_automation_form"


def _arch(model, env, view_xmlid, view_type):
    """The arch the web client receives for one view, as the user it is for.

    `get_views`, not `ir.ui.view.arch`: the raw arch is what was written, while
    this is what survives group processing — and a button the person cannot see
    is not a button.
    """
    view = env.ref(view_xmlid)
    result = env[model].get_views([(view.id, view_type)])
    return etree.fromstring(result["views"][view_type]["arch"])


def _retry_buttons(root):
    """Every `action_retry` button in an arch, in document order."""
    return root.xpath("//button[@name='action_retry']")


def _shown_for(button, state):
    """Whether the button's own `invisible` expression shows it in `state`.

    Evaluated rather than string-matched: the criterion is "visible only when
    `state == 'failed'`", and comparing the attribute to one spelling of the
    expression would pass on a button that says `state != 'failed'` but is
    attached to the wrong field. The expression is this repository's own XML, so
    `eval` here is reading a fixture, not executing input.
    """
    expression = (button.get("invisible") or "0").strip()
    hidden = eval(expression, {"__builtins__": {}}, {"state": state})  # noqa: S307
    return not hidden


@tagged("post_install", "-at_install")
class TestRetryFailedRun(TurnstoneTransactionCase):
    """A person's retry of a failed run, end to end.

    One class, because the ticket's test command names it
    (`--test-tags /turnstone_integration:TestRetryFailedRun`) and a case in a
    class with another name is a case that command does not run — the run would
    report "0 failed of 0 tests" and look green while proving nothing.

    The fixtures are a rule the drain can really launch (pointed at the mock
    connection) and runs in each state the model can hold.
    """

    def _rule(self, **vals):
        defaults = {
            "name": "Retry rule",
            "company_id": self.env.company.id,
            "agent_id": self.agent.id,
            # `manual`, like the drain's own fixtures: a live trigger would queue
            # runs behind these from the fixture's own writes, and every count
            # in this file would then be a count of the adapter.
            "trigger_type": "manual",
            # No `{{ }}`: a run with no trigger record still renders, so a
            # success here is about the retry and not about the template.
            "prompt_template": "Check the queue.",
            "run_as": "fixed_user",
            "run_as_user_id": self.env.user.id,
        }
        defaults.update(vals)
        return self.env[RULE].create(defaults)

    def _queued_run(self, rule, key="event:1", **vals):
        values = {"automation_id": rule.id, "idempotency_key": key}
        values.update(vals)
        return self.env[RUN].sudo().create(values)

    def _failed_run(self, rule, key="event:1", attempts=1):
        """A run that was tried `attempts` times and failed on the last one."""
        run = self._queued_run(rule, key)
        if attempts:
            run._mark_running()
        run._mark_failed("the server was down")
        return run

    def _deliver(self):
        """Drive the phase-2 delivery this transaction armed, standing in for commit."""
        return self.env[RULE]._deliver_pending()

    def _run_count(self, rule):
        return self.env[RUN].search_count([("automation_id", "=", rule.id)])

    # -- criterion 1: through the one retry lock, failed -> queued, count 0 --

    def test_a_failed_run_goes_back_to_the_queue(self):
        rule = self._rule()
        run = self._failed_run(rule)
        self.assertEqual(run.state, "failed")
        self.assertEqual(run.attempt_count, 1)

        self.assertTrue(run.action_retry())
        run.invalidate_recordset()

        self.assertEqual(run.state, "queued",
                         "a retry must return the run to the queue the drain owns")
        self.assertEqual(run.attempt_count, 0,
                         "the retry clears the drain's attempt ceiling")
        self.assertFalse(
            run.finished_at,
            "a queued run is not finished, so the stamp would be a lie",
        )
        self.assertEqual(
            run.error, "the server was down",
            "the old error is why somebody is retrying; it is kept until the "
            "next attempt records its own",
        )

    def test_a_run_refused_before_it_started_is_retried_with_a_zero_count(self):
        """The gotcha: `failed` with `attempt_count == 0` is a real shape.

        A rule set to "Whoever triggered it" cannot launch from a cron, so the
        drain records `failed` with nothing counted. The retry resets 0 to 0 and
        must do it unconditionally — a "skip the reset when it is already 0"
        shortcut would be a rule with no reader that breaks the first time the
        count is not 0.
        """
        rule = self._rule(run_as="triggering_user", run_as_user_id=False)
        run = self._queued_run(rule, "event:never-started")
        self.env[RUN]._drain_queue()
        run.invalidate_recordset()
        self.assertEqual(run.state, "failed")
        self.assertEqual(run.attempt_count, 0)

        run.action_retry()
        run.invalidate_recordset()

        self.assertEqual(run.state, "queued")
        self.assertEqual(run.attempt_count, 0)

    def test_the_retry_takes_the_one_retry_lock(self):
        """`_lock_for_retry()` is the lock, not a second implementation of one.

        A spy around the real method: a retry that wrote the row without taking
        it would still pass every state assertion above, and would be exactly
        the two-callers-two-launches bug the lock exists to prevent.
        """
        rule = self._rule()
        run = self._failed_run(rule)
        runs = self.env[RUN]
        seen = []
        original = type(runs)._lock_for_retry

        def spy(self_, candidate):
            seen.append(candidate.id)
            return original(self_, candidate)

        with patch.object(type(runs), "_lock_for_retry", spy):
            run.action_retry()

        self.assertEqual(seen, [run.id],
                         "action_retry must claim the run through "
                         "_lock_for_retry(), the one place that serialises two "
                         "retries of the same row")
        run.invalidate_recordset()
        self.assertEqual(run.state, "queued")

    def test_a_retry_does_not_launch_anything_itself(self):
        """It queues; the drain launches. A click is not a launch."""
        rule = self._rule()
        run = self._failed_run(rule)

        run.action_retry()

        self.assertEqual(
            self.mock.workstreams(), [],
            "the retry must not reach the server: there is no permission check, "
            "no rendered prompt and no transaction holding a launch here",
        )
        self.assertFalse(run.session_id, "the retry creates no session")

    def test_a_second_click_is_refused_rather_than_queueing_twice(self):
        rule = self._rule()
        run = self._failed_run(rule)
        run.action_retry()

        with self.assertRaises(UserError) as caught:
            run.action_retry()

        self.assertIn("Queued", str(caught.exception))
        self.assertEqual(run.state, "queued")
        self.assertEqual(self._run_count(rule), 1)

    def test_a_turnstone_user_may_not_retry(self):
        """A retry sends a prompt, so it needs the write bit a User does not have.

        `_lock_for_retry()` browses as superuser, so without the explicit
        `check_access("write")` an ordinary User — read-only on runs — could
        retry one over RPC.
        """
        rule = self._rule()
        run = self._failed_run(rule)

        with self.assertRaises(AccessError):
            run.with_user(self.user).action_retry()

        self.assertEqual(run.state, "failed", "the refusal changed nothing")

    # -- criterion 3: every other state refuses, naming itself ---------------

    def _assert_refused(self, run, label):
        with self.assertRaises(UserError) as caught:
            run.action_retry()
        message = str(caught.exception)
        self.assertIn(label, message,
                      "the refusal must name the state the run is in")
        self.assertIn("only a failed run can be retried", message)

    def test_a_queued_run_is_refused(self):
        rule = self._rule()
        run = self._queued_run(rule, "event:queued")
        self._assert_refused(run, "Queued")
        self.assertEqual(run.state, "queued")

    def test_a_running_run_is_refused(self):
        rule = self._rule()
        run = self._queued_run(rule, "event:running")
        run._mark_running()
        self._assert_refused(run, "Running")
        self.assertEqual(run.state, "running")
        self.assertEqual(run.attempt_count, 1, "a refusal is not an attempt")

    def test_a_done_run_is_refused(self):
        rule = self._rule()
        run = self._queued_run(rule, "event:done")
        run._mark_running()._mark_done()
        self._assert_refused(run, "Done")
        self.assertEqual(run.state, "done")

    def test_a_skipped_run_is_refused(self):
        rule = self._rule()
        run = self._queued_run(rule, "event:skipped")
        run._mark_skipped("the rule's own window suppressed this event")
        self._assert_refused(run, "Skipped")
        self.assertEqual(run.state, "skipped")

    def test_a_run_whose_rule_is_gone_refuses_cleanly(self):
        """The rule was deleted; its runs went with it, and the click says so.

        `automation_id` is `ondelete="cascade"`, so a rule that has gone took
        its runs with it. A person's screen still holds the id, so the click
        reaches `action_retry()` with a run the database no longer has — and the
        answer has to be a sentence, not a `MissingError` or a `KeyError` from
        the lock. Flushed first so the run row is really in the table and the
        cascade is the database's, not a fixture's.
        """
        rule = self._rule()
        run = self._failed_run(rule)
        run_id = run.id
        self.env.flush_all()
        self.env.cr.execute(
            "DELETE FROM turnstone_automation WHERE id = %s", [rule.id],
        )
        self.env.invalidate_all()
        gone = self.env[RUN].sudo().browse(run_id)
        self.assertFalse(gone.exists(), "the cascade must have taken the run")

        with self.assertRaises(UserError) as caught:
            gone.action_retry()

        self.assertIn("no longer exists", str(caught.exception))

    # -- criterion 4: the same row, the same session, the same transcript ----

    def test_a_retry_reuses_the_row_session_and_transcript(self):
        rule = self._rule()
        run = self._queued_run(rule, "event:reuse")
        run_id = run.id
        # A run that got as far as committing its intent has a `draft` session,
        # and the retry must keep it: its id is the workstream id Turnstone is
        # shown, so re-minting it per attempt would re-open the duplicate the
        # idempotency key exists to prevent.
        session = self.env["turnstone.session"].create({
            "name": "Retry fixture session",
            "connection_id": self.connection.id,
        })
        run.write({"session_id": session.id})
        self.env[MESSAGE].create([{
            "session_id": session.id, "sequence": 0,
            "role": "user", "body": "the first attempt's prompt",
        }])
        run._mark_running()
        run._mark_failed("the server was down")
        runs_before = self._run_count(rule)
        messages_before = [m.body for m in session.message_ids]

        run.action_retry()

        self.assertEqual(run.id, run_id)
        self.assertEqual(self._run_count(rule), runs_before,
                         "a retry is not a new event: no second run row")
        self.assertEqual(run.session_id.id, session.id,
                         "the retry must reuse the session the intent committed")
        self.assertEqual(
            [m.body for m in session.message_ids], messages_before,
            "a retry sends nothing and restores nothing: the transcript is the "
            "session's, and it is untouched",
        )
        self.assertEqual(len(self.mock.workstreams()), 0,
                         "and nothing was sent to the server by the click")

    def test_the_retry_leaves_a_sibling_run_alone(self):
        """Retrying one run does not touch another run of the same rule."""
        rule = self._rule()
        failed = self._failed_run(rule, "event:mine")
        other = self._failed_run(rule, "event:theirs")

        failed.action_retry()

        self.assertEqual(failed.state, "queued")
        self.assertEqual(other.state, "failed")
        self.assertEqual(other.attempt_count, 1)


    # -- criterion 2: the button is on the form and list, only on failed -----

    def _buttons_for(self, model, view_xmlid, view_type):
        root = _arch(model, self.env(user=self.admin_user), view_xmlid, view_type)
        return _retry_buttons(root)

    def _assert_only_on_failed(self, buttons, where):
        self.assertEqual(len(buttons), 1, "%s has no single Retry button" % where)
        self.assertTrue(
            _shown_for(buttons[0], "failed"),
            "the Retry button on the %s is not shown on a failed run, which is "
            "the only state it may act on" % where,
        )
        for state in ("queued", "running", "done", "skipped"):
            self.assertFalse(
                _shown_for(buttons[0], state),
                "the Retry button on the %s is offered on a %s run; only a "
                "failed one may be retried" % (where, state),
            )

    def test_the_run_form_has_the_button(self):
        self._assert_only_on_failed(
            self._buttons_for(RUN, RUN_FORM_VIEW, "form"), "run form",
        )

    def test_the_run_list_has_the_button(self):
        self._assert_only_on_failed(
            self._buttons_for(RUN, RUN_LIST_VIEW, "list"), "run list",
        )

    def test_the_rule_forms_runs_tab_has_the_button(self):
        """The embedded list carries it too: that tab is where a person meets a
        failure while reading the rule.

        Asserted on the **declared** arch rather than on `get_views`, because the
        rule form shows `run_ids` through a read-only x2many, and how a client
        renders a button inside one is the client's decision — not something a
        view test should pretend to prove. What this holds is that the button is
        wired into that subview with the same state gate as the others.
        """
        arch = etree.fromstring(self.env.ref(RULE_FORM_VIEW).arch)
        fields = arch.xpath("//field[@name='run_ids']")
        self.assertTrue(fields, "the rule form embeds no run list")
        embedded = [child for child in fields[0] if child.tag == "list"]
        self.assertTrue(embedded, "the run_ids field embeds no list view")
        self._assert_only_on_failed(
            _retry_buttons(embedded[0]), "rule form's Runs tab",
        )

    def test_the_button_is_the_one_method(self):
        """The button calls `action_retry`, which the model actually has."""
        self.assertTrue(
            callable(getattr(type(self.env[RUN]), "action_retry", None)),
            "the view's button must name a method the model implements",
        )


    # -- criterion 5: failed (count 0) -> retry -> drained -> done (count 1) --

    def test_a_retried_run_is_drained_and_the_attempt_is_counted(self):
        rule = self._rule(run_as="triggering_user", run_as_user_id=False)
        run = self._queued_run(rule, "event:fixed-and-retried")

        # 1. The cron tries, and cannot: "Whoever triggered it" has no user
        #    behind an unattended run, so the run is `failed` with nothing tried.
        self.env[RUN]._drain_queue()
        run.invalidate_recordset()
        self.assertEqual(run.state, "failed")
        self.assertEqual(run.attempt_count, 0)
        self.assertEqual(self.mock.workstreams(), [])

        # 2. A person reads the reason, gives the rule a run-as user, and clicks.
        rule.write({"run_as": "fixed_user", "run_as_user_id": self.env.user.id})
        run.action_retry()
        run.invalidate_recordset()
        self.assertEqual(run.state, "queued")
        self.assertEqual(run.attempt_count, 0)

        # 3. The next tick launches it, for real, against the mock server.
        attempted = self.env[RUN]._drain_queue()
        self._deliver()
        run.invalidate_recordset()

        self.assertEqual(attempted.ids, [run.id],
                         "the retried run is the queue's again")
        self.assertEqual(run.state, "done", run.error)
        self.assertEqual(
            run.attempt_count, 1,
            "the drain counted the attempt the retry made possible",
        )
        self.assertEqual(len(self.mock.workstreams()), 1,
                         "one event, one workstream")
        self.assertEqual(self._run_count(rule), 1,
                         "and still one run row: a retry reuses the event's run")

    def test_a_retried_run_still_obeys_the_drain_ceiling(self):
        """The retry resets the count, so the drain's own bound starts over.

        The run is `failed` with the count at the ceiling — the exact row that
        used to sit there forever. After the retry it is `queued` with 0, so the
        drain attempts it again rather than skipping it.
        """
        rule = self._rule()
        run = self._failed_run(rule)
        # The ceiling reached by earlier attempts. Written through the ORM (the
        # field is read-only in the UI, not in code) rather than with raw SQL:
        # this transaction still has the run's own pending writes, and a later
        # flush would put the SQL value back to the one `_mark_running()` set.
        run.write({"attempt_count": 3})
        self.assertEqual(run.attempt_count, 3)

        run.action_retry()
        run.invalidate_recordset()
        self.assertEqual(run.attempt_count, 0)

        self.env[RUN]._drain_queue()
        self._deliver()
        run.invalidate_recordset()
        self.assertEqual(run.state, "done", run.error)
        self.assertEqual(run.attempt_count, 1)
