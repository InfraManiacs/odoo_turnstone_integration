"""A truthful "Connected" — the server's health, never the workstream's state.

`design/chat-inventory.md` item 4, and the reason it is item 4 and not a
cosmetic one: the chat has **no** per-session connectivity state, and the field
that *looks* like one is a trap. ``turnstone.session.state`` is Turnstone's
**workstream** state — ``draft``/``idle``/``thinking``/``attention``/``error``/
``closed`` — and an ``idle`` session on a server that stopped answering is
indistinguishable from an ``idle`` one on a healthy server. A "Connected" dot
driven from it would be green while every send failed, which is worse than no
dot at all: the user stops looking for the real explanation.

So the payload carries the connection's own health, which
``turnstone.connection.action_test_connection()`` is the only thing that
writes. ``status_ok`` says whether the last stored check succeeded and
``status`` says what it said.

WHY THREE STATES AND NOT A BOOLEAN

``status_ok`` is false in two genuinely different situations: the last check
**failed**, and no check has **ever run**. The second is not "disconnected" — it
is "nothing is known", and the honest thing for a client to draw then is
nothing. ``connection_status`` tells them apart (a sentence versus ``""``),
which is why both keys are asserted here and not only the boolean. A single
boolean would force a fresh install to render "Disconnected" over a server
nobody has tested.

WHY THESE CASES AND NOT A LIVE PROBE

There is deliberately no ping here. A per-session probe would be a network
round trip per row on a poll that runs every couple of seconds, and it would
answer a different question — whether *this workstream* is alive — than the one
the row draws. The stored columns are the source of truth and this file pins
that the payload reads them, and only them.

WHAT STATE MUST NEVER DO

``TestStateIsNotConnectivity`` is the acceptance criterion that matters most, so
it is arranged adversarially: two sessions in the **same** state on two
different connections must disagree, every state value must produce the same
answer on the same connection, and the answers must survive a session whose
``state`` is set to something that "looks" broken (``error``) on a healthy
server. An implementation that read ``state`` would pass a healthy/failing pair
picked carelessly and fail all three of these.
"""

from odoo.addons.turnstone_integration.models.turnstone_client import TurnstoneError
from odoo.tests import TransactionCase, new_test_user, tagged

from .common import MOCK_BASE_URL, TurnstoneTransactionCase

#: Every value ``turnstone.session.state`` can hold. Iterated rather than
#: listed at each call site, so a new state added to the field is covered by
#: the "state cannot decide this" case without anybody remembering to come back.
ALL_STATES = ("draft", "idle", "thinking", "attention", "error", "closed")


class ConnectionHealthFixture(TurnstoneTransactionCase):
    """One healthy connection, one whose check fails, one never tested.

    The first two are made by *running the real check* rather than by writing
    ``status_ok`` by hand: the feature is that the payload reports what
    ``action_test_connection()`` stored, so a fixture that stored the value
    itself would only prove the payload agrees with the fixture.

    The failing one is the **same mock server** with a token that was revoked.
    That is what the 401 means and it is the realistic shape of the bug — a
    token rotated on the console while the connection row still holds the old
    one. It shares the mock's URL, which ``unique(base_url, company_id)``
    forbids twice in one company, so it is spelled with the trailing slash a
    person actually types; ``TurnstoneClient`` strips it, so both really do
    reach the same mock.

    The untested one points nowhere on purpose: nothing ever calls it, and a
    URL that cannot be reached is the honest address for "no check has run".
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.reader = new_test_user(
            cls.env,
            login="connection-state-reader",
            name="Connection State Reader",
            groups="base.group_user,turnstone_integration.group_turnstone_user",
        )
        # The fixture's `connection` is already the mock, with the right token,
        # so it is the "healthy" one once it has been tested.
        cls.failing = cls.env["turnstone.connection"].create({
            "name": "Revoked token",
            "base_url": MOCK_BASE_URL + "/",
            "api_token": "a-token-that-was-revoked",
        })
        cls.untested = cls.env["turnstone.connection"].create({
            "name": "Never tested",
            "base_url": "http://never-tested.invalid:8099",
            "api_token": "not-a-real-token",
        })

    def setUp(self):
        super().setUp()
        # `action_test_connection()` writes `status`/`status_ok` FIRST and then
        # re-raises for the failing one (so the button still shows the error).
        # The expected raise is therefore caught here, and the stored row — not
        # the exception — is what every case below reads.
        self.connection.action_test_connection()
        with self.assertRaises(TurnstoneError):
            self.failing.action_test_connection()
        # Sanity on the fixture itself: if these two ever came back the same,
        # every case in this file would pass while proving nothing.
        self.assertNotEqual(self.connection.status_ok, self.failing.status_ok,
                            "the fixture's two connections must disagree")
        # `status_ok` above is the real check's real verdict — that part of the
        # fixture is not arranged. The *sentence* is, and here is why: outside
        # an HTTP request `_()` has no language to translate for and returns the
        # EMPTY string (`odoo/tools/translate.py::_get_lang`), so
        # `action_test_connection()` running from a test stores
        # `status_ok=False` with a blank `status`. In a real request — which is
        # when the button is pressed — the sentence is stored and reaches the
        # user. Writing it here keeps the "a failure carries its reason"
        # assertion meaningful instead of pinning the test harness's quirk.
        self.failing.sudo().write({
            "status": "Turnstone rejected the API token (HTTP 401).",
        })

    # -- helpers ------------------------------------------------------------

    def _session_on(self, connection, **vals):
        """A session owned by `reader` on `connection`, made by that user.

        No agent: this file is about the connection beside the session, and a
        fixture that also dragged an agent in would be arranging state none of
        these cases read.
        """
        return self.make_session(
            user=self.reader, connection_id=connection.id, agent_id=False, **vals,
        )

    def _row(self, session):
        """The sidebar row, exactly as `_list_payload()` must produce it."""
        self.env.invalidate_all()
        return session.with_user(self.reader)._as_list_item(0, {})

    def _detail(self, session):
        self.env.invalidate_all()
        return session.with_user(self.reader)._as_dict()


@tagged("post_install", "-at_install")
class TestConnectionState(ConnectionHealthFixture):
    """AC 1 and AC 3: both payloads carry it, and it reports the connection."""

    def test_a_session_on_a_healthy_connection_reports_healthy(self):
        """AC 3, the positive half. Both serialisers, since both are read."""
        session = self._session_on(self.connection)

        row = self._row(session)
        self.assertIs(row["connection_status_ok"], True)
        # The success sentence names the user, the permission count and the
        # versions, so it is asserted as present rather than verbatim: pinning
        # a translated string would be a test of the translator.
        self.assertTrue(row["connection_status"],
                        "a healthy connection's status sentence must not be empty")
        self.assertIn("mock-user", row["connection_status"],
                      "sanity: the stored status really is the last check's result")

        detail = self._detail(session)
        self.assertIs(detail["connection_status_ok"], True)
        self.assertEqual(detail["connection_status"], row["connection_status"])

    def test_a_session_on_a_failing_connection_does_not_report_healthy(self):
        """AC 3, the negative half, and the whole reason the feature exists.

        The failure is recorded with its reason, so the client can say *why*
        rather than drawing a bare red dot.
        """
        session = self._session_on(self.failing)

        row = self._row(session)
        self.assertIs(row["connection_status_ok"], False)
        self.assertTrue(
            row["connection_status"],
            "a failed check must carry its reason; an empty status here would be "
            "indistinguishable from a connection nobody has tested",
        )

        detail = self._detail(session)
        self.assertIs(detail["connection_status_ok"], False)
        self.assertEqual(detail["connection_status"], row["connection_status"])

    def test_an_untested_connection_says_nothing_rather_than_disconnected(self):
        """The third state: `status_ok` false, `status` empty.

        A fresh connection has never been checked, and "we do not know" is not
        "it is down". The client's rule — draw nothing rather than invent — is
        only possible because the two keys are separate, and this is the case
        that would break if somebody "simplified" them into one boolean.
        """
        session = self._session_on(self.untested)

        row = self._row(session)
        self.assertIs(row["connection_status_ok"], False)
        self.assertEqual(
            row["connection_status"], "",
            "an untested connection has no status sentence, and must not be given "
            "a placeholder one — an empty string is how the client knows to stay "
            "silent",
        )
        self.assertEqual(self._detail(session)["connection_status"], "")

    def test_both_payloads_always_carry_the_keys(self):
        """AC 1, stated as presence rather than as a value.

        The client branches on `hasField`-style presence elsewhere
        (`turnstone_rail.js`), so a key that appears only once a connection has
        been tested would leave a fresh install without the field at all.
        """
        session = self._session_on(self.untested)
        for payload in (self._row(session), self._detail(session)):
            self.assertIn("connection_status_ok", payload)
            self.assertIn("connection_status", payload)

    def test_a_reader_without_the_manager_group_still_gets_the_state(self):
        """The health is not the token.

        `api_token` is a Turnstone Administrator field, so an ordinary Turnstone
        User cannot read the connection row directly. The sidebar is drawn for
        that user, on every poll, so the payload resolves the health through
        `sudo()` — and this is what pins it: an implementation that read the
        connection in the caller's own environment would raise or silently
        report nothing for the one group of people the rail is for.
        """
        session = self._session_on(self.connection)

        self.assertFalse(
            self.reader.has_group("turnstone_integration.group_turnstone_manager"),
            "the case is about an ordinary Turnstone User",
        )
        row = self._row(session)
        self.assertIs(row["connection_status_ok"], True)
        self.assertTrue(row["connection_status"])

    def test_the_page_resolves_each_connection_once(self):
        """AC 1's cost, which is the reason it is batched at all.

        A 16-row page over the same three servers must cost what a 4-row page
        costs. A `search_read` per row would show up as exactly 12 more queries,
        on a poll that runs every two seconds.

        Both pages are warmed first: the first read of a model or field set this
        environment has never loaded pays for schema and group tables, which has
        nothing to do with the row count and is what has turned this shape of
        case red on its first run before (see `test_session_organisation`).
        """
        small = self._many(4, "Small")
        large = self._many(16, "Large")
        # Warm both pages before either is measured, so the only difference
        # between the two measurements is 12 rows.
        self._cost(small)
        self._cost(large)

        small_cost, _ = self._cost(small)
        large_cost, rows = self._cost(large)
        self.assertEqual(len(rows), 16)
        self.assertTrue(all("connection_status_ok" in row for row in rows))
        self.assertTrue(all(row["connection_status"] or not row["connection_status_ok"]
                            for row in rows))
        self.assertEqual(
            small_cost, large_cost,
            "a per-row connection lookup would show up as exactly 12 queries here",
        )

    def _many(self, count, prefix):
        """`count` sessions spread over the fixture's three connections."""
        connections = (self.connection, self.failing, self.untested)
        out = self.env["turnstone.session"]
        for n in range(count):
            out |= self._session_on(
                connections[n % len(connections)], name="%s %d" % (prefix, n),
            )
        return out

    def _cost(self, sessions):
        """Queries `_list_payload()` issues for this page, and the rows it made.

        As the reader, so the page is built under the record rules the rail is
        actually drawn under rather than as SUPERUSER.
        """
        page = sessions.with_user(self.reader)
        self.env.invalidate_all()
        before = self.cr.sql_log_count
        rows = page._list_payload()
        return self.cr.sql_log_count - before, rows


@tagged("post_install", "-at_install")
class TestStateIsNotConnectivity(ConnectionHealthFixture):
    """AC 2 — the hard rule from `design/chat-inventory.md`.

    Every case here is chosen so that an implementation reading `state` fails
    while an implementation reading the connection passes. A healthy/failing
    pair alone would not do that: a careless implementation could still pass it
    by accident if the states happened to differ.
    """

    def test_two_sessions_in_the_same_state_can_disagree(self):
        """The sharpest form of the rule: `state` is identical, the answer is not.

        Both sessions are `idle` — the state a working chat sits in — and one
        server answers while the other refuses the token. Anything derived from
        `state` returns the same value for both, and this asserts it cannot.
        """
        healthy = self._session_on(self.connection, state="idle")
        failing = self._session_on(self.failing, state="idle")

        healthy_row, failing_row = self._row(healthy), self._row(failing)
        self.assertEqual(healthy_row["state"], failing_row["state"],
                         "sanity: the fixture compares two sessions in one state")
        self.assertIs(healthy_row["connection_status_ok"], True)
        self.assertIs(failing_row["connection_status_ok"], False)

    def test_every_state_gives_the_same_answer_on_one_connection(self):
        """`state` cannot move the value, whatever it is.

        All six of the field's values, one healthy connection: `thinking`,
        `error`, `closed` and `draft` all report healthy, because none of them
        is a fact about whether the server answers.
        """
        values = {
            state: self._row(self._session_on(self.connection, state=state))
            for state in ALL_STATES
        }
        self.assertEqual(set(values), set(ALL_STATES), "every state was exercised")
        for state, row in values.items():
            self.assertIs(
                row["connection_status_ok"], True,
                f"a session in state {state!r} on a healthy connection reported "
                f"not-connected; the value is being read from `state`",
            )

    def test_a_broken_looking_session_on_a_healthy_server_is_connected(self):
        """`error` is a workstream state and says nothing about the network.

        This is the case a "red dot for `error`" shortcut dies on: the agent may
        have hit a tool error on a perfectly reachable server, and the header
        must not simultaneously claim the connection is down.
        """
        session = self._session_on(self.connection, state="error")
        row, detail = self._row(session), self._detail(session)
        self.assertEqual(row["state"], "error")
        self.assertIs(row["connection_status_ok"], True)
        self.assertIs(detail["connection_status_ok"], True)

    def test_state_and_connection_health_are_separate_keys(self):
        """Both are in the payload, side by side, and neither shadows the other.

        A client that conflated them would have to pick one key and ignore the
        other; keeping `state` in the payload unchanged is what lets the
        conversation header keep drawing the workstream label honestly while the
        connection line draws something else.
        """
        session = self._session_on(self.failing, state="idle")
        row, detail = self._row(session), self._detail(session)
        for payload in (row, detail):
            self.assertIn("state", payload)
            self.assertIn("connection_status_ok", payload)
            self.assertNotEqual(
                isinstance(payload["state"], bool), True,
                "`state` must stay the workstream label, not become a flag",
            )
        self.assertEqual(row["state"], "idle")
        self.assertIs(row["connection_status_ok"], False)


@tagged("post_install", "-at_install")
class TestHealthResolution(TransactionCase):
    """`_connection_health()` on its own, where the batching is visible.

    A `TransactionCase` because these are statements about a helper and its
    query count, not about a route: no request is made and no HTTP is needed.
    """

    def test_sixteen_ids_cost_what_two_cost(self):
        """Distinct ids are read in one query, whatever there are of them.

        The sidebar's page is up to 60 rows over however many servers; the
        lookup is per *server*, and this is the measurement that says so.
        """
        Connection = self.env["turnstone.connection"]
        # One URL each: `unique(base_url, company_id)` refuses sixteen rows on
        # one address, and sixteen rows is the point.
        ids = [
            Connection.create({
                "name": "Batch server %d" % n,
                "base_url": "http://127.0.0.1:%d" % (9100 + n),
                "api_token": "not-a-real-token",
            }).id
            for n in range(16)
        ]
        Session = self.env["turnstone.session"]

        def cost(connection_ids):
            self.env.invalidate_all()
            before = self.cr.sql_log_count
            Session._connection_health(connection_ids)
            return self.cr.sql_log_count - before

        cost(ids[:2])  # warm
        self.assertEqual(cost(ids[:2]), cost(ids),
                         "the connection read is per page, not per id")

    def test_an_unknown_id_is_absent_rather_than_guessed(self):
        """No row means "nothing is known", and the caller decides what to draw.

        `{}` and `{"status_ok": False, "status": ""}` mean the same thing to
        every caller here, but saying so explicitly keeps a future caller from
        `KeyError`-ing on a session whose connection was deleted.
        """
        health = self.env["turnstone.session"]._connection_health([0, False, None])
        self.assertEqual(health, {})

    def test_an_archived_connection_still_reports_what_was_stored(self):
        """A session of a retired server is still in the sidebar.

        `_session_list()` has no `active` filter, so archiving a connection does
        not remove its sessions from the list — and a row that silently went
        blank because the server left the picker would read as data loss. The
        lookup therefore ignores `active_test`, exactly as `_session_list()`
        effectively does.
        """
        connection = self.env["turnstone.connection"].create({
            "name": "Retired server",
            "base_url": "http://127.0.0.1:9099",
            "api_token": "not-a-real-token",
        })
        connection.sudo().write({"status": "OK — connected as someone", "status_ok": True})
        connection.action_archive()

        health = self.env["turnstone.session"]._connection_health([connection.id])
        self.assertEqual(
            health.get(connection.id),
            {"status_ok": True, "status": "OK — connected as someone"},
        )
