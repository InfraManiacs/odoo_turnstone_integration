"""The "Turnstone has forgotten it" path: a new session seeded from the archive.

WHY THIS FILE EXISTS

`tests/test_session_continuation.py` (#5938) pins the SCHEMA and the two local
primitives. This file pins the half that actually gives a forgotten conversation
back: the ladder that decides what the new session is told, and the create that
tells it.

THE ONE API FACT EVERYTHING HERE FOLLOWS FROM

Turnstone accepts **one seed string** and has no message-list injection at all —
all 155 operations were enumerated and the only array-of-objects body property
anywhere is `notify_targets` (`decisions/002-rehydrate-strategy.md` §1.2, OTI-5913).
So "replay the transcript" is not an API feature; it is a COMPRESSION, and the
ticket is a costing exercise with a threshold rather than a plumbing exercise.
Two consequences this file asserts directly:

* The seed is ONE user turn, delivered as `initial_message` at CREATE. It is
  never a sequence of `/send` calls, and never routed through the interjection
  queue — which truncates at exactly 2,000 characters, silently, with HTTP 200
  (OTI-5828).
* The tier is decided by MEASUREMENT (`T_seed <= 0.40 * window`), not by a
  preference, so a transcript that fits is replayed verbatim and one that does
  not is briefed. §6 of the decision is explicit that the tiers are ordered so
  that guessing wrong costs money rather than fidelity.

WHAT EACH CLASS PROVES, AND WHY THAT CASE COULD FAIL IT

1. **The thresholds are the decision's.** 0.40, 3,000 and 1,500 are asserted as
   CONSTANTS, not as behaviour, because they are the owner's decision: a future
   "just bump the tail to 10,000" would otherwise pass every behavioural test
   here while silently spending three times what was approved.
2. **The estimator uses the measured ratios.** A tool-heavy transcript is costed
   at 2.5 characters per token (1.76 for log-shaped output) and prose at 4.03.
   Asserted as a NUMBER on a known transcript, because the failure mode is a
   seed that silently truncates and nothing else in the suite would notice.
3. **The ladder lands on the right rung.** Three transcripts against three
   windows, plus the boundary case (a transcript that exactly fills the budget
   replays).
4. **The seed is stored, and it is the seed that was SENT.** Compared with the
   bytes the mock received, not just with a stored copy of itself — a record of
   a seed nobody sent is the audit failure the field exists to prevent.
5. **The original and the archive are untouched.** Full-column snapshots,
   because "the original is the audit record" is a claim about all of it.
6. **An empty archive is reported, not seeded.** The method raises and creates
   no row and makes no request: a revive with nothing to say is a new empty
   conversation wearing an old conversation's name.

WHAT IS DELIBERATELY NOT HERE

* **`resume_ws`** — #5939's `_try_resume()`. This ticket is the tier BELOW it,
  and a revive is reached only because a resume was not possible.
* **A model-written briefing.** `_seed_briefing` composes a briefing from the
  archive without a model pass (see its docstring); a preparation pass is a
  separate, chunked, paid operation with its own window arithmetic (§7.4).
* **The UI.** What the user is told, and when — `design/resurrection-ux.md`,
  and the tickets after this one.
"""

import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import TurnstoneTransactionCase

SESSION = "turnstone.session"
TURN = "turnstone.turn"

#: Pinned workstream ids, so a fixture reads as the arrangement it is.
FORGOTTEN_WS = "ws-revive-forgotten"

#: Distinct login from every other suite, so sharing a database cannot hit a
#: unique-constraint surprise.
REVIVE_OWNER = "revive-owner"


def _turn(role, body, seq, **extra):
    """One archived turn, in `_read_transcript`'s shape."""
    return dict(
        {"seq": seq, "role": role, "body": body, "tool_names": "", "truncated": False},
        **extra
    )


def _chat(count, size=40):
    """`count` alternating turns of roughly `size` characters each.

    Distinct text per row on purpose: a fixture where every turn reads "ok" could
    not tell a faithful replay from a repeated one, and the replay tier's whole
    claim is that the transcript's own words survive.
    """
    turns = []
    for n in range(count):
        body = ("turn %d " % n) + ("x" * size)
        turns.append(_turn("user" if n % 2 == 0 else "assistant", body, n + 1))
    return turns


def _tool_heavy(tool_rows, size=2000):
    """Alternating user/tool turns: the profile replay cannot serve (§3.2).

    ``tool_rows`` counts the TOOL results, and each is costed at 2.5 characters
    per token — so `n` tool rows are roughly ``n * size / 2.5`` tokens. That is
    the number the ladder has to get right, and the one a flat chars/4 would
    under-count by 70%: the same fixture at 4.0 looks like it fits a 200k window
    when it does not.
    """
    turns = []
    for n in range(tool_rows):
        turns.append(_turn("user", "please run step %d" % n, 2 * n + 1))
        turns.append(_turn(
            "tool", '{"rows": [%s]}' % ("x" * size), 2 * n + 2,
            tool_names="pods_list",
        ))
    return turns


@tagged("post_install", "-at_install")
class _ReviveFixture(TurnstoneTransactionCase):
    """A closed conversation Odoo archived, ready to be forgotten."""

    def setUp(self):
        super().setUp()
        self.session = self.make_session(
            name="Invoice chase", ws_id=FORGOTTEN_WS, state="closed",
        )

    # -- arranging ----------------------------------------------------------

    def _archive(self, turns, session=None):
        """Plant archived turns. `sudo()` because nobody may write there.

        The same path the sync uses (§6 step 4) and the only path there is:
        `turnstone.turn` refuses `write()` and `unlink()` for everyone.
        """
        session = session or self.session
        Turn = self.env[TURN].sudo()
        for turn in turns:
            Turn.create({
                "session_id": session.id,
                "ws_id": session.ws_id or False,
                "session_name": session.name,
                "connection_id": self.connection.id,
                "observed_seq": turn["seq"],
                "role": turn["role"],
                "body": turn["body"],
                "tool_names": turn.get("tool_names") or False,
                "body_bytes": len(turn["body"].encode()),
                "body_truncated": turn.get("truncated") or False,
            })
        return turns

    def _snapshot(self, session):
        """Every column a careless revive could touch, as a comparable tuple."""
        session.invalidate_recordset()
        return (
            session.state, session.name, session.ws_id, session.ws_id,
            session.continuation_path, session.continued_from_id.id,
            session.remote_gone, session.sync_note or "",
            session.revive_seed or "", session.revive_tier or "",
            session.revive_provenance or "",
            session.token_count, session.context_ratio,
            str(session.last_activity), str(session.write_date),
        )

    def _archive_snapshot(self, session=None):
        session = session or self.session
        rows = self.env[TURN].sudo().search(
            [("session_id", "=", session.id)], order="observed_seq asc",
        )
        return [
            (row.observed_seq, row.role, row.body, row.tool_names,
             row.body_truncated, row.superseded_at, row.fingerprint)
            for row in rows
        ]

    def _create_requests(self):
        """The create calls the mock received, minus the test's own control plane."""
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/workstreams/new")
        ]


@tagged("post_install", "-at_install")
class TestReviveLadder(_ReviveFixture):
    """Which rung is chosen, what the seed says, and what is never touched."""

    # =====================================================================
    # 1. THE THRESHOLDS ARE THE DECISION'S
    # =====================================================================

    def test_the_ladder_uses_the_decisions_numbers(self):
        """AC 2: 40%, 3,000 and 1,500 — the owner's decision, not a preference.

        Asserted as constants rather than through behaviour on purpose. A future
        change that doubled the tail would pass every behavioural case in this
        file while spending what §4 costed for a different number; the only test
        that can catch it is one that reads the number.
        """
        self.assertEqual(self.env[SESSION].SEED_BUDGET_RATIO, 0.40,
                         "decisions/002 §3.2 budgets the seed at 40% of the window")
        self.assertEqual(self.env[SESSION].SEED_TAIL_TOKENS, 3000,
                         "decisions/002 §4 gives the verbatim tail Tt = 3,000")
        self.assertEqual(self.env[SESSION].SEED_BRIEFING_TOKENS, 1500,
                         "decisions/002 §4 gives the briefing S = 1,500")
        self.assertEqual(self.env[SESSION].SEED_FALLBACK_WINDOW, 32768,
                         "the assumed window must be the SMALLEST the spec declares, "
                         "so an unknown window degrades to a briefing rather than "
                         "to a replay that truncates")

    def test_the_estimator_uses_the_measured_ratios_not_a_flat_four(self):
        """AC 2: tool output is 2.5 chars/token, log output 1.76, prose 4.03.

        The assertion is a NUMBER, on a transcript whose size is known exactly.
        That is deliberate: the failure this catches is a seed that under-counts
        itself and therefore silently truncates at the model's window, and no
        behavioural assertion downstream would notice — the seed would still
        look like a seed.

        The gap is the finding: at a flat 4.0 the same tool transcript counts as
        ~2,700 tokens against the honest ~4,400, and a 40% budget it does not fit
        would be judged to fit.
        """
        Turn = self.env[TURN]
        one = [{
            "seq": 1, "role": "tool", "tool_names": "",
            "body": '{"rows": [%s]}' % ("y" * 2560), "truncated": False,
        }]
        # 2,572 characters + 16 of label overhead, at 2.5 chars/token.
        self.assertEqual(Turn._seed_tokens(one), 1036,
                         "a tool result must be costed at 2.5 chars/token "
                         "(2,588 / 2.5 = 1,035.2, rounded up)")
        log_shaped = [{
            "seq": 1, "role": "tool", "tool_names": "", "truncated": False,
            "body": "\n".join(
                "2026-12-02T11:00:%02dZ INFO 1234 handled 5678 in 9ms" % n
                for n in range(20)
            ),
        }]
        # 1,019 characters + 16, at 1.76 chars/token.
        self.assertEqual(Turn._seed_tokens(log_shaped), 589,
                         "log-shaped output is 1.76 chars/token — the worst "
                         "measured ratio, and the one a table of numbers costs")
        prose = [{
            "seq": 1, "role": "user", "tool_names": "", "truncated": False,
            "body": "a" * 2560,
        }]
        self.assertEqual(Turn._seed_tokens(prose), 640,
                         "a conversation turn is 4.03 chars/token "
                         "(2,576 / 4.03 = 639.2, rounded up)")
        self.assertGreater(
            Turn._seed_tokens(one), Turn._seed_tokens(log_shaped),
            "JSON rows (2.5) must cost MORE than log lines (1.76) of the same "
            "shape — the ratios are per-content, not one number for tool output",
        )
        self.assertGreater(
            Turn._seed_tokens(one), Turn._seed_tokens(prose),
            "the same bytes must cost MORE as tool output than as prose — this "
            "is the whole reason a flat divisor is banned: at chars/4 this "
            "tool result would count as 647 tokens instead of 1,036",
        )

    # =====================================================================
    # 2. THE LADDER LANDS ON THE RIGHT RUNG
    # =====================================================================

    def test_a_transcript_inside_the_budget_is_replayed_verbatim(self):
        """Tier 2: everything, in the conversation's own words.

        The assertion is on the WORDS, not on the tier alone: a replay that
        dropped or reordered a turn would still report `replay` and would be a
        lie about what the agent was told.
        """
        turns = self._archive(_chat(6))
        plan = self.session._plan_revive_seed(window=200_000)

        self.assertEqual(plan["tier"], "replay")
        for turn in turns:
            self.assertIn(turn["body"], plan["seed"],
                          "a replayed turn is missing from the seed")
        self.assertLessEqual(plan["seed_tokens"], plan["seed_budget_tokens"])

    def test_a_transcript_outside_the_budget_gets_a_briefing_and_a_tail(self):
        """Tier 3: the default, and the only tier bounded for any transcript size.

        A 200k window with a tool-heavy transcript is §3.2's finding made
        concrete: EVERY tool-using session fails to replay on a 200k window, so
        this is the ordinary case rather than the corner.
        """
        self._archive(_tool_heavy(60, size=4000))
        plan = self.session._plan_revive_seed(window=200_000)

        self.assertEqual(plan["tier"], "briefing_tail")
        self.assertGreater(plan["transcript_tokens"], plan["seed_budget_tokens"],
                           "the fixture must genuinely NOT fit, or this case is "
                           "asserting nothing about tier 3")
        self.assertLessEqual(plan["seed_tokens"], plan["seed_budget_tokens"])
        self.assertGreater(plan["turns_in_seed"], 0,
                           "tier 3 without a tail is tier 4 — the tail is the "
                           "half that keeps the live threads")
        self.assertLessEqual(plan["tail_tokens"], self.env[SESSION].SEED_TAIL_TOKENS)

    def test_the_boundary_is_inclusive(self):
        """A transcript that exactly fills the budget replays.

        `<=`, not `<`: §3.2's table reads a window that exactly fills the budget
        as fitting. Off by one here would send every borderline session down a
        lossier tier for no reason.
        """
        self._archive(_chat(4))
        ratio = self.env[SESSION].SEED_BUDGET_RATIO
        # The window is derived from the RENDERED seed, not from the raw turns:
        # the preamble and the per-turn labels cost too, and a "boundary" case
        # that forgot them would be testing arithmetic rather than the ladder.
        seed_tokens = self.session._plan_revive_seed(window=10_000_000)["seed_tokens"]
        self.assertGreater(seed_tokens, self.env[TURN]._seed_tokens(
            self.session._seed_turns(),
        ), "the rendered seed costs MORE than the raw turns; this case depends on it")

        at_budget = self.session._plan_revive_seed(window=seed_tokens / ratio)
        self.assertEqual(at_budget["tier"], "replay",
                         "a seed that exactly fills the budget fits it")
        below = self.session._plan_revive_seed(window=(seed_tokens / ratio) - 200)
        self.assertNotEqual(below["tier"], "replay",
                            "a seed over the budget must NOT be replayed — a "
                            "replay that did not fit is a sentence cut mid-word")

    def test_the_briefing_carries_the_spine_the_decision_names(self):
        """Tier 3's briefing is useful without a model pass, and says what it is.

        `decisions/002` §6 prefers a briefing "generated to a spine" over a free
        summary because a spine is CHECKABLE. What can be checked without a model
        is the conversation's shape and its endpoints, so that is what the
        briefing carries — and this case asserts each of them rather than that
        the string is non-empty.

        Asserted on `_seed_briefing` directly, because reaching it through the
        ladder would make the case fail for a window-sizing reason that has
        nothing to do with whether the spine is right. The tier-3 case above is
        what pins that the ladder actually reaches it.
        """
        turns = []
        for repeat in range(4):
            turns.extend([
                _turn("user", "Which invoices are overdue for Acme?", 5 * repeat + 1),
                _turn("assistant", "Three: INV/2026/0011, 0014 and 0021.",
                      5 * repeat + 2),
                _turn("tool", '{"rows": []}', 5 * repeat + 3,
                      tool_names="account_move_search"),
                _turn("user", "Send a reminder for the oldest one.",
                      5 * repeat + 4),
                _turn("assistant",
                      "Drafted a reminder to Acme for INV/2026/0011.",
                      5 * repeat + 5),
            ])
        self._archive(turns)

        briefing = self.session._seed_briefing(turns, 1500)

        self.assertIn("Which invoices are overdue for Acme?", briefing,
                      "the opening request is the strongest single signal a "
                      "briefing can carry")
        self.assertIn("Send a reminder for the oldest one.", briefing,
                      "the person's most RECENT message is what the work became")
        self.assertIn("account_move_search", briefing,
                      "the tools already used are how the new agent knows what "
                      "it has reached for")
        self.assertIn("20 saved turns", briefing,
                      "the conversation's shape is what makes the briefing "
                      "checkable rather than a plausible paragraph")
        self.assertIn("Drafted a reminder", briefing,
                      "the agent's own last word is where the live thread is")

    # =====================================================================
    # 3. THE SEED IS STORED, AND IT IS THE SEED THAT WAS SENT
    # =====================================================================

    def test_the_seed_that_was_sent_is_stored_on_the_new_session(self):
        """AC 1 and AC 3, together, because either alone can be satisfied falsely.

        Comparing the stored seed with what the MOCK received is the assertion
        that matters: a stored copy that matched only itself would pass while the
        agent was told something else, which is precisely the audit failure the
        field exists to prevent.
        """
        self._archive(_chat(6))
        new = self.session._revive_from_archive()

        self.assertTrue(new.revive_seed, "AC 3: the seed is stored on the new row")
        self.assertEqual(new.revive_tier, "replay")
        self.assertTrue(new.revive_provenance, "the seed's provenance is stored")
        sent = self.mock.state()["workstreams"]
        created = [row for row in sent if row["id"] == new.ws_id]
        self.assertEqual(len(created), 1, "AC 2: exactly one workstream was created")
        self.assertEqual(created[0]["messages"][0]["role"], "user")
        self.assertEqual(created[0]["messages"][0]["content"], new.revive_seed,
                         "the seed stored on the session is NOT the seed Turnstone "
                         "was given — the audit record and the act disagree")

    def test_the_transcript_is_one_message_and_not_a_replayed_list(self):
        """AC 2: the API cannot take a message list, so the seed is ONE turn.

        The mock stores what it was sent, so a naive "replay" that posted each
        archived turn as its own message would show up here as a long history —
        and would also be the failure `decisions/002` §1.2 rules out entirely.
        """
        self._archive(_chat(6))
        new = self.session._revive_from_archive()

        workstream = next(
            row for row in self.mock.state()["workstreams"] if row["id"] == new.ws_id
        )
        messages = workstream["messages"]
        self.assertEqual(
            [row["role"] for row in messages], ["user", "assistant"],
            "a create with initial_message is ONE user turn plus the server's "
            "reply — anything longer means the transcript was replayed as a list",
        )
        self.assertIn("turn 0", messages[0]["content"],
                      "the seed is the transcript compressed into that one turn")

    def test_the_seed_goes_in_at_create_and_never_through_send(self):
        """§7.1: the queued path truncates at 2,000 characters, silently.

        Asserted on the request log rather than on the outcome, because the
        outcome of the wrong route is a 200 with a stub — nothing downstream can
        see it. A single `/workstreams/new` with the seed, and no `/send` at all.
        """
        self._archive(_tool_heavy(30, size=4000))
        new = self.session._revive_from_archive()

        self.assertEqual(len(self._create_requests()), 1,
                         "a revive creates exactly one workstream")
        sends = [row for row in self.mock.request_log(limit=500)
                 if row["path"].endswith("/send")]
        self.assertEqual(sends, [],
                         "the seed must not be sent through /send: the queued "
                         "path truncates at exactly 2,000 characters with a 200")
        self.assertGreater(len(new.revive_seed), 2000,
                           "the fixture must be large enough that truncation "
                           "would be visible if it happened")

    # =====================================================================
    # 4. THE ORIGINAL AND THE ARCHIVE ARE UNTOUCHED
    # =====================================================================

    def test_the_original_session_is_never_mutated(self):
        """AC 4, asserted over the WHOLE row rather than the likely columns.

        The original is the audit record of a conversation that happened, so "we
        did not touch it" is a claim about all of it — including the columns a
        revive would be tempted to stamp ("this was revived") and the volatile
        ones a careless copy would carry over.
        """
        self._archive(_chat(6))
        before = self._snapshot(self.session)

        self.session._revive_from_archive()

        self.assertEqual(self._snapshot(self.session), before,
                         "a revive must not write a single column of the original")

    def test_the_archive_is_never_mutated(self):
        """AC 4, the other half: `turnstone.turn` is what the seed is built FROM.

        A revive that reordered, superseded or re-stamped a turn would corrupt
        the only durable copy of the conversation at the exact moment it is being
        relied on — and the archive refuses `write()` for everyone, so the only
        way to catch a violation is at the boundary.
        """
        self._archive(_tool_heavy(10))
        before = self._archive_snapshot()

        self.session._revive_from_archive()

        self.assertEqual(self._archive_snapshot(), before,
                         "a revive read the archive and changed it")

    # =====================================================================
    # 5. AN EMPTY ARCHIVE IS REPORTED, NOT SEEDED
    # =====================================================================

    def test_an_empty_archive_is_reported_and_creates_nothing(self):
        """AC 4: the gap is named, and no row and no request is made.

        A revive with nothing to say is not a degraded revive — it is a new empty
        conversation wearing an old conversation's name, which is the silent loss
        this whole epic exists to prevent. So the method refuses, and it refuses
        BEFORE creating anything, so a caller cannot end up with a row it has to
        clean up.
        """
        sessions_before = self.env[SESSION].search_count([])

        with self.assertRaises(UserError) as caught:
            self.session._revive_from_archive()

        message = str(caught.exception)
        self.assertIn("no saved transcript", message,
                      "the error must say what is missing, not just that "
                      "something failed")
        self.assertIn("Invoice chase", message,
                      "the error must name the conversation a person has to go "
                      "and look at")
        self.assertEqual(self.env[SESSION].search_count([]), sessions_before,
                         "nothing may be created when there is nothing to seed")
        self.assertEqual(self._create_requests(), [],
                         "nor may a workstream be created")

    def test_a_superseded_only_archive_counts_as_empty(self):
        """A rewound conversation's turns are history, not the conversation.

        `_read_transcript` applies the VIEW's semantics to the archive, so an
        archive whose every turn was superseded has no live transcript to seed
        from — and seeding it anyway would tell a new agent that things were said
        which the conversation had already withdrawn.
        """
        self._archive(_chat(2))
        # Supersession is the ONE sanctioned mutation and it has its own method;
        # called the way the writer calls it, over the session's rows.
        self.env[TURN].sudo()._supersede_after(self.session, None, "rewind")

        with self.assertRaises(UserError):
            self.session._revive_from_archive()


@tagged("post_install", "-at_install")
class TestWindowMeasurement(_ReviveFixture):
    """How "fits" is decided — measured where it can be, declared where it cannot.

    `decisions/002` §0 item 6: "Fits is computable, not a guess.
    `SavedWorkstreamInfo` carries both `context_tokens` and `context_ratio`, so
    `window ≈ context_tokens / context_ratio` — measure it, never hardcode it."
    Odoo already mirrors both, and this class is what keeps the measurement
    honest: a window that fell back to a constant would make every transcript fit
    the same budget, which is the guess the decision rules out.
    """

    def test_the_window_is_measured_from_the_mirrored_counters(self):
        """`tokens / ratio`, and the provenance says it was measured."""
        self._archive(_chat(2))
        self.session.write({"token_count": 20_000, "context_ratio": 0.1})

        window, source = self.session._measured_window()

        self.assertEqual(window, 200_000)
        self.assertEqual(source, "measured")

    def test_an_unmeasured_session_falls_back_to_the_smallest_declared_window(self):
        """A ratio of 0.0 is "nothing measured", not "a tiny window".

        `tokens / 0.0` is an infinity, and an infinity makes EVERY transcript
        fit — the failure would be a replay that silently truncated, with nothing
        in the record saying why.
        """
        self._archive(_chat(2))
        self.session.write({"token_count": 0, "context_ratio": 0.0})

        window, source = self.session._measured_window()

        self.assertEqual(source, "assumed")
        self.assertEqual(window, float(self.env[SESSION].SEED_FALLBACK_WINDOW))

    def test_the_provenance_records_what_the_tier_was_judged_against(self):
        """§7.5: without provenance a briefing is an unfalsifiable claim.

        The stored record has to answer "how was this decided" a month later,
        when the window is a different model's and the reproduction is nobody's
        memory. So every number the decision used is in it, by name.
        """
        self._archive(_tool_heavy(10))
        new = self.session._revive_from_archive()

        provenance = json.loads(new.revive_provenance)
        for key in ("window_tokens", "window_source", "budget_ratio",
                    "seed_budget_tokens", "transcript_tokens", "archived_turns",
                    "seed_tokens", "turns_in_seed", "from_session_id"):
            self.assertIn(key, provenance, "%s is missing from the provenance" % key)
        self.assertEqual(provenance["from_session_id"], self.session.id)
        self.assertEqual(provenance["budget_ratio"], 0.40)
        self.assertEqual(
            provenance["seed_budget_tokens"],
            int(0.40 * provenance["window_tokens"]),
            "the stored budget must be the stored window times the stored ratio",
        )

    def test_the_seed_never_exceeds_the_measured_budget(self):
        """Whatever tier is reached, the seed respects the 40% ceiling.

        The invariant the whole ladder rests on: a seed over the budget does not
        fail, it truncates at the model's window, and the truncation is silent.
        Checked across four window sizes because tier 4 only appears on the
        smallest one.
        """
        self._archive(_tool_heavy(60, size=4000))
        for window in (4_000, 32_768, 200_000, 1_000_000):
            with self.subTest(window=window):
                plan = self.session._plan_revive_seed(window=window)
                self.assertLessEqual(
                    plan["seed_tokens"], plan["seed_budget_tokens"],
                    "the seed for a %s-token window is over its own budget "
                    "(tier %s)" % (window, plan["tier"]),
                )
                self.assertTrue(plan["seed"], "a seed must never be empty")


@tagged("post_install", "-at_install")
class TestSeedIsUnprivileged(_ReviveFixture):
    """The seed is a user turn, and it must not read like platform context.

    `discoveries/turnstone-per-turn-context.md` Q5 measured this on a live 1.8.3
    server: Turnstone's genuinely-elevated context is a separate `system` row
    with a structured marker, and an agent refuses a platform-shaped block in
    message CONTENT — correctly, and by design. So a seed shaped like platform
    context would be the worst possible choice: it trains the agent to trust
    header-shaped text in user content, which is the injection primitive itself.
    That makes this a security case rather than a style one.
    """

    def test_the_seed_declares_itself_user_supplied_and_unverified(self):
        self._archive(_chat(4))
        plan = self.session._plan_revive_seed(window=200_000)
        seed = plan["seed"].lower()

        self.assertIn("user-supplied", seed,
                      "the agent's defence is that message content is untrusted; "
                      "a seed that agrees with that is corroborated rather than "
                      "fought")
        self.assertIn("not platform", seed)

    def test_the_seed_borrows_no_protocol_shaped_delimiters(self):
        """No `=== … ===`, no `[start …]`, no JSON envelope at the head.

        These are exactly the shapes the agent already associates with platform
        and operator channels, so borrowing one is what makes the seed look
        authoritative. The transcript inside may legitimately contain any of
        them — it is verbatim — so the check is on the PREAMBLE.
        """
        self._archive(_chat(4))
        plan = self.session._plan_revive_seed(window=200_000)
        preamble = plan["seed"].split("\n\nThe conversation so far:")[0]

        for shape in ("=== ", "===", "[start", "[system]", "{\"", "<system"):
            self.assertNotIn(shape, preamble,
                             "the seed's preamble borrows %r, a protocol-shaped "
                             "delimiter the agent associates with platform text"
                             % shape)

    def test_the_seed_names_which_tier_the_agent_got(self):
        """An agent that believes it has the whole transcript over-claims.

        The tier note is the difference between "you said X earlier" backed by a
        replay and the same sentence backed by a briefing. §6 requires the
        compression to be reported rather than hidden, and this is where it is
        reported TO THE AGENT (the user-facing note is the design's, and it reads
        the same fact from `revive_tier`).
        """
        self._archive(_tool_heavy(60, size=4000))
        plan = self.session._plan_revive_seed(window=200_000)

        self.assertEqual(plan["tier"], "briefing_tail")
        self.assertIn("briefing", plan["seed"].lower(),
                      "the seed must say it is a briefing, not the transcript")


@tagged("post_install", "-at_install")
class TestCreateResponse(_ReviveFixture):
    """`initial_message_status` means the session came back empty — §7.2.

    The decision names this as one of the three caps that bite: a create can
    SUCCEED with the seed undelivered, reporting `queue_full` or `refused_closed`
    and omitting the key when it worked. Treating that as success is the
    difference between "the session came back" and "the session came back empty
    and said nothing".
    """

    def _fail_with(self, status):
        """Patch the connection's client so a create reports `status`.

        The real client still makes the request, so the workstream really is
        created and the response really does carry a `ws_id` — the status is
        added to a genuine success. That is the shape §7.2 warns about: two
        halves of one response disagreeing, and only one of them visible.
        """
        original = type(self.connection)._client
        connection = self.connection

        class Client:
            def __init__(inner, *args, **kwargs):
                inner._real = original(connection, *args, **kwargs)

            def create_session(inner, **kwargs):
                return dict(inner._real.create_session(**kwargs),
                            initial_message_status=status)

            def __getattr__(inner, name):
                return getattr(inner._real, name)

        return patch.object(
            type(self.connection), "_client",
            lambda conn, timeout=None: Client(timeout=timeout),
        )

    def test_an_undelivered_seed_is_a_failure_not_a_session(self):
        """`queue_full` on a create that carries an id must raise.

        Both halves of the response are present and the workstream really does
        exist on the mock — so this is the shape that used to read as success.
        """
        self._archive(_chat(4))
        with self._fail_with("queue_full"):
            with self.assertRaises(UserError) as caught:
                self.session._revive_from_archive()

        self.assertIn("queue_full", str(caught.exception),
                      "the error must name the status the server gave, or the "
                      "next person has nothing to look for")

    def test_a_delivered_seed_carries_no_status_and_succeeds(self):
        """The control: no `initial_message_status` means it arrived.

        Paired with the case above, which is what makes this non-vacuous — an
        implementation that raised on every create would fail here.
        """
        self._archive(_chat(4))
        new = self.session._revive_from_archive()

        self.assertTrue(new.ws_id)
        self.assertEqual(new.state, "thinking",
                         "a seed is a first turn, so the session is working")
