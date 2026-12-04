"""One firing of a rule: did we start a session for this event, and how did it go.

WHY THIS EXISTS

`turnstone.automation` is the trusted configuration — when to ask, what to ask,
who to ask. A run is the *other* half: the fact that a particular event met a
particular rule at a particular moment. Without a row per attempt there is no
answer to "did the ticket that arrived at 09:14 ever reach the agent", and no
place to put the answer "no, because".

Three properties matter more than the field list, and each one is a decision:

**A run is keyed, not counted.** `idempotency_key` identifies the *event* — a
webhook delivery id, a message id, a record write — and is unique per rule.
A retried webhook, a cron that overlaps itself, a server action that runs twice
because the transaction was retried: all of them arrive with the same key, and
the second arrival is answered with the first run instead of starting a second
session. Turnstone's create endpoints have no idempotency of their own, so this
is the only thing standing between a retry and a duplicate transcript. Because
the key is what makes that true, it cannot be edited afterwards
(`IMMUTABLE_FIELDS`): a run that could be re-keyed could be made to answer for
another event, and the unique constraint would mean nothing.

**State moves along a graph, through methods.** `queued → running → done |
failed`, plus `queued → skipped` for the decisions taken before anything is
attempted, and `failed → running` for a retry. A *person* may also put a failed
run back in the queue (`failed → queued`, `action_retry()`, OTI-5988), because
the drain skips a run once `attempt_count >= MAX_DRAIN_ATTEMPTS` and the only
thing that clears that ceiling is a person deciding the reason is gone. `write()`
refuses any other move and the `_mark_*` methods are the only places that move a
run in normal code, so "how did this get to done without ever starting" is not a
question anyone has to ask. `done` and `skipped` are terminal: a new event is a
new run, not a reopened old one — otherwise the history stops being a history.

**The prompt is not kept unless someone asked for it.** A rendered prompt is
built from business records: a customer's name, an address, the body of a
message. Storing it on every run would put that data in a second place by
default, so `turnstone.automation.store_prompt` decides, and this model enforces
the decision in both directions — `_record_prompt()` is a no-op when the rule
does not keep prompts, and a direct write of `prompt` on such a rule raises
rather than silently retaining customer data (silently ignoring the write would
be worse: the caller would believe it was stored).

WHAT A STATE MEANS — AND WHAT IT DOES NOT

The states describe the *launch*, not the agent's work. `done` means "a
Turnstone session exists and the prompt was delivered to it"; from there the
session has its own `state` (`thinking`, `attention`, `closed`, …) and its own
transcript. A run cannot honestly claim the agent finished — and a run whose
session later fails stays `done`, because the launch did succeed. `error`
therefore answers "why did this event not reach an agent", which is the
question a person actually asks.

**A `done` run's session is polled, and only READ (OTI-5976).** Nothing opens a
headless chat, so before `_poll_launched_sessions()` existed an automation that
hit a tool approval sat in `attention` forever: `has_pending_approval` was
written by `turnstone.session.sync_from_server()` and nothing called it for a
headless session. The poll walks the sessions of `done` runs through that same
sync — never a second fetch path, so the bounded retry in the client
(OTI-5969) applies and one transient 404 cannot clear a transcript — and it
sends, approves and cancels nothing. It also never moves a run: `done` is
still the truth about the launch, and "the agent is waiting on a person" is
the session's own state.
"""

import logging
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .redaction import redact
from .turnstone_client import TurnstoneError

_logger = logging.getLogger(__name__)

# The state graph. `done` and `skipped` are terminal by having no successors: a
# later event is a new run with its own key, never a reopened row — a history
# that can be rewritten is not a history.
#
# `failed → queued` is a PERSON's retry (`action_retry()`, OTI-5988), and it is a
# different move from the automatic one: the launch service retries in place
# (`failed → running`) because it has the event and its record in hand, while a
# person only has the row — so their retry goes back to the queue, and the drain
# (which owns every `queued` run) makes the next attempt. Nothing leaps straight
# to `running` on a click: that would be a launch with no transaction, no
# permission check and no prompt.
ALLOWED_TRANSITIONS = {
    "queued": ("running", "failed", "skipped"),
    "running": ("done", "failed"),
    "failed": ("queued", "running"),
    "done": (),
    "skipped": (),
}

# States that count as "this event is already being handled" for a rule's
# dedupe window. A failed run is deliberately absent: it did not handle the
# event, so suppressing the next one would drop the event entirely. A skipped
# run is absent for the same reason — it is a decision *not* to handle it.
WINDOW_STATES = ("queued", "running", "done")

# The fields that give a run its identity. Frozen after create: see the module
# docstring on why a re-keyable run makes the unique constraint worthless.
IMMUTABLE_FIELDS = (
    "automation_id",
    "idempotency_key",
    "dedupe_token",
    "trigger_res_model",
    "trigger_res_id",
)

# An error message is for a person reading a run history, not a stack dump. It
# is capped so a 40-line HTML error page cannot become the record, and cut with
# a visible marker so nobody mistakes a truncated message for the whole one.
MAX_ERROR_CHARS = 2000

# The `pg_try_advisory_xact_lock` namespace the drain claims runs under. Its own
# value ("TSDR", well inside int4) rather than a shared one: a drain lock and a
# session-sync lock must never be mistaken for each other, and advisory locks
# are keyed on (namespace, id) so two namespaces cannot collide.
DRAIN_LOCK_NAMESPACE = 0x54534452

# How many `queued` runs one cron tick will attempt. A queue can be long after
# an outage, and one tick must not run for hours: the rest are picked up by the
# next tick, which is a minute away. The drain is safe to under-serve and unsafe
# to over-serve, so this is a ceiling on a batch rather than a target.
DRAIN_BATCH_SIZE = 50

# How many times a run may be attempted by the drain before it is left `failed`.
# A launch that fails for a transient reason is worth retrying; one that fails
# for a *configuration* reason (no run-as user, a prompt that will not render)
# is not, and retrying it forever would turn a visible `failed` run into a log
# nobody reads. The drain only picks `queued` runs, so a failure is a real
# attempt, not a refusal before trying.
MAX_DRAIN_ATTEMPTS = 3

#: `ir.config_parameter` key for how often the drain cron runs, in minutes. One
#: value for the whole deployment: how fast this instance turns queued runs into
#: sessions is a property of its queue, not of any one rule.
DRAIN_INTERVAL_PARAM = "turnstone_integration.drain_interval_minutes"

#: The interval used when the parameter is unset or unusable. One minute is the
#: shortest interval Odoo's cron scheduler supports, and a queued run is an
#: event a person is waiting on, so the default is "as soon as it can".
DRAIN_INTERVAL_MINUTES = 1

#: The cron row's xmlid, so `_sync_drain_interval()` can find the row it is
#: supposed to configure without a search that could match a hand-made cron.
DRAIN_CRON_XMLID = "turnstone_integration.ir_cron_turnstone_drain_runs"

# How many launched sessions one poll tick will re-sync. Each one is an HTTP
# read (up to the client's own retry bound), so this is a ceiling on how long a
# tick may run rather than a target: a session not reached this time is reached
# next time, five minutes later, and nothing is lost by waiting.
POLL_BATCH_SIZE = 50

# The `pg_try_advisory_xact_lock` namespace the poll claims SESSIONS under, for
# "one poller per session". A third value of its own, not `DRAIN_LOCK_NAMESPACE`
# and not the session module's `SESSION_LOCK_NAMESPACE`, because advisory locks
# are keyed on (namespace, id) and the id here is a session id: sharing the
# drain's namespace would make a poll of session 42 and a drain of run 42 the
# same lock, and each would refuse the other forever. The mechanism is
# deliberately the same as `_claim_for_drain()`'s (try, not block; transaction
# scoped; then a state re-read) — only the key is different.
POLL_LOCK_NAMESPACE = 0x5453504C  # "TSPL", well inside int4

#: The poll cron's xmlid. Named so a test can read the record it ships, and so a
#: later change can find it without matching a hand-made cron by name.
POLL_CRON_XMLID = "turnstone_integration.ir_cron_turnstone_poll_launched"

# Session states the poll skips, and why this is the whole list:
#
# * `closed` — the workstream is finished. Nothing will move again, the local
#   transcript is the only copy there is, and a sync would only ask a server
#   about a conversation nobody will reply into.
#
# Deliberately NOT skipped:
#
# * `error` — Turnstone reports a failed TURN that way as well as a lost
#   workstream, and a turn can be retried and recover. The lost-workstream case
#   is excluded by `remote_gone` (`_record_remote_gone()` sets it in the same
#   write), so skipping `error` here would only blind the poll to a session that
#   is recovering.
# * `draft` — a draft with no `ws_id` is already excluded by the workstream
#   check, and one that HAS a workstream is a mirror worth reading.
POLL_SKIP_STATES = ("closed",)

# What a credential looks like when a client library prints a request lives in
# `models/redaction.py`, shared with `TurnstoneClient` — the client's own warning
# line is written before any run exists, and two copies of these patterns would
# let one drift and re-open the leak the other closed.


class TurnstoneAutomationRun(models.Model):
    _name = "turnstone.automation.run"
    _description = "Turnstone Automation Run"
    _order = "create_date desc, id desc"

    name = fields.Char(compute="_compute_name", store=True)
    automation_id = fields.Many2one(
        "turnstone.automation", string="Automation", required=True,
        ondelete="cascade", index=True,
        help="The rule this event met. A run is only meaningful against the rule "
             "that produced it — which agent, which prompt — so it goes when the "
             "rule does.",
    )
    company_id = fields.Many2one(
        "res.company", related="automation_id.company_id", store=True,
        index=True, readonly=True,
        help="The rule's company, carried here so a run history can be scoped "
             "the same way the rule is.",
    )

    # -- the event ----------------------------------------------------------
    idempotency_key = fields.Char(
        required=True, index=True, copy=False, readonly=True,
        help="Identifies the event that fired the rule: a webhook delivery id, a "
             "message id, a record write. Unique per automation, so a retried "
             "delivery finds the run it already produced instead of starting a "
             "second session. Callers with no natural event id use "
             "`_generate_key()`.",
    )
    dedupe_token = fields.Char(
        index=True, copy=False, readonly=True,
        help="Identifies what the run is *about*, coarser than the idempotency "
             "key — usually the record, so two writes to one ticket share a token "
             "while being two distinct events. This is what the rule's "
             "'Suppress Repeats' window looks up; without it the window cannot "
             "match anything.",
    )
    trigger_res_model = fields.Char(
        string="Trigger Model", index=True, readonly=True,
        help="Model of the record that fired the rule. Kept as plain text because "
             "the model may be uninstalled later and the run must still say what "
             "it was about.",
    )
    trigger_res_id = fields.Integer(string="Trigger Record ID", readonly=True)

    # -- the launch ---------------------------------------------------------
    state = fields.Selection(
        [
            ("queued", "Queued"),
            ("running", "Running"),
            ("done", "Done"),
            ("failed", "Failed"),
            ("skipped", "Skipped"),
        ],
        required=True, default="queued", readonly=True, index=True,
        help="Where the launch got to, not where the agent got to: 'Done' means "
             "a session exists and the prompt was delivered. The session's own "
             "state tracks the work from there.",
    )
    attempt_count = fields.Integer(
        readonly=True, default=0, copy=False,
        help="How many times a launch was attempted. 0 with a failed run means it "
             "was refused before anything was tried — a permission or "
             "configuration problem, not a transport one.",
    )
    session_id = fields.Many2one(
        "turnstone.session", string="Session", ondelete="set null", index=True,
        readonly=True,
        help="The session this run started. Set when the launch succeeds; a failed "
             "run has none, because the workstream is created by the same call.",
    )
    error = fields.Text(
        readonly=True, copy=False,
        help="Why the event did not reach an agent. Also carries the reason a run "
             "was skipped: a decision with no reason is not reviewable. Bounded "
             "and stripped of credentials.",
    )
    prompt = fields.Text(
        readonly=True, copy=False,
        help="The rendered prompt — only kept when the rule asks for it. It is "
             "built from business records, so retaining it is a decision "
             "(turnstone.automation.store_prompt), not a default.",
    )

    # -- timestamps ---------------------------------------------------------
    queued_at = fields.Datetime(
        readonly=True, default=fields.Datetime.now, copy=False,
        help="When the event arrived.",
    )
    started_at = fields.Datetime(
        readonly=True, copy=False,
        help="When the first launch attempt began. A retry does not move it: this "
             "is when the run started trying, not when it last tried.",
    )
    finished_at = fields.Datetime(
        readonly=True, copy=False,
        help="When the run reached a terminal state. A retried failure is stamped "
             "again when the retry ends.",
    )

    _run_key_uniq = models.Constraint(
        "unique(automation_id, idempotency_key)",
        "This event already has a run for that automation.",
    )

    @api.depends("automation_id.name", "trigger_res_model", "trigger_res_id")
    def _compute_name(self):
        """A run reads as "rule: what it was about", for lists and chatter.

        Only trusted configuration and identifiers go in the name — never the
        prompt, which is untrusted content built from business records.
        """
        for rec in self:
            rule = rec.automation_id.name or _("Automation")
            if rec.trigger_res_id:
                rec.name = "%s: %s,%s" % (
                    rule, rec.trigger_res_model or _("record"), rec.trigger_res_id,
                )
            else:
                rec.name = rule

    # -- creation and writes are where the invariants live ------------------

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            state = vals.get("state", "queued")
            if state != "queued":
                raise UserError(_(
                    "A run starts queued. Let the launch move it to %(state)s "
                    "instead of creating it there — a row that claims to have "
                    "started has to have something to show for it.",
                ) % {"state": state})
            if vals.get("error"):
                vals["error"] = self._clean_text(vals["error"])
        # Retention is checked on the created rows rather than on the incoming
        # values: the rule is reached by id, and by the time the rows exist the
        # relation is resolved. Raising here rolls the whole create back, so a
        # refused prompt leaves no half-written run behind.
        records = super().create(vals_list)
        records.filtered("prompt")._check_prompt_retention_and_raise()
        return records

    def write(self, vals):
        vals = dict(vals)
        if "state" in vals:
            self._check_transition(vals["state"])
        frozen = [name for name in IMMUTABLE_FIELDS if name in vals]
        if frozen:
            raise UserError(_(
                "A run's %(fields)s cannot be changed after it is created: they "
                "are what make its idempotency key mean one event and no other. "
                "If the event is genuinely a different one, create a run for it.",
            ) % {"fields": ", ".join(sorted(frozen))})
        if vals.get("prompt"):
            self._check_prompt_retention_and_raise()
        if vals.get("error"):
            vals["error"] = self._clean_text(vals["error"])
        return super().write(vals)

    def _check_transition(self, new_state):
        """Refuse a move the graph does not allow, naming the states available."""
        for rec in self:
            # Writing the state it already has is a no-op, as it is for any other
            # field in Odoo: a form save that re-sends the state must not be told
            # its record is final.
            if new_state == rec.state:
                continue
            labels = dict(rec._fields["state"]._description_selection(self.env))
            allowed = ALLOWED_TRANSITIONS.get(rec.state, ())
            if new_state in allowed:
                continue
            if not allowed:
                raise UserError(_(
                    "Run %(run)s is %(from)s, which is final. A later event is a "
                    "new run, not a reopened one — create a run for it.",
                ) % {"run": rec.display_name, "from": labels.get(rec.state, rec.state)})
            raise UserError(_(
                "Run %(run)s cannot go from %(from)s to %(to)s. From %(from)s the "
                "only moves are: %(allowed)s.",
            ) % {
                "run": rec.display_name,
                "from": labels.get(rec.state, rec.state),
                "to": labels.get(new_state, new_state),
                "allowed": ", ".join(labels.get(state, state) for state in allowed),
            })

    # -- the transitions, one method each -----------------------------------

    def _transition(self, new_state, **vals):
        """Move this run to `new_state`, with the values that explain the move.

        A call that finds the run already in `new_state` writes nothing and
        returns. That is what makes the `_mark_*` methods safe to call twice — a
        launch that retries its bookkeeping, or a job re-run for the same event —
        without either failing the launch or inflating `attempt_count` and
        restamping `finished_at`, which would turn two calls into a history that
        says something that did not happen. Real progress is still a real
        transition: after a failure the state is `failed`, so the next attempt
        does move it and does count.
        """
        self.ensure_one()
        if self.state == new_state:
            return self
        self.write(dict(vals, state=new_state))
        return self

    def _mark_running(self):
        """Someone is about to try. Counts the attempt and stamps the first one.

        Called before the remote call, so a crash between here and the answer
        leaves a run in `running` — which is honest (an attempt began and its
        fate is unknown) and visible, unlike a row still saying `queued`.
        """
        self.ensure_one()
        return self._transition(
            "running",
            attempt_count=(self.attempt_count or 0) + 1,
            started_at=self.started_at or fields.Datetime.now(),
        )

    def _mark_done(self, session=None):
        """The prompt was delivered. `session` is the session it was delivered to."""
        self.ensure_one()
        vals = {"finished_at": fields.Datetime.now()}
        if session is not None:
            vals["session_id"] = session.id
        return self._transition("done", **vals)

    def _mark_failed(self, error, secrets=None):
        """The attempt failed. `secrets` are redacted out of `error` on the way in."""
        self.ensure_one()
        return self._transition(
            "failed",
            error=self._clean_text(error, secrets),
            finished_at=fields.Datetime.now(),
        )

    def _mark_skipped(self, reason=None, secrets=None):
        """Nothing was attempted, and why. `secrets` are redacted out of `reason`."""
        self.ensure_one()
        return self._transition(
            "skipped",
            error=self._clean_text(reason, secrets) if reason else False,
            finished_at=fields.Datetime.now(),
        )

    # -- a person's retry (OTI-5988) ----------------------------------------

    def action_retry(self):
        """Put this failed run back in the queue, for the drain to try again.

        A failed run used to be a dead end: it sits there with its reason, and
        `_drain_queue()` deliberately skips it once `attempt_count >=
        MAX_DRAIN_ATTEMPTS` ("trying it again is not going to help"). That is
        right for the cron and wrong for a person who has just fixed the thing
        the error named — a missing Automation User, a template that would not
        render, a server that was down. This is their way to say "try it now".

        **The lock is `_lock_for_retry()`, not a second one.** It is the one
        place where the unique constraint cannot help — the row already exists,
        so two callers retrying one run would both find it `failed` and both
        move it — and it takes `SELECT … FOR UPDATE` and re-reads the state from
        the database. A second lock would be a second place to get that wrong.

        **It returns the run to `queued`, and never to `running`.** A retry is
        a person's click: there is no transaction holding a permission check, no
        rendered prompt and no HTTP client here, and jumping to `running` would
        claim an attempt that nothing made. `queued` is the state the drain owns
        (`_drain_queue()` searches exactly it), so the next tick makes the real
        attempt through `_attempt_launch()` — the one implementation of "what a
        launch does". Nothing calls this automatically: an automatic retry is
        the drain's job and already has its own bound (`MAX_DRAIN_ATTEMPTS`).

        **`attempt_count` goes to 0 even when it already is 0.** A run refused
        before anything was tried (a `run_as` of "whoever triggered it" on an
        unattended trigger) is `failed` with a count of 0, and 0 is also what a
        person's retry resets it to: the retry is a fresh start for the drain's
        ceiling, and a conditional reset would be a rule with no reader.

        **`finished_at` is cleared and `error` is kept.** The run is not
        finished any more, so the stamp would be a lie; but the old error is
        precisely why somebody is retrying, and it is the only record of that
        attempt. `_mark_failed()` restamps it when this attempt ends.

        **Only `failed` may be retried**, and the order of the checks matters:

        * **Flush first.** Both existence checks below read the table with raw
          SQL, and raw SQL does not see this transaction's pending writes — a
          failure recorded in this same transaction would look like a run that
          is not there (`_poll_candidates()` flushes for the same reason).
        * **Permission next, in the CALLER's environment.** `_lock_for_retry()`
          browses as superuser because the drain and the launch service both
          need it to, so without the explicit `check_access("write")` an
          ordinary Turnstone User — read-only on runs — could retry one over
          RPC, and a retry sends a prompt to an agent, which is a write.
        * **Existence before the lock.** `automation_id` cascades, so a screen
          left open over a deleted rule holds a run the database no longer has;
          that click gets a sentence rather than a `MissingError`.
        * **State before the lock, and again after it.** Before, so a person
          pressing Retry on the wrong row is told which state it is in; after,
          because the loser of a real race must name what it now is rather than
          repeat what this transaction remembered.
        """
        self.ensure_one()
        self.flush_recordset()
        self.check_access("write")
        labels = dict(self._fields["state"]._description_selection(self.env))
        if not self.exists() or not self.automation_id.exists():
            raise UserError(_(
                "This run cannot be retried: the automation it belongs to no "
                "longer exists, and a run is only meaningful against the rule "
                "that produced it. Configure the automation again and let a new "
                "event fire it.",
            ))
        if self.state != "failed":
            raise UserError(_(
                "Run %(run)s is %(state)s, and only a failed run can be retried. "
                "A queued or running run is already on its way to an agent; a "
                "done or skipped one is final, and a later event is a new run.",
            ) % {
                "run": self.display_name,
                "state": labels.get(self.state, self.state),
            })

        run = self._lock_for_retry(self)
        if not run:
            # Either the row is gone (deleted between the browse and the lock)
            # or it is no longer `failed`: the loser of a concurrent retry, or a
            # caller who pressed the button on a stale screen. Re-read the state
            # rather than repeat what this transaction remembers, so the message
            # names the state the run is actually in.
            self.invalidate_recordset(["state"])
            if not self.exists():
                raise UserError(_(
                    "This run no longer exists — its automation was deleted, and "
                    "its runs went with it.",
                ))
            raise UserError(_(
                "Run %(run)s is already %(state)s: somebody else retried it "
                "while this screen was open. Reload and check it before trying "
                "again.",
            ) % {
                "run": self.display_name,
                "state": labels.get(self.state, self.state),
            })

        run.write({
            "state": "queued",
            "attempt_count": 0,
            "finished_at": False,
        })
        _logger.info(
            "Automation run %s was put back in the queue by %s for another attempt.",
            run.id, self.env.user.login,
        )
        return True

    # -- prompt retention ---------------------------------------------------

    def _check_prompt_retention_and_raise(self):
        """Refuse to keep a prompt no rule asked us to keep.

        Raising is deliberate. Dropping the value quietly would be the friendlier
        failure and the worse one: the caller would go on believing the prompt it
        sent is on the run, and the answer to "what exactly did the agent receive"
        would be a silence nobody notices until they need it.
        """
        for rec in self:
            if not rec.automation_id.store_prompt:
                raise UserError(_(
                    "%(rule)s does not keep rendered prompts, so this run may not "
                    "store one. Turn on \"Keep the Rendered Prompt\" on the rule "
                    "while investigating, then turn it back off — the prompt is "
                    "built from business records, which are not retained here by "
                    "default.",
                ) % {"rule": rec.automation_id.name or _("this automation")})

    def _record_prompt(self, body):
        """Keep the rendered prompt — but only if the rule asks for it.

        Returns `True` when it was stored and `False` when retention is off. A
        caller does not have to check the rule first: sending the prompt is
        always allowed, keeping it is the rule's decision.
        """
        self.ensure_one()
        if not body or not self.automation_id.store_prompt:
            return False
        self.write({"prompt": body})
        return True

    def _forget_prompts(self):
        """Drop the stored prompt from these runs.

        The retention flag governs what may be written; turning it back off does
        not reach into runs that were written while it was on, so a rule that was
        used for debugging needs a way to take the data back out. Nothing calls
        this automatically yet — the rule's form is where it belongs.
        """
        kept = self.filtered("prompt")
        if kept:
            kept.sudo().write({"prompt": False})
        return len(kept)

    # -- helpers the launch service and the adapters call -------------------

    @api.model
    def _generate_key(self):
        """An idempotency key for a caller that has no natural event id.

        Deliberately not derived from record content: a key made of field values
        would collide for two genuinely different events that happen to look
        alike, and the second one would be swallowed as a duplicate.
        """
        return uuid.uuid4().hex

    @api.model
    def _find_by_key(self, automation, idempotency_key):
        """The run this event already produced, or an empty recordset.

        Searched under `sudo()`: whether the event already has a run is
        bookkeeping, and a record rule must not make a caller create a second
        one that then trips the unique constraint. The recordset returned is the
        caller's own, so reading its fields still applies their rules.
        """
        if not automation or not idempotency_key:
            return self.browse()
        found = self.sudo().search([
            ("automation_id", "=", automation.id),
            ("idempotency_key", "=", idempotency_key),
        ], limit=1)
        return self.browse(found.ids)

    @api.model
    def _open_for_event(self, automation, idempotency_key, *, record=None,
                        dedupe_token=None):
        """The run for this event, opening one if there is none. ``(run, created)``.

        `_find_by_key()` followed by `create()` has a window two concurrent
        callers can both walk through: a webhook delivered twice at once, or a
        cron overlapping itself, both find nothing and both create. The unique
        constraint catches it — but as an `IntegrityError`, which would fail one
        of the two callers instead of telling it that the event is already
        handled. So the insert is attempted inside a savepoint and, when the
        constraint refuses it, the row the other caller wrote is returned with
        ``created=False``. That caller owns the launch; this one has nothing to
        do.

        ``created=False`` is therefore not an error and not a duplicate run: it
        is the answer "someone else got here first". The caller must only launch
        when ``created`` is True.
        """
        existing = self._find_by_key(automation, idempotency_key)
        if existing:
            return existing, False
        vals = {
            "automation_id": automation.id,
            "idempotency_key": idempotency_key,
        }
        if dedupe_token:
            vals["dedupe_token"] = dedupe_token
        if record:
            # Plain text, not a reference: the model may be uninstalled later and
            # the run still has to say what it was about.
            vals["trigger_res_model"] = record._name
            vals["trigger_res_id"] = record.id
        try:
            with self.env.cr.savepoint():
                return self.sudo().create(vals), True
        except Exception:  # noqa: BLE001 - the constraint is not the only writer
            # Re-read rather than guess: if the row is there now, this insert lost
            # a race and the other transaction's run is the one to use. If it is
            # not, the failure was something else (a missing column, a bad value)
            # and re-raising it is the honest answer.
            raced = self._find_by_key(automation, idempotency_key)
            if raced:
                return raced, False
            raise

    @api.model
    def _lock_for_retry(self, run):
        """The run if this caller may retry it, or an empty recordset.

        A retry is the one place the unique constraint cannot help: the row
        already exists, so two callers retrying the same key would both find it
        `failed`, both move it to `running` and both start a session — and the
        key would then mean two workstreams, which is the whole thing it exists
        to prevent. So the retry claims the row under a database lock and re-reads
        its state from the database, not from this transaction's cache: whoever
        loses sees a run that is no longer `failed` and returns it untouched.

        Used only on the retry path, because only there does the run pre-exist
        with a state that permits another attempt.
        """
        if not run:
            return self.browse()
        self.env.cr.execute(
            "SELECT id FROM turnstone_automation_run WHERE id = %s FOR UPDATE",
            [run.id],
        )
        if not self.env.cr.fetchone():
            return self.browse()
        locked = self.sudo().browse(run.id)
        # The lock says the row is ours; the cache may still hold the state it
        # had before the other transaction committed, and only the database's
        # answer decides whether an attempt is still allowed.
        locked.invalidate_recordset()
        return locked if locked.state == "failed" else self.browse()

    @api.model
    def _window_duplicate(self, automation, dedupe_token):
        """A run of `automation` about this token that is still inside the window.

        This is the other half of `turnstone.automation._dedupe_since()`: the
        rule says how far back to look, this says what was found. Only runs that
        actually handle the event count (`WINDOW_STATES`) — a failure or a skip
        did not handle it, so suppressing the next event would lose it.

        Raises when the rule has a window configured but the caller has no token:
        a window that can never match is a setting that quietly does nothing,
        and the caller is the only one who knows what "the same thing" means.
        """
        since = automation._dedupe_since() if automation else None
        if not since:
            return self.browse()
        if not dedupe_token:
            raise UserError(_(
                "%(rule)s suppresses repeats within %(minutes)s minutes, but this "
                "run has no dedupe token — so the window could never match and "
                "every event would fire. Give the run the token that identifies "
                "what it is about (usually the record).",
            ) % {
                "rule": automation.name,
                "minutes": automation.dedupe_window_minutes,
            })
        found = self.sudo().search([
            ("automation_id", "=", automation.id),
            ("dedupe_token", "=", dedupe_token),
            ("create_date", ">=", since),
            ("state", "in", list(WINDOW_STATES)),
        ], order="id desc", limit=1)
        return self.browse(found.ids)

    # -- the drain: turning `queued` runs into `done`/`failed` (#5754) -------

    @api.model
    def _drain_queue(self, limit=None):
        """Attempt every `queued` run this worker can claim, and return them.

        This is the cron's entry point. Adapters (#5752–#5756) only ever write a
        `queued` row; nothing in the system starts the session for one until
        this runs. It is deliberately not called from any ORM hook: a launch is
        an HTTP call (up to 120 s), and an ORM hook runs inside somebody's form
        save.

        **Claiming is per run, not per batch.** The runs are read first, then
        each is claimed individually by `_claim_for_drain()`, so a worker that
        dies mid-batch leaves the runs it had not reached still `queued` for the
        next worker rather than `running` forever. It also means two workers
        running the same cron cannot split a batch down the middle: each run has
        exactly one owner.

        Nothing is committed here. The cron worker commits the transaction when
        the job returns, and a test that drives this directly stays inside its
        own transaction.
        """
        limit = DRAIN_BATCH_SIZE if limit is None else max(0, limit)
        if not limit:
            return self.browse()
        candidates = self.sudo().search(
            [("state", "=", "queued")], order="queued_at, id", limit=limit,
        )
        attempted = self.browse()
        for candidate in candidates:
            run = self._claim_for_drain(candidate)
            if not run:
                # Another worker took it, or it moved between the search and
                # the claim. Not an error: the run is somebody else's problem
                # now, and doing nothing is what "somebody else has it" means.
                continue
            attempted |= self._launch_claimed_run(run)
        return attempted

    @api.model
    def _claim_for_drain(self, run):
        """The run if this transaction now owns draining it, or an empty set.

        Two walls, in this order, and both are needed:

        1. `pg_try_advisory_xact_lock` on the run's id — *try*, not block. At
           Odoo's REPEATABLE READ a blocking lock does not serialise two
           workers: the waiter's snapshot is pinned at its first statement, so
           once the holder commits the waiter's own UPDATE still raises
           `SerializationFailure`. A try-lock turns "two workers conflict a
           little later" into "one worker, one no-op", and it is
           transaction-scoped so it cannot leak if a caller forgets to give it
           back. Same reasoning as `turnstone.session._session_write_lock()`.

        2. A state re-read **from the database**. The lock says the row is ours;
           it says nothing about what state the row is in, and this
           transaction's cache may still hold the `queued` it was searched with.
           Only the database's answer decides whether an attempt is still
           allowed — otherwise a run that a concurrent worker had already
           finished would be launched a second time by the loser of the lock.

        Returns an empty recordset when either wall refuses. That is not an
        error and not a duplicate run: it is the answer "somebody else got here
        first", the same contract as `_open_for_event()`'s ``created=False``.
        """
        if not run:
            return self.browse()
        self.env.cr.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)",
            (DRAIN_LOCK_NAMESPACE, run.id),
        )
        if not self.env.cr.fetchone()[0]:
            _logger.info(
                "Automation run %s is already being drained by another worker; "
                "leaving it to them.", run.id,
            )
            return self.browse()
        claimed = self.sudo().browse(run.id)
        claimed.invalidate_recordset()
        if claimed.state != "queued":
            _logger.info(
                "Automation run %s is %s, not queued, so this worker does not "
                "launch it.", run.id, claimed.state,
            )
            return self.browse()
        return claimed

    def _launch_claimed_run(self, run):
        """Hand one claimed run to the launch service, and return the run.

        **This is the seam the whole drain exists for, and it is deliberately a
        call to `_attempt_launch()` rather than a second implementation of the
        POST.** `_launch_for_record()` cannot be used here: it opens the run
        itself (`_open_for_event`) and answers an existing `queued` run with
        "already handled, not launching again" — which is right for a caller
        that has just seen an *event*, and wrong for the worker whose whole job
        is that already-existing `queued` run. `_attempt_launch()` is the same
        one-attempt code path `_launch_for_record()` uses after it has claimed
        an event: permissions, render, `_mark_running()`, the session create and
        `_mark_done()`, and the failure paths that land on `failed`. So there is
        one implementation of "what a launch does", not two that can drift.

        ``triggering_user=None`` is the honest answer for a cron: there is no
        user, and the rule's `run_as` decides. A rule set to "Whoever triggered
        it" therefore lands `failed` with `attempt_count == 0` and the rule
        model's own explanation, which is exactly what a person investigating
        "why did this never fire" needs to read. It never falls back to the
        superuser: an unattended run that used root's rights would pass every
        check and leave nobody answerable for it.

        Each run is attempted in its own savepoint. A launch is one event's
        worth of work, and a database error in it (a constraint, a bad write)
        must not poison the transaction the other runs in this batch still need.
        """
        run.ensure_one()
        rule = run.automation_id
        if not rule:
            # The rule was deleted between the search and the claim; its runs go
            # with it via `ondelete="cascade"`, but a stale id can survive in
            # this transaction's cache.
            return run
        if (run.attempt_count or 0) >= MAX_DRAIN_ATTEMPTS:
            # A run that has already been tried this many times is not going to
            # succeed by being tried again; leaving it `failed` with its reason
            # is the answer, and re-attempting it forever would bury it.
            return run
        record = self._run_record_for_drain(run)
        try:
            with self.env.cr.savepoint():
                rule._attempt_launch(run, record, None, self._drain_prompt(run))
        except Exception as exc:  # noqa: BLE001 - one run may not stop the batch
            # `_attempt_launch` already records its own failures, so reaching
            # here means something outside its guards broke. It still may not
            # take the rest of the batch with it, and the run must not be left
            # claiming `running` with no explanation.
            secrets = rule._launch_secrets()
            _logger.exception(
                "Automation %s: draining run %s raised unexpectedly: %s",
                rule.name, run.id, run._clean_text(exc, secrets),
            )
            if run.state in ("queued", "running"):
                run._mark_failed(exc, secrets=secrets)
        return run

    @api.model
    def _run_record_for_drain(self, run):
        """The business record a run is about, rebuilt from its plain-text id.

        The trigger model and id are kept as text plus an integer on purpose
        (the model may be uninstalled later), so they are resolved back through
        the registry rather than a foreign key. A model that no longer exists, or
        a record that has since been deleted, answers "nothing" rather than
        raising: a rule whose record is gone still has to be able to record that
        its run could not be launched.
        """
        if not run.trigger_res_model or not run.trigger_res_id:
            return None
        if run.trigger_res_model not in self.env:
            return None
        model = self.env[run.trigger_res_model]
        return model.sudo().browse(run.trigger_res_id).exists() or None

    @api.model
    def _drain_prompt(self, run):
        """The prompt a drained run should send, or `None` to render the rule's.

        A chatter run's template is only the *instruction*: the customer's words
        are the event and are not a field of the record, so
        `rule._render_prompt(record)` alone would reach the agent with nothing to
        act on. #5753's adapter publishes `prompt_for_run(run)` for exactly this
        seam. It is looked up **by model name, not imported**, because that file
        may not be installed: the drain must work on a database without the
        chatter adapter, and an adapter that is absent means "no rule of that
        kind exists" rather than an ImportError in the cron.

        Everything else — a record rule, a schedule rule, a webhook — renders
        from its own template, so this answers `None` and `_attempt_launch` does
        what it always does.
        """
        rule = run.automation_id
        if rule.trigger_type != "chatter_message":
            return None
        if "turnstone.trigger.chatter" not in self.env:
            return None
        try:
            return self.env["turnstone.trigger.chatter"].sudo().prompt_for_run(run)
        except Exception:  # noqa: BLE001 - a prompt that will not compose is not fatal
            # Falling back to the rule's own template is better than refusing: the
            # instruction alone is still something an agent can act on, and
            # `_attempt_launch` records a real render failure on the run.
            _logger.warning(
                "Automation %s: could not compose the chatter prompt for run %s; "
                "falling back to the rule's template.", rule.name, run.id,
                exc_info=True,
            )
            return None

    @api.model
    def _drain_interval_minutes(self):
        """How often the drain cron runs, from `ir.config_parameter`.

        Configuration rather than a field on a rule because it is a property of
        the *deployment's* queue, not of any one rule: how fast this instance
        wants to turn queued runs into sessions is one decision, and it is made
        where every other deployment setting lives (so it can be pinned by a
        config file or an environment variable). The default is one minute,
        which is the shortest interval Odoo's cron scheduler supports.

        A value that is missing, not a number, or not positive falls back to the
        default rather than raising: a bad setting must not stop the queue
        draining, and the cron's own schedule is not the place to report a
        configuration error nobody would see.
        """
        raw = self.env["ir.config_parameter"].sudo().get_param(
            DRAIN_INTERVAL_PARAM
        )
        try:
            minutes = int(str(raw).strip()) if raw not in (None, "") else 0
        except (TypeError, ValueError):
            minutes = 0
        if minutes <= 0:
            return DRAIN_INTERVAL_MINUTES
        return minutes

    @api.model
    def _sync_drain_interval(self):
        """Push the configured interval onto the cron row.

        `ir.config_parameter` is the setting; `ir.cron.interval_number` is what
        the scheduler actually reads. Writing the parameter alone would change
        nothing until somebody edited the cron by hand, which is a setting that
        quietly does nothing. So the value is mirrored onto the cron row here —
        at install/upgrade (the data file calls it) and whenever the settings
        form is saved.

        Returns the interval it wrote, in minutes.
        """
        minutes = self._drain_interval_minutes()
        cron = self.env.ref(DRAIN_CRON_XMLID, raise_if_not_found=False)
        if not cron:
            # Installing, before the data file that creates it has run.
            return minutes
        cron.sudo().write({"interval_number": minutes, "interval_type": "minutes"})
        return minutes

    # -- the poll: keeping a launched session's mirror honest (OTI-5976) ----

    @api.model
    def _poll_launched_sessions(self, limit=None):
        """Re-sync the sessions of `done` runs, and return the runs it read.

        **This is the cron's entry point, and it is READ-ONLY towards Turnstone.**
        Nothing opens a chat: before this existed, an automation that hit a tool
        approval parked in `attention` forever, because `has_pending_approval`
        is written by `turnstone.session.sync_from_server()` and no code called
        it for a headless session (the module docstring's old "does not poll
        headless sessions", OTI-5976).

        Five properties, each one deliberate:

        1. **Only `done` runs.** `queued` and `running` runs belong to the drain,
           which is a different cron (a second, and a different lock); `failed`
           and `skipped` runs never launched a session. A launch's success is
           permanent, so `done` is exactly the set of runs whose sessions exist.
        2. **Only sessions that can still answer.** `closed` sessions are
           skipped (`POLL_SKIP_STATES`), as is any session already recorded
           `remote_gone` and any with no `ws_id`: those are answers, not work,
           and reading one again could only repeat what is already known. A
           session in `error` is NOT skipped — Turnstone reports a failed turn
           that way too and it can recover — while a lost workstream is excluded
           by `remote_gone`.
        3. **The client's bounded retry does the reading.** The sync goes through
           `session.sync_from_server()`, which calls `_fetch_detail()` →
           `TurnstoneClient.session_detail()`, so the `GET`-only retry bound from
           OTI-5969 (3 attempts, a 404 believed only after the last) is the ONE
           retry path. This method adds no fetch of its own — a second one would
           be a second place to get "a blip is not an expiry" wrong.
        4. **It sends, approves and cancels nothing.** The only remote call on
           this path is the detail `GET`; a session that ends up `attention` is
           left for a person, which is the whole point of recording it.
        5. **It never moves a run, and never creates one.** The runs are read,
           not written: `done` is still the truth about the launch, and "the
           agent is waiting on somebody" is the session's own state.

        **Access.** The cron runs as `base.user_root`, so the session rows are
        read with `sudo()` — a run's `run_as` user need not be a Turnstone user,
        and a poll that could not see its own session would report nothing
        forever. Every OWNER CHECK is therefore skipped by the same `sudo()`, and
        nothing here widens who may see the row: the write path in
        `sync_from_server()` keeps `sudo()` for the same reason it always did
        (the transcript belongs to the session's owner, and the rule that scopes
        it is evaluated against `user_id`, which nothing here changes).

        **Contention.** Each session is taken under `_claim_session_for_poll()`, a
        `pg_try_advisory_xact_lock` on the SESSION id in this module's own
        namespace, so two overlapping ticks (or a tick racing a user's own 2 s
        chat poll) never both write one mirror. The loser skips that session and
        the next tick, five minutes later, reads it; the user's own poll is the
        one that must win a race, because a person is waiting on it.

        **Bounded batch.** `limit` (default `POLL_BATCH_SIZE`) is how many
        sessions one tick will read. Each read is an HTTP call with up to three
        attempts behind it, so a batch is a ceiling on how long the tick runs,
        not a target: the rest are read by the next tick.

        Ordering is the session's `last_activity` ASCENDING, which makes the poll
        a fair rotation rather than a starving one: a sync stamps
        `last_activity`, so a session that was just read goes to the back of the
        queue and every session is reached in turn however many there are. Newest
        first would poll the same newest `POLL_BATCH_SIZE` forever and never see
        the run from last week that just hit an approval.

        Nothing is committed here; the cron worker commits when the job returns,
        and a test that drives this directly stays in its own transaction.
        """
        limit = POLL_BATCH_SIZE if limit is None else max(0, limit)
        if not limit:
            return self.browse()
        polled = self.browse()
        seen = set()
        for run in self._poll_candidates(limit):
            if run.session_id.id in seen:
                # Two `done` runs naming one session (a relaunch that reused the
                # draft): one read is the answer, and a second would only
                # rewrite the same response.
                continue
            seen.add(run.session_id.id)
            session = self._claim_session_for_poll(run.session_id)
            if not session:
                # Another poller has this session, or it moved between the
                # search and the claim. Not an error: somebody else is reading
                # the same server state, and a second read would only contend
                # for the same rows.
                continue
            self._poll_one(session)
            polled |= run
        return polled

    @api.model
    def _claim_session_for_poll(self, session):
        """The session if this transaction now owns polling it, or an empty set.

        The same two walls as `_claim_for_drain()`, on the SESSION rather than
        on a run, because what two workers must not do concurrently is write one
        session's mirror:

        1. `pg_try_advisory_xact_lock` on the session's id, in this module's own
           namespace (`POLL_LOCK_NAMESPACE`). *Try*, not block: the loser has
           nothing useful to do with the answer and must not queue behind it.
           Transaction-scoped, so it cannot leak if a caller forgets it.

        2. A state re-read **from the database** after the lock is held. The
           lock says the row is ours; it says nothing about what state the row
           is in, and this transaction's cache may still hold the `thinking` it
           was searched with. Only the database decides whether a read is still
           wanted — otherwise a session a concurrent worker just closed (or
           whose 404 landed) would be polled again and its loss re-recorded.

        Returns an empty recordset when either wall refuses. That is the answer
        "somebody else got here first", not an error.
        """
        if not session:
            return session.browse()
        self.env.cr.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)",
            (POLL_LOCK_NAMESPACE, session.id),
        )
        if not self.env.cr.fetchone()[0]:
            _logger.info(
                "Automation poll: session %s is already being read by another "
                "worker; leaving it to them.", session.id,
            )
            return session.browse()
        claimed = session.sudo().browse(session.id)
        claimed.invalidate_recordset()
        if not self._pollable(claimed):
            return session.browse()
        return claimed

    @staticmethod
    def _pollable(session):
        """Whether a session can still tell us anything (`_claim`'s second wall).

        One definition, used by both the candidate search's filter and the
        post-lock re-read, so the conditions cannot drift: a session is worth a
        read only while it has a workstream to ask about, has not been recorded
        as gone, and is not closed. See `POLL_SKIP_STATES` for the state rule.
        """
        if not session:
            return False
        return bool(
            session.ws_id
            and not session.remote_gone
            and session.state not in POLL_SKIP_STATES
        )

    @api.model
    def _poll_candidates(self, limit):
        """The `done` runs whose sessions this tick should read, oldest-read first.

        One `SELECT` joining runs to their sessions, because every condition is
        on the session (its state, `remote_gone`, a non-empty `ws_id`) and a
        search per state would read every `done` run ever created. The ORM is
        bypassed on purpose: `LIMIT` has to apply to the JOIN's result (the runs
        whose session is pollable) rather than to either side alone, and
        expressing that as two searches would mean passing thousands of session
        ids around.

        The conditions and their reasons are one definition — `_pollable()` —
        stated again here in SQL because that is where they run. `IS NOT TRUE`
        rather than `= FALSE` for `remote_gone` so a row written before the field
        existed (NULL, impossible for a Boolean but free to be safe about) is
        read as "not recorded gone" rather than silently skipped.
        `last_activity` ASC takes the sessions that have waited longest first,
        which is what keeps the batch rotating (see `_poll_launched_sessions()`):
        a sync stamps the field, so each read sends its session to the back.

        **`flush_model()` before the query is load-bearing.** Odoo defers ORM
        writes to the end of the transaction, and raw SQL reads the table as it
        is on disk — so without the flush a session this transaction has just
        written (or a run whose `session_id` it has just set) is invisible here,
        and the poll would silently read a stale snapshot. A cron tick has no
        caller waiting on a flush, so it costs nothing.
        """
        self.env["turnstone.automation.run"].flush_model()
        self.env["turnstone.session"].flush_model()
        self.env.cr.execute(
            """
            SELECT run.id
              FROM turnstone_automation_run AS run
              JOIN turnstone_session AS session ON session.id = run.session_id
             WHERE run.state = 'done'
               AND session.ws_id IS NOT NULL
               AND session.ws_id <> ''
               AND session.remote_gone IS NOT TRUE
               AND session.state NOT IN %s
             ORDER BY session.last_activity ASC NULLS FIRST, session.id ASC
             LIMIT %s
            """,
            (tuple(POLL_SKIP_STATES), limit),
        )
        return self.sudo().browse([row[0] for row in self.env.cr.fetchall()])

    @api.model
    def _poll_one(self, session):
        """Read one session's detail through `sync_from_server()`, and report.

        One session's failure may not stop the batch: a single unreachable
        connection would otherwise turn one bad server into a silent poll for
        everything behind it in the queue. So a `TurnstoneError` is logged and
        swallowed — nothing was written, `sync_from_server()` raises before any
        write for exactly this reason — and the next session is read.

        **The read is `sudo()`.** The cron's user is `base.user_root`
        (`data/ir_cron.xml`), and `sync_from_server()` opens with
        `_check_owner()`; a run's `run_as` user need not be a Turnstone user at
        all (a rule set to "Whoever triggered it" can point at a fixed account
        with no session rights), and the poll has no user of its own to check
        against. So the poll reads as the process that owns it, which is what a
        cron run already is.

        That is NOT a widening. The write inside the sync keeps the session's
        own `user_id`, `_record_remote_gone()` keeps it too, and every record
        rule that decides who may read a session is untouched — this method
        grants nobody anything they could not already read.

        The session's own state is not filtered again here: `_poll_candidates()`
        decided, and this method may be called directly by a test.
        """
        try:
            session.sudo().sync_from_server()
        except TurnstoneError as exc:
            _logger.info(
                "Automation poll: could not read session %s (%s); it is left as it "
                "was and read again on the next tick.",
                session.id, exc,
            )
            return session
        # The approval is FIRST recorded by the sync above, so this is where the
        # notice fires — there is no separate timer (OTI-6011). It is outside the
        # `try`: a sync that failed recorded no new approval, so there is nothing
        # to announce, and announcing from a failed read would be a notice about
        # a payload Odoo does not have. The call is idempotent per cycle (its own
        # guard), so the next tick announcing the same cycle sends nothing.
        self._notify_new_approvals(session)
        return session

    @api.model
    def _notify_new_approvals(self, session):
        """Tell the administrators about any NEW pending cycle on `session`.

        A thin seam rather than a call inline above, for two reasons: the
        session model must not learn about mail (the approval model owns the
        audience and the wording), and a failure here must not be able to stop
        the poll. So it is logged and swallowed — the same rule `_poll_one()`
        already applies to a `TurnstoneError`: one session's trouble may not
        silence the rest of the batch.

        A session with nothing pending is the common case and returns without
        doing anything: `notify_pending_approvals()` builds no rows for an empty
        payload, so the cost is one JSON parse.
        """
        try:
            self.env["turnstone.approval"].notify_pending_approvals(session)
        except Exception:  # noqa: BLE001 - see the docstring: the poll survives.
            _logger.warning(
                "Automation poll: could not announce the pending approvals on "
                "session %s; they stay unannounced and the next tick retries.",
                session.id, exc_info=True,
            )

    # -- text hygiene -------------------------------------------------------

    @api.model
    def _clean_text(self, text, secrets=None):
        """A message safe to keep: bounded, and with credentials taken out.

        `secrets` is what the caller knows is secret (an API token it just used);
        the patterns catch the shapes a client library prints on its own. A run
        history is readable by more people than a connection is, so an error
        message is exactly the wrong place for a bearer header.
        """
        text = redact(text, secrets)
        if len(text) > MAX_ERROR_CHARS:
            text = text[:MAX_ERROR_CHARS] + _(" … [truncated]")
        return text
