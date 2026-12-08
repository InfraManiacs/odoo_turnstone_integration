"""The pending-approval table: one row per tool call waiting on a human.

WHY THE ROWS ARE DERIVED AND NOT STORED

Decision 005 §3 says approvals are *rows*: one row per pending approval cycle,
linked to the session and to its automation run and rule. What it does not say,
and what this file decides, is that the rows are **derived on read** rather than
stored.

The reason is that a stored row would be a second copy of a fact that already
exists, and the copy is the one that goes wrong. `turnstone.session` already
holds the authoritative payload — `pending_approval_json`, written by
`sync_from_server()` from Turnstone's own `live.pending_approval_details`
(`turnstone_session.py:3185`), with `has_pending_approval` computed from it and
stored. A stored `turnstone.approval` row would have to be created and deleted
in step with every sync, on every session, including by the headless poll cron
(OTI-5976) which runs as `base.user_root` — and every one of those is a write
path that can drop a row or leave one behind. A row that outlives its approval
tells an administrator to resolve something that no longer exists; a row that
never arrives is the original defect (an approval nobody sees) wearing a table.

So the table reads through to the session payload. There is exactly one place a
pending approval is recorded — the sync — and this model only shapes it.

WHY THE READ ENTRY POINTS ARE OVERRIDDEN

A derived row has no row in this model's own table, so the ORM's default
`search()` has nowhere to put a result: the only way to give a client ids would
be to `create()` rows, which is the stored copy this model exists to avoid. So
the calls a client actually makes are answered directly:

* ``web_search_read()`` — Odoo 19's list-view call (`web/models/models.py:66`);
* ``web_read()`` — the form's read, which the base implementation cannot make
  (it resolves each many2one through ``self[field_name]``, and a derived row has
  no stored record for that to find — it raises ``MissingError``);
* ``search_read()`` / ``search_count()`` — the classic RPC and the pager;
* ``read()`` — one row, which is what ``web_read()`` falls back to
  (``models.py:web_read`` calls ``self.read(fields, load=None)``).

WHY A MANY2ONE IS ANSWERED WITH A PAIR (OTI-6189)

A many2one on a derived row has to be answered in the shape the client asked
for. The web client's list and form send a field *specification* that asks for
``display_name`` under each many2one (`web/static/src/model/relational_model/
utils.js:399`, and `web/models/models.py:136` is the server half), and its
`formatMany2one` then reads ``value[1]`` of an array or ``value.display_name``
of an object — but never a number. Answering a bare id to a specification that
asked for sub-fields is therefore not a cosmetic mismatch: it is
``TypeError: Cannot use 'display_name' in 4`` and the client renders "Oops!
Something went wrong" over the whole page, for every user.

So `_project()` (the list) and `read()` / `web_read()` (the form) answer
``[id, display_name]`` — the classic ``_classic_read`` shape
(`orm/fields_relational.py:366`) — when sub-fields were asked for, and the bare
id when they were not. A related row that no longer exists answers ``False``
rather than its bare id, because a bare id is the one shape the client cannot
render.

THE SYNTHETIC ID, AND WHY IT IS DECODED RATHER THAN TRUSTED

The id is ``session.id * _ID_WIDTH + ordinal``, where the ordinal is the cycle's
position in that session's payload. Turnstone sends one envelope per cycle,
oldest first (`discoveries/turnstone-approval-policy.md` §4), so the ordinal is
stable between two calls — which is what lets a re-read resolve to the same row.

Every read decodes the id back to ``(session, ordinal)`` and re-reads that
session's payload through ``self.env`` (so the session's record rules apply)
instead of looking up a position in a freshly built list. An id the browser made
up can therefore only ever name a cycle that really exists, on a session the
caller may already read.

VISIBILITY IS THE SESSION'S, BY CONSTRUCTION

Read access is checked against `turnstone.session` (`_check_read_access`), so
`rule_session_own` and `rule_session_manager` (`security/turnstone_security.xml`)
decide who sees a row: a manager sees every row, an owner sees their own, an
outsider sees neither, because the session read is refused before any row is
built. There is no second rule here that could drift from the first.

(``_check_access`` — the ORM hook — is deliberately NOT overridden. Its contract
in Odoo 19 is to return a ``(records, raiser)`` pair or ``None``
(``orm/models.py:4141``), and it is called by ``has_access()`` and
``_filtered_access()`` as well as by ``check_access()``. An override that raised
would make ``has_access()`` raise instead of answering False. The model-level ACL
row plus the session check below are the two gates, and both are declarative.)

`cycle_id` is unique per session without a constraint: a cycle lives in exactly
one JSON list on exactly one session row, and `_rows_for()` emits one row per
(session, cycle_id). Two rows for one cycle is not prevented by an index; it is
unrepresentable.

WHY THE ROW IS BUILT FROM `_flatten_approvals()` AND NOT A SECOND PARSER

`turnstone.session._flatten_approvals()` (`:4064`) is already the one place that
knows Turnstone nests the tool call under `items[]` and that the tool label is
`func_name or approval_label` (§4). Writing a second flattener is how the chat
pane and the table come to disagree about what is pending — the "wrong indicator
is worse than none" failure the live-state work (OTI-5947) keeps warning about.
This model calls it.

WHAT THE ROW CAN HONESTLY SAY, AND WHAT IT CANNOT

The payload carries `cycle_id`, `call_id`, `func_name`/`approval_label`,
`preview` and the judge verdict. It does **not** carry a matched policy rule —
§4 says so explicitly ("there is no matched-rule field") — so no column here
claims to name one.

The intent summary comes from the verdict's `intent_summary` when a judge verdict
exists. Production runs `judge.enabled: false` (§7.3), so in practice there is
usually no verdict, and the row says **"not assessed"** rather than inventing a
summary or showing a blank that reads as "the judge thought about it and had
nothing to say". See `_intent()` for why a heuristic `"ask"` marker is not
rendered as a summary.

NO APPROVE OR DENY HERE

This ticket is the table (decision 005 §3's "sees the table, opens a row"). The
buttons are #5979, which also has to prove locally that `always: true` actually
stops the prompt before it can offer "don't ask again" (decision 005 §5). An
approve button here would ship an unproven mechanism behind a screen that looks
finished.

THE ROW IS WHERE A DECISION IS MADE (OTI-5979)

Decision 005 §3's flow is "sees the table, opens a row, reviews a read-only
stream, approves or denies". #5977 built the table and the open; this ticket is
the review and the decision, and three things about it are decided here rather
than in the client:

* **The stream is the chat's own accessor, not a second renderer.**
  `action_transcript()` chooses between the same two records the chat's
  `threadMessages` getter does, in the same precedence: `session.archive` when
  `available` (#5918 — the server answered 404 and Odoo archived live turns),
  the session's stored view (`session._as_dict()["messages"]`) otherwise. Never
  both and never merged, because a half-live, half-archive thread is a
  conversation that never existed.

  Which arm renders here is decided by the row's own existence: a forgotten
  session CLEARS `pending_approval_json` (`_record_remote_gone()` — the prompt
  is gone with the workstream), so **an approval row can never coexist with an
  available archive**. In practice the stored view is therefore what renders,
  and the archive arm is the shared precedence that keeps this pane and the chat
  from disagreeing the day that changes. A stream that read the archive
  unconditionally would render an empty pane over every live approval — the
  "safe fallback" that tells a person nothing exactly when they are deciding.

  And there is **no remote call** in the stream: both records are Odoo's own,
  and `_archive_payload()` returns ``available: False`` without querying while
  the remote is alive. So the pane renders on open, BEFORE anything is asked of
  Turnstone — the property that lets a person read what they are approving
  without waiting on the thing they are deciding about.

* **The decision is `turnstone.session.action_approve()`, reused whole.** This
  model never talks to the client itself: `action_approve()` owns the owner
  check, the 409 → `already_resolved` no-op, the audit row and the final
  `sync_from_server()`, and calling it is the only way the two surfaces cannot
  drift. It is called exactly once per click.

* **Who may decide is the session's question, not a new one.**
  `action_approve()` already calls `_check_owner()`, which lets a
  `group_turnstone_manager` member through and refuses everyone who is not the
  owner with `AccessError`. So an admin may decide any automation session and an
  owner their own, by construction — re-deriving "who is allowed" here is how
  the two rules come to disagree. The automation user is not a person and gets
  no special case.

WHAT THE NOTICE SAYS, AND WHAT IT REFUSES TO SAY (OTI-6010)

Decision 005 §2 asks every `group_turnstone_manager` member to be told, by Odoo
notification and by email, that an automation is waiting for a tool approval —
naming the run and, "at a high level", what the tool is trying to do. This half
of the job renders that notice; the other half (#6011) delivers it. Nothing here
sends, and nothing here is triggered.

Three boundaries are deliberate:

* **The statement is the judge's, or it is the honest absence of one.**
  `statement` is the verdict's `intent_summary` when a verdict reached Odoo, and
  otherwise exactly `NOTICE_NOT_ASSESSED` — "intent not assessed (judge
  disabled)". It is never the tool name, and never the argument preview,
  dressed up as an explanation: a person reading "odoo_write" in the sentence
  slot would reasonably believe something had assessed the call. Production runs
  `judge.enabled: false` (§7.3), so the absence is the common case and it is
  said in words.

  Why "judge disabled" and not "not assessed"? Because Odoo never reads
  `judge.enabled` — that would be a remote admin call for a sentence — so it
  cannot tell "the judge is switched off" from "the judge ran and summarised
  nothing". Both mean no summary arrived, and in the deployment this was
  written for the reason is the disabled setting. The sentence names the reason
  Odoo can stand behind (`discoveries/turnstone-approval-policy.md` §7.3) and
  the row's `intent_summary` column keeps the shorter `NOT_ASSESSED` for the
  table, where there is no room to explain.

* **The audience is resolved here, the delivery is not.** `_notice_recipients()`
  answers "which people is this notice for": every active
  `group_turnstone_manager` member, minus the automation user (it is not a
  person — nothing in a mailbox belongs to it), minus anyone with no email
  address, who is **logged** rather than raised over. The render returns those
  ids, so #6011 can loop over them without re-deriving the rule; this half never
  loops to send.

* **The body is a template the module ships, not a second renderer.**
  `data/mail_templates.xml` holds the page-break body (the untrusted preview
  starts on its own page, so the part a person reads in a mail client's preview
  pane is the statement rather than somebody's tool arguments). `_notice_body()`
  renders *that* template with the notice's values — one body, editable by an
  administrator, not a second hard-coded copy in Python that a template edit
  would silently not reach. A template that cannot render falls back to a plain
  body and logs: a broken template must not become a silent non-notification.

Nothing in this section writes. The rows stay derived, the session is untouched,
and `render_notice()` is a pure projection of a payload Odoo already holds.
"""

import json
import logging

from lxml import html
from markupsafe import escape
from psycopg2 import errors as psycopg2_errors

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools.misc import format_datetime

_logger = logging.getLogger(__name__)

SESSION = "turnstone.session"

#: The `ir.config_parameter` the installation-wide automation identity lives in.
#: Shared with `turnstone.automation._automation_user()`, the trigger adapters
#: and the settings form — one key, so "who is the automation user" has one
#: answer everywhere (`models/res_config_settings.py`).
AUTOMATION_USER_PARAM = "turnstone_integration.automation_user_id"

#: The xmlid of the notice body this module ships.
#:
#: Named as a constant rather than repeated as a string in two places so the
#: template and the renderer cannot come to disagree about which body is "the"
#: body — the failure that would look like a notification whose text nobody can
#: find in the template.
NOTICE_TEMPLATE = "turnstone_integration.mail_template_turnstone_approval_notice"

#: What the notice says about intent when no judge summary reached Odoo.
#:
#: The exact sentence decision 005 §2 / OTI-6010 asks for. Deliberately not
#: `NOT_ASSESSED` ("not assessed"): the column distinguishes nothing else and
#: has no room to explain, while the notice is read by someone deciding whether
#: to approve a write, and "not assessed (judge disabled)" tells them whose
#: silence it is. Never replaced by the tool name.
NOTICE_NOT_ASSESSED = "intent not assessed (judge disabled)"

#: The unique constraint that IS the once-per-cycle guard.
#:
#: Named so `_notify_one()` can tell "this cycle is already claimed" (the
#: expected, common answer on a re-sync) from any other integrity failure inside
#: the same insert, which is a bug and must not be swallowed as a duplicate. The
#: value is ``<table>_<attribute>``, which is how Odoo names a
#: `models.Constraint` (`table_objects.Constraint.full_name()`).
NOTICE_CYCLE_CONSTRAINT = "turnstone_approval_notice_notice_cycle_uniq"

# -- the delivery half (OTI-6011) ------------------------------------------


def _notice_bus_message(values):
    """The payload one administrator's Odoo notification carries.

    ``simple_notification`` is the bus type the web client already draws as a
    toast (`bus/static/src/simple_notification_service.js`), so this needs no
    client code of its own and lands in whatever page the administrator has
    open — which is the point: the complaint this epic answers is that an
    automation parked on an approval was invisible, and a notice you only see
    if you are already looking at the approvals table is nearly as invisible.

    The toast names all four facts the spec (OTI-5982 path 2) asks for —
    automation, run, tool and intent — because an admin triaging from a toast
    with more than one automation running cannot tell WHICH automation is
    stuck from the tool alone, and that is the complaint this feature exists to
    answer. It stays ONE line and is NOT the preview: that is untrusted tool
    arguments and belongs in the mail's second page, not in a one-line toast.
    """
    automation = (values.get("automation") or "").strip()
    run = (values.get("run") or "").strip()
    tool = values.get("tool") or _("a tool")
    statement = values.get("statement") or ""

    if automation and run:
        title = _("Turnstone approval waiting: %(automation)s") % {
            "automation": automation,
        }
        message = _("run %(run)s is waiting on %(tool)s. %(statement)s") % {
            "run": run,
            "tool": tool,
            "statement": statement,
        }
    else:
        # A session with no automation or run behind it (interactive, or a
        # name that did not resolve): name what we do know, never something
        # false.
        title = _("Turnstone approval waiting: %(tool)s") % {"tool": tool}
        message = statement

    return {
        "type": "warning",
        "title": title,
        "message": message,
        "sticky": False,
    }


#: The many2one fields a row carries, and so the ones that have to be answered
#: with an `[id, display_name]` pair when a client asks for their sub-fields.
#: Named once rather than repeated in the three read paths (`_project()`,
#: `read()`/`web_read()`, `search_read()`), so none of them can drift back to a
#: bare id on a screen the others shape correctly (OTI-6189).
_MANY2ONE = ("session_id", "automation_id", "automation_run_id", "connection_id")

#: The fields `read()` and `search_read()` answer when the caller names none —
#: the handful the table and its own buttons use. One constant so the two
#: classic entry points cannot come to have different defaults.
_CLASSIC_FIELDS = ("id", "session_id", "cycle_id", "tool_name")

#: How many cycles one session's synthetic ids are spread over.
#:
#: The id is ``session.id * _ID_WIDTH + ordinal``, so this is the ceiling on
#: pending cycles per session before two synthetic ids collide. Turnstone parks
#: a session on ONE gate thread at a time (`PendingApprovalDetail` is "one entry
#: per live approval CYCLE") and the observed payloads carry one or two, so 1000
#: is three orders of magnitude of headroom. Exceeding it would not hide a row —
#: every row is still returned — it would only make two ids repeat.
_ID_WIDTH = 1000

#: What the intent column says when no judge verdict reached Odoo.
#:
#: A sentence rather than an empty cell, because the two are read differently:
#: an empty cell looks like missing data, while "not assessed" is the actual
#: fact.
NOT_ASSESSED = "not assessed"


class TurnstoneApproval(models.TransientModel):
    """One pending approval cycle, derived from its session's stored payload."""

    _name = "turnstone.approval"
    _description = "Turnstone Pending Approval"
    _rec_name = "tool_name"
    _order = "waiting_since asc, id asc"
    #: Transient, so Odoo vacuums it. Nothing is stored here — every read is
    #: answered from the sessions — so the vacuum only ever removes rows that
    #: were never the record of anything. Declared anyway because a wizard
    #: table that grows forever would be a leak even when it is empty.
    _transient_max_hours = 1.0

    # -- the row's identity -------------------------------------------------
    #
    # Declared so the view knows the fields and their types; the VALUES come
    # from `_rows_for()`, never from these columns. Nothing in this module ever
    # creates a row, and the ACL grants no create bit, so the columns stay empty
    # and no code path can read a stale copy out of them: `read()` and
    # `web_search_read()` are overridden below and never fall through to the
    # ORM's column reader.
    session_id = fields.Many2one(
        SESSION, string="Session", readonly=True, index=True,
        ondelete="cascade",
        help="The chat the approval is waiting in. Opening it is how the "
             "approval is resolved — the row links straight there.",
    )
    cycle_id = fields.Char(
        readonly=True,
        help="Turnstone's id for one approval CYCLE — the gate thread parked "
             "in `approve_tools`. One row per cycle: two rows for one cycle "
             "would tell a person to resolve the same thing twice.",
    )
    call_id = fields.Char(
        readonly=True,
        help="The primary tool call in the cycle. One cycle can hold several "
             "calls (`items[]`); the row names the first, which is the one "
             "Turnstone echoes back on approve.",
    )
    tool_name = fields.Char(
        readonly=True,
        help="The tool that is waiting — `func_name`, or `approval_label` when "
             "the server names no function.",
    )
    intent_summary = fields.Char(
        readonly=True,
        help="What the judge says the call is trying to do, when a verdict "
             "exists. \"not assessed\" when it does not — production runs with "
             "`judge.enabled: false`, so this is the common case and it is said "
             "rather than left blank.",
    )
    preview = fields.Text(
        readonly=True,
        help="Turnstone's own short rendering of the call's arguments, as the "
             "chat shows it. Untrusted content: it is a tool call's arguments, "
             "which can contain whatever the agent read.",
    )
    waiting_since = fields.Datetime(
        readonly=True,
        help="When this cycle was first seen pending — the `notified_at` of "
             "its `turnstone.approval.notice` row, written once when the poll "
             "first announced it. For a cycle with no notice row yet (before "
             "the first announce), the session's `last_activity`, which the "
             "sync re-stamps on every poll tick and so is only a lower bound "
             "until the notice exists. Never `last_activity` once a notice "
             "row exists: that value moves forward with every tick and would "
             "reset the waiting time (OTI-6193).",
    )

    # -- what the row is attached to ---------------------------------------
    automation_run_id = fields.Many2one(
        "turnstone.automation.run", string="Run", readonly=True,
        ondelete="set null",
        help="The run that started this session. Empty for a chat a person "
             "started — only automation sessions are linked here.",
    )
    automation_id = fields.Many2one(
        "turnstone.automation", string="Automation", readonly=True,
        ondelete="set null",
        help="The rule the run belongs to, so rows can be grouped by the "
             "automation they came from.",
    )
    session_name = fields.Char(string="Session Title", readonly=True)
    connection_id = fields.Many2one(
        "turnstone.connection", readonly=True, ondelete="set null",
    )

    # -- access ------------------------------------------------------------

    @api.model
    def _check_read_access(self):
        """Refuse the model unless the caller may read sessions at all.

        The rows carry a tool call's arguments and a session's name, so reading
        them IS reading the session. This asks the session model for its own
        model-level permission; the per-record half is `search()` on sessions in
        `_candidate_sessions()`, which runs the caller's record rules.

        Why not the `_check_access` hook: Odoo 19 expects it to RETURN
        ``(records, raiser)`` or ``None`` (``orm/models.py:4141``), and
        ``has_access()`` / ``_filtered_access()`` call it too. An override that
        raised there would break both.
        """
        self.env[SESSION].check_access("read")

    @api.model
    def _deny_write(self, operation):
        """Refuse any operation that would change a row.

        A derived row has nothing to write: there is no stored copy, and the
        approval itself is resolved in the session (and, from #5979, through a
        method on this model that talks to Turnstone). A silent no-op is how a
        UI that offers an edit ships broken, so this raises instead.
        """
        raise AccessError(_(
            "A pending approval is a view of its session, not a record you can "
            "change. Open the session to act on %(op)s.",
            op=operation,
        ))

    # -- building rows -----------------------------------------------------

    @api.model
    def _candidate_sessions(self):
        """The sessions that could carry an approval, as the caller may see them.

        Narrow before broad on purpose: `has_pending_approval` is the stored
        boolean the sync maintains, so the database filters and this model never
        parses a payload it does not have to. `search()` then applies the
        caller's record rules, which is the whole of the visibility story.
        """
        return self.env[SESSION].search(
            [("has_pending_approval", "=", True)],
            order="last_activity asc, id asc",
        )

    @api.model
    def _rows_for(self, session):
        """The rows one session's payload produces, as plain dicts.

        Returns a list because ONE session can hold several pending cycles, and
        emits one row per (session, cycle) — never one per item — because a cycle
        is what a person resolves (`PendingApprovalDetail` is "one entry per live
        approval CYCLE", §4) and `cycle_id` is what the approve call echoes back.

        A payload that does not parse is logged and yields no rows rather than
        raising: one corrupt session must not blank the whole table for every
        administrator. `_flatten_approvals()` already tolerates a non-dict cycle,
        so this defends against a shape neither it nor the sync anticipated — not
        against normal operation.
        """
        try:
            cycles = json.loads(session.pending_approval_json or "[]")
        except (TypeError, ValueError):
            _logger.warning(
                "Session %s: pending_approval_json is not JSON; the approvals "
                "table shows nothing for it rather than failing for everyone.",
                session.id,
            )
            return []
        if not isinstance(cycles, list):
            return []

        # The run that started this session, if any. A session can in principle
        # be linked from more than one run (a retry points at the same session),
        # so this takes the newest and says so — a row must name ONE run.
        run = self.env["turnstone.automation.run"].search(
            [("session_id", "=", session.id)],
            order="create_date desc, id desc", limit=1,
        )
        # The first-seen moment of each pending cycle, from the notice rows the
        # delivery half writes (OTI-6193). `session.last_activity` cannot carry
        # the waiting time: `sync_from_server()` re-stamps it on EVERY poll
        # tick, so a cycle waiting 40 minutes would display as "a few seconds"
        # five minutes after it was first seen. The notice row's `notified_at`
        # is written once, when the poll first saw the cycle pending, and never
        # moves. Read with `sudo()`: a notice is a fact about a cycle, and a
        # user who can see the row (their session passed `search()` above)
        # need not be able to read the notice model directly.
        notice_model = self.env["turnstone.approval.notice"].sudo()
        waiting = {n.cycle_id: n.notified_at for n in notice_model.search([
            ("session_id", "=", session.id),
        ])}

        rows = []
        seen = set()
        # The ordinal is the cycle's position in the payload, which is what the
        # synthetic id encodes. It counts every cycle, including ones skipped
        # below, so a later cycle's id does not shift when an earlier one is
        # malformed.
        for ordinal, flat in enumerate(session._flatten_approvals(cycles)):
            cycle_id = flat.get("cycle_id")
            # Identity is the cycle. A cycle with no id cannot be told apart
            # from another one, and Turnstone always sends one (it is the value
            # echoed back on approve), so an id-less or repeated cycle is a
            # payload this module does not understand — skip it rather than
            # invent an identity that would merge two rows into one.
            if not cycle_id or cycle_id in seen:
                continue
            seen.add(cycle_id)
            rows.append({
                "id": session.id * _ID_WIDTH + ordinal,
                "session_id": session.id,
                "session_name": session.name,
                "connection_id": session.connection_id.id or False,
                "cycle_id": cycle_id,
                "call_id": flat.get("call_id") or False,
                "tool_name": flat.get("tool") or False,
                "preview": flat.get("preview") or False,
                "intent_summary": self._intent(flat.get("judge")),
                # First seen (the notice's `notified_at`) once the cycle has
                # been announced; the session's re-stamped `last_activity` is
                # only a fallback for a cycle no notice covers yet — better a
                # value that under-reports the wait than an empty column, and
                # the email reads this same value so the two cannot disagree.
                "waiting_since": waiting.get(cycle_id) or session.last_activity,
                "automation_run_id": run.id or False,
                "automation_id": run.automation_id.id or False,
            })
        return rows

    @staticmethod
    def _intent(verdict):
        """The intent summary a verdict carries, or `NOT_ASSESSED`.

        Three shapes reach here, and they are not the same claim:

        * **A judge verdict object carrying `intent_summary`** — the judge ran and
          said what the call is for. Returned.
        * **A verdict object without one, or a plain string** — the observed
          heuristic shape is the plain string `"ask"` (§4, and the mock sends
          exactly that). It is a TIER marker that has already decided to ask; it
          is not an assessment of intent, and rendering it in the intent column
          would claim the judge summarised something it never looked at.
        * **Nothing at all** — `judge.enabled: false` in production (§7.3), so no
          verdict exists. `NOT_ASSESSED`.

        Collapsing the last two into one string is deliberate: from the reviewer's
        seat both mean "no judge looked at this", and a column that distinguished
        them would teach a vocabulary the person does not need in order to decide.
        """
        if isinstance(verdict, dict):
            summary = (verdict.get("intent_summary") or "").strip()
            if summary:
                return summary
        return NOT_ASSESSED

    @api.model
    def _all_rows(self, domain=None):
        """Every row the caller may see, filtered and in the model's own order."""
        rows = []
        for session in self._candidate_sessions():
            rows.extend(self._rows_for(session))
        if domain:
            rows = [row for row in rows if self._matches(row, domain)]
        # `waiting_since` first: the oldest wait is the one to look at. The later
        # keys only make the order total, so two reads of an unchanged set cannot
        # disagree — which is what a client's paging assumes.
        rows.sort(key=lambda r: (
            r["waiting_since"] or fields.Datetime.now(),
            r["session_id"],
            str(r["cycle_id"]),
        ))
        return rows

    @api.model
    def _matches(self, row, domain):
        """Whether one row satisfies a client domain.

        A derived row has no SQL to push a domain into, so it is evaluated here.
        The subset implemented is exactly what `views/turnstone_approval_views.xml`
        can emit — equality, ``in``/``not in``, and the ``like``/``ilike`` family
        the search box produces — and anything else raises rather than quietly
        matching everything: a filter that silently does nothing is worse than a
        refusal, because the person believes what they are looking at is filtered.
        """
        return all(
            self._matches_leaf(row, leaf)
            for leaf in self._flatten_domain(domain)
        )

    @staticmethod
    def _flatten_domain(domain):
        """The leaves of a domain, with `&` (the implicit default) applied.

        `|` is refused: the search view in this module never emits it, and
        evaluating it half-right would be the silent-wrong-answer case above.
        """
        leaves = []
        for token in domain:
            if isinstance(token, str):
                if token == "&":
                    continue
                raise UserError(_(
                    "This table cannot evaluate the '%(op)s' domain operator. "
                    "Search by tool, session or automation instead.",
                    op=token,
                ))
            leaves.append(token)
        return leaves

    @staticmethod
    def _matches_leaf(row, leaf):
        field, operator, value = (list(leaf) + [None, None, None])[:3]
        actual = row.get(field)
        if operator == "=":
            return actual == value or (not actual and not value)
        if operator == "!=":
            return not (actual == value or (not actual and not value))
        if operator == "in":
            return actual in (value or [])
        if operator == "not in":
            return actual not in (value or [])
        if operator in ("like", "ilike", "=like", "=ilike", "not like", "not ilike"):
            needle = (value or "").strip("%")
            hay = "" if actual is None else str(actual)
            if "ilike" in operator:
                found = needle.lower() in hay.lower()
            else:
                found = needle in hay
            return not found if operator.startswith("not ") else found
        raise UserError(_(
            "This table cannot evaluate the '%(op)s' filter on '%(field)s'.",
            op=operator or "", field=field or "",
        ))

    @api.model
    def _row_by_id(self, row_id):
        """The row with this synthetic id, or None — re-read through access.

        The decode is ``(session_id, ordinal)`` and the session is browsed
        through `self.env`, so its record rules apply: a forged id can only ever
        name a session the caller could already open.
        """
        if not isinstance(row_id, int) or row_id <= 0:
            return None
        session_id, _ordinal = divmod(row_id, _ID_WIDTH)
        session = self.env[SESSION].search([
            ("id", "=", session_id),
            ("has_pending_approval", "=", True),
        ], limit=1)
        if not session:
            return None
        for row in self._rows_for(session):
            if row["id"] == row_id:
                return row
        return None

    def _many2one_name(self, name, res_id, context=None):  # noqa: D401 - see below
        """The display name of one related record, or False when it is gone.

        ``sudo()`` on purpose, exactly as ``Many2one.convert_to_read()`` is
        (`orm/fields_relational.py:366`): whether a many2one can be *named* is a
        property of the record it points at, not of the reader's rights on it —
        and the row already carries the session's title as a plain column, so
        this discloses nothing the reader could not already read.

        Never raises. A rule, run or connection deleted between the row being
        built and this call answers ``False``, which the client draws as an
        empty cell; a `MissingError` here would take the list down for every
        user, which is the failure this ticket exists to remove. ``exists()`` is
        the guard because it answers from the recordset instead of raising.
        """
        if not res_id:
            return False
        record = self.sudo().env[self._fields[name].comodel_name].browse(res_id)
        if context:
            # The list's specification carries the field's own context
            # (`getFieldsSpec()` adds one to every many2one). Base `web_read`
            # applies it to the co-recordset, so it is applied here too: a
            # translation or a company filter the view asked for is honoured
            # rather than silently dropped.
            record = record.with_context(**context)
        if not record.exists():
            return False
        return record.display_name or False

    def _many2one_value(self, name, res_id, wants_name, context=None):
        """How one many2one leaves this model: ``[id, name]``, a bare id, False.

        `wants_name` is whether the caller asked for the field's own sub-fields
        — a specification's ``fields`` entry, or a classic ``read()`` (which has
        always answered many2one fields as a pair, `orm/models.py:_read_format`).

        Returning a **list** rather than a dict is deliberate: it is the shape
        `_classic_read` produces, the shape the client's `parseServerValue`
        accepts for a many2one (`utils.js:517`), and it is what the acceptance
        criterion for OTI-6189 names. A caller that asked for no sub-fields gets
        the bare id, which is the shape the pre-existing tests read.

        With no name asked for, the id is returned **without a lookup**: the
        caller wanted the value, the client asked for nothing to render, and a
        per-row `exists()` on every column would be a query the bare path does
        not need. With a name asked for, an id that names nothing answers
        ``False`` rather than a bare id — because in that shape a bare id is not
        a lesser answer, it is the crash this ticket is about (`'display_name'
        in 4`), and a deleted rule rendered as an empty cell is the honest
        thing.
        """
        if not res_id:
            return False
        if not wants_name:
            return res_id
        label = self._many2one_name(name, res_id, context=context)
        if label is False:
            return False
        return [res_id, label]

    def _project(self, row, specification):
        """Shape one row to a client `specification` (Odoo 19's field dict).

        Three kinds of entry, and the difference matters:

        * a **many2one** whose spec carries ``fields`` is answered with
          ``[id, display_name]`` — the client asked for the sub-record, and a
          bare id makes it crash on `'display_name' in 4`. With no ``fields``
          entry it keeps the bare id, which is the shape the current tests send
          and the client accepts.
        * ``display_name`` on the row itself is synthesised from the tool name,
          because a derived row has none and a row with no label is unclickable
          in practice.
        * everything else is the row's own value.
        """
        values = {"id": row["id"]}
        for name, spec in (specification or {}).items():
            if name == "__count":
                # A grouped read's total. This table does not group (there is no
                # `read_group` here), so answering it would invent a number.
                continue
            if name == "display_name":
                values[name] = row.get("tool_name") or _("Approval")
                continue
            if name in _MANY2ONE:
                subs = (spec or {}).get("fields") or {}
                values[name] = self._many2one_value(
                    name, row.get(name),
                    wants_name=bool(subs),
                    context=(spec or {}).get("context"),
                )
                continue
            values[name] = row.get(name, False)
        return values

    # -- the calls a client actually makes ---------------------------------

    @api.model
    def web_search_read(self, domain, specification, offset=0, limit=None,
                        order=None, count_limit=None):
        """Odoo 19's list-view call — answered directly, with no ids to resolve.

        This is the call the web client makes for a list
        (`web/models/models.py:66`). Overridden rather than left to `search()`
        for the reason the module docstring gives: a derived row has no stored
        id, and `search()` would have to `create()` rows to produce one.

        `length` is the FULL match count, not the page's, because the pager reads
        it as the total. `limit` applies to rows, so a session with three pending
        cycles contributes three.
        """
        self._check_read_access()
        rows = self._all_rows(domain)
        total = len(rows)
        page = rows[offset:] if offset else rows
        if limit:
            page = page[:limit]
        return {
            "length": total,
            "records": [self._project(row, specification) for row in page],
        }

    @api.readonly
    def web_read(self, specification):
        """The form's read — answered here because the base one cannot be.

        ``Base.web_read()`` resolves each many2one through ``self[field_name]``
        (`web/models/models.py:140`), which fetches the *stored* column. A
        derived row has no stored record, so that read raises
        ``MissingError: Record does not exist or has been deleted`` — the form
        was not merely mis-rendered, it could not be opened at all.

        So the shape is built from the same rows the list uses: one dict per
        record, many2one fields answered as ``[id, display_name]`` when the
        specification asked for sub-fields (which is always, from the client).
        Answering it here rather than letting the base implementation fall back
        to `read()` is what keeps `load=None` ("no display names") meaningful —
        the form asks for ids alone in some flows.
        """
        # An empty specification is "ids only", exactly as the base method reads
        # it, and a spec of `{'id': {}}` likewise: answering the classic default
        # fields unasked would make a cheap id read compute display names.
        return self._read_rows(
            self, list(specification) or ["id"], wants_names=True,
        )

    @api.model
    def search_read(self, domain=None, fields=None, offset=0, limit=None,
                    order=None, **kwargs):
        """The classic RPC, and what `read_group`-less clients fall back to.

        A classic read answers many2one fields as ``[id, name]``
        (`orm/models.py:_read_format`, ``load='_classic_read'``), so this does
        too — the caller asked for the field, not for an id. ``load=None``, the
        documented way to ask for bare ids, is honoured the same way it is in
        `read()`.
        """
        self._check_read_access()
        rows = self._all_rows(domain)
        page = rows[offset:] if offset else rows
        if limit:
            page = page[:limit]
        wanted = fields or list(_CLASSIC_FIELDS)
        wants_names = kwargs.get("load", "_classic_read") == "_classic_read"
        out = []
        for row in page:
            values = {}
            for name in wanted:
                if name in _MANY2ONE:
                    values[name] = self._many2one_value(
                        name, row.get(name), wants_name=wants_names,
                    )
                else:
                    values[name] = row.get(name, False)
            out.append(values)
        return out

    @api.model
    def search_count(self, domain=None, limit=None):
        """How many rows match — the pager's number, answered without ids."""
        self._check_read_access()
        return len(self._all_rows(domain))

    def read(self, fields=None, load="_classic_read"):
        """Read rows by the synthetic ids a list handed out.

        Each id is decoded back to its ``(session, cycle)`` and that session's
        payload is re-read, rather than a position being looked up in a freshly
        built list. So a read of a row that still exists returns what that row
        says NOW — an approval the server resolved between the list and the open
        reads as resolved, not as a stale copy — and a row whose cycle is gone
        returns just its id, which is the honest answer for something that no
        longer exists.

        ``load='_classic_read'`` (the default) answers many2one fields as
        ``[id, display_name]``, which is what the base ORM does for a stored
        field; ``load=None`` gives the bare ids, for a caller reading shapes
        rather than names.
        """
        return self._read_rows(self, fields, wants_names=(load == "_classic_read"))

    def _read_rows(self, records, fields, wants_names):  # noqa: D401 - see read()
        """`read()` and `web_read()` — one implementation, so they agree.

        Two paths that shape the same row and can drift is exactly how the list
        came to answer a pair and the form to answer nothing at all.
        """
        self._check_read_access()
        wanted = fields or list(_CLASSIC_FIELDS)
        out = []
        for record in records:
            row = self._row_by_id(record.id)
            if row is None:
                out.append({"id": record.id})
                continue
            values = {"id": record.id}
            for name in wanted:
                if name == "display_name":
                    values[name] = row.get("tool_name") or _("Approval")
                elif name in _MANY2ONE:
                    values[name] = self._many2one_value(
                        name, row.get(name), wants_name=wants_names,
                    )
                else:
                    values[name] = row.get(name, False)
            out.append(values)
        return out

    def write(self, vals):
        """Refused: a derived row has nothing to write."""
        self._deny_write("write")

    @api.model_create_multi
    def create(self, vals_list):
        """Refused: a row appears because a session says it is pending."""
        self._deny_write("create")

    def unlink(self):
        """Refused: a row goes away when the approval does."""
        self._deny_write("unlink")

    def _transient_vacuum(self):
        """Report the vacuum done without unlinking anything.

        Odoo's autovacuum (`ir_autovacuum._transient_clean_rows_older_than`)
        deletes this model's rows with `records.unlink()`, which `unlink()`
        above refuses for a person — and so refused the vacuum itself, logging
        an AccessError every cycle (OTI-6192). That blanket denial is right for
        a caller and wrong for the ORM's own GC.

        Short-circuiting here is the narrow fix: the table never holds a row
        worth vacuuming (every read is derived from the sessions — see the
        `_transient_max_hours` docstring above), and nothing else calls
        `unlink()`, so there is no reason to weaken it. The vacuum reports
        success with no rows touched, and the cron history stays clean.
        """
        # The default returns (model_name, has_remaining); the tuple shape is
        # what ir.autovacuum's debug log names, so keep it.
        return self._name, False

    # -- what a person does with a row -------------------------------------

    def action_transcript(self):
        """The read-only stream a person reviews before deciding, or None.

        ONE accessor, and it is the chat's own precedence: the archive when the
        server offers it, the stored view otherwise. See `_stream_vals()` for
        why the two can never be merged, and why the archive alone would render
        an empty pane over every live approval.

        **No remote call.** Everything here is Odoo's own: the row is decoded
        from the synthetic id (`_row_by_id()`), the session is browsed through
        `self.env` so its record rules apply, and `_archive_payload()` returns
        ``available: False`` without querying while the remote is alive. So the
        pane renders on open, before anything is asked of Turnstone.

        The response carries ``read_only: True``, because a pane that merely
        *happens* to draw no composer reads as a pane that is still loading one.

        A row whose cycle has gone has no transcript to offer and returns None:
        the honest answer for something that no longer exists.
        """
        row = self._one_row()
        if row is None:
            return None
        # In the caller's env, so a session they may not read is refused with
        # AccessError: reading the stream IS reading the session.
        session = self.env[SESSION].browse(row["session_id"])
        session.check_access("read")
        return self._stream_vals(row, session)

    def action_decide(self, approved, feedback=None):
        """Approve or deny this cycle, through the session's own `action_approve()`.

        ONE call to `action_approve()` per decision, never two: it ends in
        `sync_from_server()`, so a second call doubles the remote reads and can
        race #detect into a duplicate turn.

        Called as an object method on the row (`browse(row_id).action_decide(…)`)
        so a forged id can only ever name a cycle on a session the caller may
        already read. Access is then `action_approve()`'s own `_check_owner()` —
        a manager may decide any automation session, an owner their own, and
        anyone else is refused with `AccessError` there rather than by a second
        check here that could drift from it.

        Returns ``{"answered": bool, "answered_elsewhere": bool, "session":
        <payload>}`` — or ``None`` for a row that no longer exists.
        ``answered_elsewhere`` is the server's ``already_resolved``: the decision
        was recorded before this click (a second tab, a retry), so nothing was
        logged and the row has already left the table. The client says so rather
        than showing an error for a click that worked the first time. It is read
        from the ``already_resolved`` key `turnstone.session.action_approve()`
        puts on its payload — the one place that knows the click was a no-op —
        never from a second request.

        ``feedback`` is passed through only when it is a string. An empty string
        is the ordinary "no feedback".
        """
        if not isinstance(approved, bool):
            # The client sends a boolean; anything else is a caller that guessed,
            # and a "true" string read as approvable would record the opposite of
            # what was meant.
            raise UserError(_("Approved must be true or false."))
        if feedback is not None and not isinstance(feedback, str):
            raise UserError(_("Feedback must be a string."))
        row = self._one_row()
        if row is None:
            return None
        # `self.env`, never `self.sudo()`: the browse is harmless but the
        # check_access() that follows is the whole access decision, and it must
        # run as the caller — a manager may decide any automation session, an
        # owner their own, and anyone else is refused with AccessError here.
        session = self.env[SESSION].browse(row["session_id"])
        session.check_access("write")
        result = session.action_approve(approved, feedback=feedback or None) or {}
        # Which way the click went. The only thing that can tell "I resolved it"
        # from "it was already resolved" is the server's answer, and
        # `action_approve()` is where that distinction still exists: a 409
        # "stale cycle_id" becomes the `already_resolved` key it puts on the
        # payload it returns. Reading it downstream is impossible — the payload
        # shows the same resolved state either way, because the cycle is gone
        # from `pending_approval_json` in both cases (the rows are derived, so
        # "the row is gone" and "the cycle was resolved" are the same fact) —
        # and asking the server twice is exactly what this ticket may not do.
        answered_elsewhere = bool(result.get("already_resolved"))
        return {
            "answered": not answered_elsewhere,
            "answered_elsewhere": answered_elsewhere,
            "session": result,
        }

    def _one_row(self):
        """This recordset's one row, or None.

        A decision is one row's, and a recordset holding more than one would make
        "which cycle was decided" a question; answering it by taking `self[0]` is
        how a click decides about a row a person was never shown. So anything but
        exactly one row is None.
        """
        if len(self) != 1:
            return None
        # Decoded in sudo so the SESSION can be found even when the caller may
        # not read it yet: "this is not yours" is then said as `AccessError` by
        # the `check_access()` the callers below make, not as the silence a
        # rule-filtered search would give. A cycle that really is gone is None
        # either way, which is its own answer (see the callers).
        return self.sudo()._row_by_id(self.id)

    def _stream_vals(self, row, session):
        """What the stream says, in the chat's own precedence.

        * **The archive**, when `_archive_payload()` offers it — Turnstone
          answered 404 and Odoo archived live turns. Its `a<id>` row ids, its
          supersession semantics and its coverage note are the chat's, verbatim,
          because a second shaping of the same turns is how this pane and the
          chat come to disagree about what the conversation is.
        * **The chat's stored view**, otherwise — `_as_dict()["messages"]`, the
          same rows the thread renders on a live workstream. Read here rather
          than re-shaped, because a second shaping is a second thing that can
          drift.

        The two are never merged: a half-live, half-archive thread is a
        conversation that never existed. `source` names which one was chosen, so
        the pane can say it on screen rather than leaving the reader to infer it
        from the ids. An approval row can never meet an available archive (a 404
        clears the row's payload — see the module docstring), so `source` is
        ``view`` for every row that exists; the archive arm is the same
        precedence the chat applies, kept so the two cannot disagree.
        """
        archive = session._archive_payload()
        if archive["available"]:
            messages, source = archive["messages"], "archive"
            hidden_older = archive["hidden_older"]
        else:
            messages = session._as_dict()["messages"]
            source = "view" if messages else None
            hidden_older = 0
        observed_from_start = archive["observed_from_start"]
        observed_note = archive["observed_note"]
        return {
            "session_id": session.id,
            "session_name": session.name,
            "cycle_id": row["cycle_id"],
            "call_id": row["call_id"],
            "tool_name": row["tool_name"],
            "intent_summary": row["intent_summary"],
            # The call's own argument preview, so the pane can show what is being
            # decided about from the SAME response as the conversation — a second
            # call for one row would be a second read of one decision's evidence.
            "preview": row["preview"] or "",
            # The caller's chat palette, so this screen draws on the chat's field
            # in the chat's theme. Read here rather than in the browser because
            # `res.users.turnstone_chat_theme` is a stored preference the client
            # has no other cheap way to reach, and an extra round trip for a
            # colour is one this pane does not need to make.
            "theme": (
                "dark"
                if self.env.user.turnstone_chat_theme == "dark"
                else "light"
            ),
            # The session's own three facts, unchanged: they are what makes an
            # empty stream a stated one, rather than looking like data loss.
            "remote_gone": session.remote_gone,
            "sync_note": session.sync_note or "",
            "state": session.state,
            "read_only": True,
            # Which record was chosen (`archive` or `view`), and the archive
            # arm's own payload verbatim when it was — `available: False`
            # is the server's honest answer for a live remote, not an empty
            # pane, and the pane reads `hidden_older`/`observed_note` from
            # here to say what it is not showing.
            "archive": archive,
            "source": source,
            "messages": messages,
            "hidden_older": hidden_older,
            "observed_from_start": observed_from_start,
            "observed_note": observed_note,
        }

    def action_open_approval(self):
        """Open the review-and-decide screen for this row.

        The row is the unit of decision (#5977), so the screen is opened BY ROW
        ID and never by session: one session can hold several pending cycles and
        ``params: {"session_id": …}`` would leave the screen to guess which one
        it was opened for. The id is the synthetic one the table handed out, and
        the screen re-reads it through `action_transcript()` — so a forged id is
        refused there, by the same decode every other entry point uses, rather
        than by a second check here that could drift from it.
        """
        self.ensure_one()
        return {
            "type": "ir.actions.client",
            "tag": "turnstone_integration.approval",
            "name": _("Review approval"),
            "params": {"row_id": self.id},
        }

    def action_open_session(self):
        """Open the chat where this approval can be resolved.

        The row is a pointer, and the thing it points at is the chat: the
        approve/deny UI lives there today, and #5979 moves it onto a row. This
        returns the same client action the session's own button uses, so the two
        cannot drift apart.
        """
        self.ensure_one()
        row = self._row_by_id(self.id)
        if row is None:
            return False
        session = self.env[SESSION].browse(row["session_id"])
        session.check_access("read")
        return session.action_open_chat()

    # -- the honest empty state -------------------------------------------

    @api.model
    def _empty_state(self):
        """What "no rows" means, in words.

        A view's `help` is static, so the action carries the same sentence; this
        exists for a caller that wants it and for the test that pins it. The
        distinction it draws is the one a person needs: an empty table means
        *nothing is waiting*, which is good news, not a broken screen.
        """
        return _(
            "No tool call is waiting on a person right now. This table fills "
            "when an automated session stops for a tool approval — the session "
            "parks in Turnstone and the row appears here. Nothing waiting is "
            "the healthy state.",
        )

    # -- the notice (OTI-6010) ---------------------------------------------

    def render_notice(self):
        """What the approval notification says, for THIS row — or None.

        The one rendering entry point, and the sibling ticket's first call: it
        returns a dict rather than a single string because the notice has two
        consumers — a person reading an email body, and a client drawing an Odoo
        notification — and flattening it to one string would force the second
        consumer to parse the first one's prose.

        Returns ``None`` for a row whose cycle has gone, the same honest answer
        `action_transcript()` gives for something that no longer exists. Never
        raises for a missing automation, run or session: the notice is fired
        from a cron (#6011), and a notice that raised there would be a
        non-notification with a traceback.

        Read-only, by construction: every field is derived from the session's
        stored payload (see `_notice_vals()`), and nothing is written back to
        the session or the transcript.
        """
        row = self._one_row()
        if row is None:
            return None
        # In the caller's env, so a session they may not read is refused with
        # AccessError — reading the notice IS reading the session, exactly as
        # `action_transcript()` says it is for the stream.
        self.env[SESSION].browse(row["session_id"]).check_access("read")
        return self._notice_vals(row)

    @api.model
    def _notice_vals(self, row):
        """One row dict's notice, as values — the renderer's pure core.

        ``row`` is what `_rows_for()` emits (or `_row_by_id()` returns), which is
        what lets #6011 render the notice for a cycle it has just detected
        without a second decode and without this method needing a browsed
        record that the transient table never stores.

        Every value is a fact from the payload or a name resolved by id:

        * ``automation`` / ``run`` / ``session_name`` — what fired, and where.
          Read with ``sudo()`` and ``exists()``: these are configuration names,
          and a run whose rule was deleted, or a session the notice's reader
          cannot otherwise open, must still produce a notice that names nothing
          false rather than raising inside a cron.
        * ``tool`` — the tool that is waiting (`func_name`, or the label the
          server gave), the thing a person is deciding about.
        * ``statement`` — see `_statement()`: the judge's summary or the exact
          "intent not assessed (judge disabled)".
        * ``preview`` — Turnstone's own rendering of the call's arguments, kept
          separate from the statement because it is *untrusted evidence*, not an
          explanation: it can contain whatever the agent read. The body puts it
          after a page break for that reason.
        * ``recipient_ids`` / ``skipped_recipient_ids`` — from
          `_notice_recipients()`. Returned rather than sent; see the module
          docstring on the split with #6011.
        """
        automation = self.env["turnstone.automation"].sudo().browse(
            row.get("automation_id") or []
        ).exists()
        run = self.env["turnstone.automation.run"].sudo().browse(
            row.get("automation_run_id") or []
        ).exists()
        session = self.env[SESSION].sudo().browse(
            row.get("session_id") or []
        ).exists()
        tool = (row.get("tool_name") or "").strip()
        statement = self._statement(row.get("intent_summary"))
        waiting_since = fields.Datetime.to_datetime(row.get("waiting_since"))
        recipients, skipped = self._notice_recipients()
        values = {
            "row_id": row.get("id"),
            "cycle_id": row.get("cycle_id") or "",
            "call_id": row.get("call_id") or "",
            "automation": automation.display_name or "",
            "run": run.display_name or "",
            "tool": tool or _("(the tool Turnstone did not name)"),
            "statement": statement,
            "preview": (row.get("preview") or "").strip(),
            "session_name": (
                session.name if session else (row.get("session_name") or "")
            ),
            "waiting_since": waiting_since,
            "waiting_since_text": (
                format_datetime(self.env, waiting_since) if waiting_since else ""
            ),
            "recipient_ids": recipients.ids,
            "skipped_recipient_ids": skipped.ids,
        }
        values["subject"] = self._notice_part("subject", values)
        values["body"] = self._notice_part("body_html", values)
        return values

    @staticmethod
    def _statement(intent_summary):
        """The notice's one-line answer to "what is it trying to do".

        The judge's `intent_summary` where one reached Odoo, and
        `NOTICE_NOT_ASSESSED` otherwise. A summary is the only thing in the
        payload that is an *assessment*; the tool name is what the call is, and
        the preview is what the call's arguments look like — neither answers the
        question, so neither is ever substituted for the answer.

        `_intent()` already refuses to treat the heuristic string `"ask"` as a
        summary, so the value arriving here is a real summary or `NOT_ASSESSED`;
        checking both spellings keeps this honest if a caller hands it a raw
        `_intent()` result or an empty string.
        """
        summary = (intent_summary or "").strip()
        if summary and summary != NOT_ASSESSED:
            return summary
        return NOTICE_NOT_ASSESSED

    @api.model
    def _notice_automation_user(self):
        """The configured automation identity, or an empty recordset.

        Read from the same `ir.config_parameter` the launch service refuses
        without (`turnstone.automation._automation_user()`), and deliberately
        tolerant: an unreadable value means "no automation user configured",
        never an exception, because this is answering a question about an
        audience, not launching anything.
        """
        raw = self.env["ir.config_parameter"].sudo().get_param(
            AUTOMATION_USER_PARAM
        )
        if not raw:
            return self.env["res.users"]
        try:
            return self.env["res.users"].sudo().browse(int(raw)).exists()
        except (TypeError, ValueError):
            _logger.warning(
                "%s is not a user id; the approval notice treats it as no "
                "automation user configured.",
                AUTOMATION_USER_PARAM,
            )
            return self.env["res.users"]

    @api.model
    def _notice_recipients(self):
        """Who the notice is FOR: the managers, minus machines, minus no-email.

        Returns ``(recipients, skipped)``:

        * ``recipients`` — active `group_turnstone_manager` members with an email
          address: the audience decision 005 §2 names (every admin).
        * ``skipped`` — those members who have no email address. They are
          returned rather than dropped so the delivery half can still reach them
          by Odoo notification, and each one is **logged**: a person who is owed
          a notice and cannot be emailed is an operational fact an administrator
          needs to see, and raising here would turn it into no notice at all for
          everybody.

        The **automation user is removed even when it is in the group**. It is an
        identity the launch service runs as, not a person; it has no inbox to
        open and no judgement to make about a tool call. Excluding it here rather
        than in the delivery loop is what keeps the rule true for every caller
        (#6011 does not have to remember).

        Group membership is read through ``sudo()``: the audience is a property
        of the installation's configuration, and the notice is rendered by a
        cron whose own user is not in the group.

        ``user_ids``, not ``users``: Odoo 19 renamed the group's user relation
        (``res.groups.users`` does not exist any more), and reading the old
        name raised ``AttributeError`` for every caller — which is what the
        whole notice suite hit the moment OTI-6065 let the module install at
        all. Used here rather than ``all_user_ids`` because the audience is
        "explicitly an administrator", and the group already implies the user
        group; nobody becomes an audience by implication.
        """
        group = self.env.ref(
            "turnstone_integration.group_turnstone_manager",
            raise_if_not_found=False,
        )
        if not group:
            _logger.warning(
                "The Turnstone administrator group is missing; the approval "
                "notice has no audience."
            )
            return self.env["res.users"], self.env["res.users"]

        configured = self._notice_automation_user()
        recipients = self.env["res.users"]
        skipped = self.env["res.users"]
        for member in group.sudo().user_ids.filtered("active"):
            if configured and member == configured:
                # Not a person: no notification, no email, no "why did I get
                # this" from a machine identity.
                continue
            if not (member.email or "").strip():
                skipped |= member
                _logger.warning(
                    "Turnstone approval notice: %s (user %s) administers "
                    "Turnstone but has no email address, so the email half of "
                    "the notice cannot reach them. The Odoo notification is "
                    "unaffected.",
                    member.display_name,
                    member.id,
                )
                continue
            recipients |= member
        return recipients, skipped

    @api.model
    def _notice_part(self, field, values):
        """One field of the shipped template, rendered with the notice values.

        The template is the body (and subject) an administrator can edit; this
        renders *that* rather than a second copy of the wording in Python, so an
        edit in Settings › Technical › Email Templates actually reaches the mail.

        A template that cannot render — deleted, or broken by an edit — logs and
        falls back to a plain body built from the same values. That is a load-
        bearing choice: the notice exists because nothing told anybody an
        automation was stuck, and a template error must not put that silence
        back. The fallback still says everything the template said, and the
        warning names the template so the breakage is findable.
        """
        template = self.env.ref(NOTICE_TEMPLATE, raise_if_not_found=False)
        source = template[field] if template else ""
        if source:
            try:
                node = html.fragment_fromstring(str(source), create_parent="div")
                rendered = self.env["ir.qweb"]._render(node, dict(values))
                # `fragment_fromstring` wrapped the fragment in a ``<div>``;
                # strip it back off exactly as `mail.render.mixin` does.
                text = str(rendered)
                if text.startswith("<div>") and text.endswith("</div>"):
                    text = text[5:-6]
                return text
            except Exception:  # noqa: BLE001 - a broken template must not
                # silence the notice; see the docstring.
                _logger.warning(
                    "Approval notice: %s could not render %s; using the plain "
                    "body.",
                    NOTICE_TEMPLATE,
                    field,
                    exc_info=True,
                )
        return self._notice_fallback_part(field, values)

    @staticmethod
    def _notice_fallback_part(field, values):
        """The plain wording used when the shipped template cannot render.

        Escaped deliberately: `preview` is a tool call's arguments, i.e. content
        the agent read, and this string ends up in an email.
        """
        if field == "subject":
            return _("Turnstone approval waiting: %(tool)s") % {
                "tool": values["tool"]
            }
        rows = [
            (_("Automation"), values["automation"]),
            (_("Run"), values["run"]),
            (_("Tool"), values["tool"]),
            (_("Session"), values["session_name"]),
            (_("Waiting since"), values["waiting_since_text"]),
        ]
        facts = "".join(
            "<li><strong>%s:</strong> %s</li>" % (escape(label), escape(value))
            for label, value in rows
            if value
        )
        return (
            "<p><strong>%s</strong></p>"
            "<ul>%s</ul>"
            "<div style=\"page-break-after: always;\"></div>"
            "<p><strong>%s</strong></p><pre style=\"white-space: pre-wrap;\">%s</pre>"
        ) % (
            escape(values["statement"]),
            facts,
            escape(_("The call, as Turnstone rendered it")),
            escape(values["preview"]),
        )

    # -- sending the notice, once per cycle (OTI-6011) ----------------------

    @api.model
    def notify_pending_approvals(self, sessions):
        """Announce every not-yet-announced pending cycle on `sessions`.

        **This is the delivery half, and it is called from the poll**, not from
        a timer of its own: an approval is first recorded when
        `turnstone.session.sync_from_server()` writes the payload, and
        `turnstone.automation.run._poll_launched_sessions()` is the code that
        drives that sync for a session nobody has open. A separate cron would
        be a second thing to configure and a second clock to be wrong, and it
        could announce a cycle the poll had not recorded yet.

        **Once per cycle, and the guard is the notice row.** `_rows_for()` is
        re-derived on every read from a payload the server re-sends unchanged,
        so "have we announced this" cannot be answered from the session. It is
        answered from `turnstone.approval.notice`, keyed on (session, cycle):
        a cycle that already has a row is skipped and sends nothing. That is
        what makes a re-sync — the same approval read again five minutes later
        — a no-op rather than a second mail.

        **A late-joining manager is not retro-notified.** The recipients are the
        group as it is when the cycle is first announced; that set is written
        onto the notice row, so who was told is a fact rather than a re-derived
        guess. A manager added tomorrow has no row for this cycle and, by the
        guard above, does not get one.

        **Nothing here may raise for a person.** A manager with no email address
        is logged and skipped for the email half (they still get the Odoo
        notification), and a single failed mail must not stop the notice for
        everybody else: the failure is logged and the loop continues, because a
        notice that reached nobody is the original defect.

        Returns the notice rows it created, so a caller (and a test) can see
        exactly what was sent without re-reading the database by hand.
        """
        if not sessions:
            return self.env["turnstone.approval.notice"]
        created = self.env["turnstone.approval.notice"]
        for session in sessions.sudo():
            for row in self._rows_for(session):
                created |= self._notify_one(row, session)
        return created

    @api.model
    def _notify_one(self, row, session):
        """Announce ONE pending cycle, or return an empty set if already done.

        The guard is checked and claimed in the same step, because the check and
        the claim are not atomic on their own: two pollers can both find no
        notice row and both send. ``_claim_session_for_poll()``'s advisory lock
        prevents most of it, but a direct call (a test, a retry, a future
        caller) need not hold it, so the guard does not lean on the lock.

        The first send and the row that guards it must therefore be decided
        together. Order:

        * **cheap pre-check** — an existing row for this cycle returns at once,
          WITHOUT rendering. That is the common case on every poll tick after
          the first, and `_notice_vals()` renders the whole mail body through
          `ir.qweb`, so skipping it is what keeps a re-sync cheap.
        * **claim with the insert** — the notice row is created *before* any
          mail goes out, inside a savepoint. The pre-check cannot see a row a
          concurrent transaction is inserting, so the unique constraint has the
          last word: the loser gets an `IntegrityError` and reads it as
          "already announced" rather than escaping the poll batch.
        * **then deliver** — a delivery failure is logged per manager and does
          not roll back the claim, because a cycle that was claimed but whose
          mail failed is visible on the notice row (an operator can see it and
          resend); re-firing it on every poll tick forever is worse.
        """
        cycle_id = row.get("cycle_id")
        if not cycle_id:
            # A cycle with no id cannot be guarded, and an unguarded notice
            # fires on every tick. `_rows_for()` already skips these; this is
            # the second reader saying the same thing rather than a new rule.
            return self.env["turnstone.approval.notice"]
        notice_model = self.env["turnstone.approval.notice"]
        already = notice_model.sudo().search([
            ("session_id", "=", session.id),
            ("cycle_id", "=", cycle_id),
        ], limit=1)
        if already:
            # The whole point of the ticket: this cycle was announced before,
            # so a re-sync sends nothing. Not a warning — it is the common case.
            # Empty rather than `already`, because the caller's return value is
            # "notices THIS call created": a later re-sync must not look like
            # a fresh send to whatever reads the result.
            return notice_model

        values = self._notice_vals(row)
        recipients = self.env["res.users"].sudo().browse(values["recipient_ids"])
        skipped = self.env["res.users"].sudo().browse(values["skipped_recipient_ids"])
        try:
            with self.env.cr.savepoint():
                notice = notice_model.sudo().create({
                    "session_id": session.id,
                    "cycle_id": cycle_id,
                    "tool_name": values.get("tool") or False,
                    "automation_run_id": row.get("automation_run_id") or False,
                    "notified_user_ids": [(6, 0, recipients.ids)],
                    "skipped_user_ids": [(6, 0, skipped.ids)],
                })
        except psycopg2_errors.UniqueViolation as exc:
            # The constraint is the statement "this cycle is already claimed".
            # Told apart by name so a violation from some other constraint in
            # the same insert is re-raised rather than read as a duplicate.
            if getattr(exc.diag, "constraint_name", None) != NOTICE_CYCLE_CONSTRAINT:
                raise
            # Not a warning: it is the common case on every poll tick after the
            # first, and the whole point of the guard. Nothing is returned,
            # because this call did not create the notice.
            return notice_model

        for manager in recipients:
            self._notify_manager(manager, values)
        for manager in skipped:
            # Odoo notification only: the address is missing, not the person.
            # `_notice_recipients()` has already logged the gap.
            self._notify_manager(manager, values, email=False)
        return notice

    @api.model
    def _notify_manager(self, manager, values, email=True):
        """One administrator's notification and (optionally) one email.

        Two separate deliveries, and the failure of one must not stop the other:
        the Odoo notification needs no address and no mail server, while the
        email needs both. So the bus send is attempted first and its failure is
        logged, then the mail — because a person who sees the toast and gets no
        mail is still told, and the reverse is true as well.

        ``email=False`` is the no-address case: the Odoo notification still
        goes, because a manager who cannot be emailed is exactly the person who
        most needs the in-app one.

        Nothing here is allowed to raise: this runs inside the poll cron, whose
        job is to read sessions, and an exception escaping here would take the
        whole batch down and leave the next session unpolled. Every failure is
        logged against the manager it happened to.
        """
        try:
            manager.sudo()._bus_send(
                "simple_notification", _notice_bus_message(values)
            )
        except Exception:  # noqa: BLE001 - see the docstring: the poll must survive.
            _logger.warning(
                "Turnstone approval notice: could not send the in-app "
                "notification to %s (user %s); the email is still attempted.",
                manager.display_name, manager.id, exc_info=True,
            )
        if not email:
            return
        try:
            self._notify_manager_by_email(manager, values)
        except Exception:  # noqa: BLE001 - one bad mailbox is not everybody's.
            _logger.warning(
                "Turnstone approval notice: could not send the email to %s "
                "(user %s); the other administrators are unaffected.",
                manager.display_name, manager.id, exc_info=True,
            )

    @api.model
    def _notify_manager_by_email(self, manager, values):
        """One `mail.mail` for one administrator, rendered by #6010's body.

        `mail.mail` rather than `mail.template.send_mail()`: the body is
        already rendered (`_notice_part()` renders the shipped template with the
        notice's values), and `send_mail()` would render it a second time with a
        different context — two renderings of one notice is how the mail and the
        toast come to say different things.

        The mail is created and `send()` called on it directly rather than
        `send_after_commit()`: this runs in a cron with no user waiting, the
        notice is the cron's whole product, and a mail left queued for a commit
        that a later exception rolls back would be a notice that never went.

        **`recipient_ids` is deliberately NOT set.** Odoo builds one outgoing
        message for `email_to` AND one per `recipient_ids` partner
        (`mail.mail._prepare_outgoing_list()`), so setting both to the same
        person sends them the notice twice from a single `mail.mail` row. A
        `mail.mail` count therefore cannot prove "one email per manager"; only
        `_prepare_outgoing_list()` can, which is what
        `test_one_mail_row_sends_one_message_not_two` measures.

        **The author is the sending identity, not the recipient.** Setting
        `author_id` to the manager's partner would address the notice *from* the
        person receiving it; `mail.message.default_get()` fills both `author_id`
        and `email_from` from `env.user` (the cron's `base.user_root`, whose
        partner carries the instance's operational address), which is who the
        mail is actually from.
        """
        body = values.get("body") or ""
        subject = values.get("subject") or _("Turnstone approval waiting")
        mail = self.env["mail.mail"].sudo().create({
            "subject": subject,
            "body_html": body,
            "email_to": manager.email,
            "auto_delete": True,
        })
        mail.send()
        return mail


class TurnstoneApprovalNotice(models.Model):
    """One pending cycle that has been announced: the once-per-cycle guard.

    WHY THIS IS STORED WHEN THE APPROVAL ROW IS NOT

    `turnstone.approval` derives its rows from the session's payload on every
    read (see that model's docstring), so it has nowhere to keep "we already
    told somebody about this cycle" — and the cycle's payload is re-sent
    unchanged by every sync, so nothing on the session distinguishes "first
    time I see this approval" from "the same approval, read again five minutes
    later". Without a record of its own the notification fires on every poll
    tick, which is not a smaller version of the bug — it is a mailbox full of
    the same notice every five minutes until somebody acts.

    So this is the one stored fact the delivery half owns: one row per
    (session, cycle) that has been announced, with the managers it was
    announced to. The guard is therefore on the CYCLE, not on the sync:
    re-syncing a session whose cycle is already here matches this row and
    sends nothing, however many times it is read.

    WHY THE MANAGER SET IS ON THE ROW

    Decision 005 §2 says every administrator is told. It does not say a person
    who joins the group tomorrow is owed yesterday's approvals — and a guard
    that only remembered "announced: yes" would have no way to answer "to
    whom", so a later re-sync could not tell a new manager from one already
    told. Recording the audience makes "who was told" a fact instead of an
    inference, and it is what lets a reviewer answer "was I supposed to get
    this?" without replaying the cron.

    A cycle that is resolved and then re-raised arrives with a NEW `cycle_id`
    (Turnstone's own id for one gate thread), so it is announced again — which
    is right: it is a new decision, not a repeat of the old one.
    """

    _name = "turnstone.approval.notice"
    _description = "Turnstone Approval Notice Sent"
    _order = "notified_at desc, id desc"

    session_id = fields.Many2one(
        SESSION, string="Session", required=True, ondelete="cascade",
        index=True, readonly=True,
        help="The chat whose cycle was announced. Cascades with the session: a "
             "session that is deleted takes its notices with it, because a "
             "notice for a session nobody can open is not a record of anything.",
    )
    cycle_id = fields.Char(
        required=True, index=True, readonly=True,
        help="Turnstone's id for the approval cycle that was announced — the "
             "same value `turnstone.approval` shows and the approve call echoes "
             "back, so a notice and a row name one thing the same way.",
    )
    tool_name = fields.Char(readonly=True)
    automation_run_id = fields.Many2one(
        "turnstone.automation.run", string="Run", readonly=True,
        ondelete="set null", index=True,
    )
    notified_at = fields.Datetime(
        required=True, readonly=True, default=fields.Datetime.now,
        help="When the notice was sent. A cycle announced once stays announced: "
             "this is the field that makes the second send a no-op.",
    )
    notified_user_ids = fields.Many2many(
        "res.users", "turnstone_approval_notice_user_rel",
        "notice_id", "user_id", string="Notified Managers", readonly=True,
        help="The `group_turnstone_manager` members this notice reached, by "
             "Odoo notification and — where they have an address — by email. "
             "Recorded rather than re-derived so a manager added to the group "
             "later is not retro-notified, and so the question 'who was told "
             "about this cycle' has an answer.",
    )
    skipped_user_ids = fields.Many2many(
        "res.users", "turnstone_approval_notice_skipped_rel",
        "notice_id", "user_id", string="Managers Without Email", readonly=True,
        help="Administrators who were owed the notice and have no email address. "
             "They still got the Odoo notification; the email half could not "
             "reach them, and that is logged when it happens rather than raised "
             "— one manager's missing address must not silence the notice for "
             "everybody else.",
    )

    _notice_cycle_uniq = models.Constraint(
        "unique(session_id, cycle_id)",
        "This approval cycle has already been announced.",
    )

