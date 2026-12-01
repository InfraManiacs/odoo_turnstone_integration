"""THE DURABILITY GUARANTEE: Odoo still holds a conversation after Turnstone has
forgotten it.

This is the test the whole "durable conversation archive" epic exists for. Every
other test in this addon proves that a mirror *follows* the server. This one
proves the thing that makes a mirror insufficient: **when the server forgets a
conversation, the conversation is still in Odoo.**

WHY IT IS RED TODAY, AND WHY THAT IS THE POINT

`sync_from_server()` replaces the mirrored transcript with whatever the last
response said (OTI-5744 — correct for a mutable source), and a 404 is the one
answer allowed to clear it (`_record_remote_gone`). So today, the moment a
workstream is reaped, Odoo deletes its only copy of the conversation. The
promise this file asserts is not kept by the code that exists now.

`TestDurability` therefore FAILS on purpose. It asserts the behaviour
`decisions/001-durable-transcript-architecture.md` (OTI-5907) intends, not the
behaviour that is there, because a test that asserts "the transcript was
cleared" would pass today and be worthless — it would certify the data loss.
It turns green when OTI-5907's `turnstone.turn` archive is implemented, with no
edit to this file.

To run just the rest of the suite while that gap is open:

    scripts/test-odoo.sh /turnstone_integration,-/turnstone_integration:TestDurability

WHAT "STILL HOLDS" MEANS HERE, AND WHY IT IS NOT "THE CHAT STILL SHOWS IT"

The manager's brief said "assert it does NOT blank the transcript" and "the chat
view still displays the turns". Taken literally those contradict the approved
design, so this file asserts the design and says why:

* Decision 001 keeps the 404 clearing the **current view** (`turnstone.message`)
  deliberately. The view is disposable by construction — it is what the chat
  renders, and it must stay safe to replace.
* The conversation lives in the **observed history** (`turnstone.turn`), which
  the 404 must never touch. Decision 001 §4 is explicit that the archive is
  never read by the chat render path, and that "an empty view with a full
  archive is the correct state for a workstream Turnstone has forgotten".

So the durability promise is a *data* promise: the turns are still in Odoo and
readable with the server gone. **Displaying** them in the chat is story 720
(OTI-5909) and is a different ticket. This file asserts:

1. `sync_from_server()` on a forgotten workstream does not raise, and every
   turn is still held afterwards — the archive is complete (fails today);
2. the emptiness of the view always carries a reason (`remote_gone` +
   `sync_note`), because a *silent* blank is the failure this whole epic is
   about (passes today — it is a permanent guard);
3. the history is readable with **no network at all**, which is what "Odoo does
   not depend on Turnstone for history it already holds" means operationally
   (fails today);
4. sending a new message fails honestly — a user-facing error that says the
   conversation is gone, no silent no-op, no empty thread, and no false
   "working" state (passes today — the trigger for resurrection, OTI-5909).

THE MOCK'S RETENTION IS SWITCHED ON, NOT ASSUMED

OTI-5908's retention is OFF by default, so a test that forgets to turn it on
would pass against a mock that never forgets and prove nothing. Every case here
enables the policy at runtime and then asserts the mock really did forget the
workstream (tombstone log) rather than that it never existed. `reset()` in
`setUp` restores the startup policy, so nothing leaks into another suite.
"""

from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import MOCK_BASE_URL, MockTurnstone, TurnstoneTransactionCase

#: The workstream every case in this file kills. Named, not generated, so a
#: failing run's tombstone log is readable without cross-referencing.
WS_ID = "ws-durable-1"

#: The model Decision 001 §2 introduces. Absent today; that absence IS the gap.
ARCHIVE_MODEL = "turnstone.turn"

#: How many turns the seeded conversation has. Even, so it ends on an assistant
#: reply: a transcript that stops mid-turn would make "all messages are still
#: there" ambiguous.
TURNS = 6


def _transcript(start, count):
    """`count` distinct turns from `start`, alternating user/assistant.

    Distinct text per row on purpose. The sync guards compare stored rows with
    the page just received, so a fixture where every assistant turn reads "ok"
    could not tell a surviving transcript from a re-rendered one.
    """
    return [
        {"role": "user" if n % 2 == 0 else "assistant", "content": "turn %d" % n}
        for n in range(start, start + count)
    ]


@tagged("post_install", "-at_install")
class TestDurability(TurnstoneTransactionCase):
    """The conversation survives the server forgetting it.

    **THIS CLASS IS RED TODAY, ON PURPOSE.** See the module docstring: it
    asserts `decisions/001-durable-transcript-architecture.md`, which OTI-5907
    has designed and not implemented. Do not "fix" a failure here by asserting
    that the transcript was cleared — that would certify the data loss this
    ticket exists to prevent.
    """

    # -- arranging a forgotten workstream ----------------------------------

    def _seed_and_sync(self, user=None):
        """A conversation Odoo has fully mirrored, ready to be forgotten.

        Planted on the mock **before** anything opens the session, so the first
        sync is the real thing: a detail response over HTTP, through
        `TurnstoneClient`, into `_replace_transcript`.
        """
        self.mock.seed_transcript(WS_ID, _transcript(0, TURNS))
        session = self.make_session(user=user, name="Durable chat", ws_id=WS_ID)
        session.sync_from_server()
        return session

    def _forget_it(self, session):
        """Turn retention ON, then expire this workstream, and prove it went.

        Two steps, both deliberate:

        * `POST /v1/api/admin/mock/retention` switches the *policy* on, so this
          case is not quietly relying on a mock that never forgets (OTI-5908's
          default). Without it the test could pass against a server that keeps
          everything and prove nothing about expiry.
        * `POST /v1/api/admin/mock/expire/{ws_id}` then forgets *this* one now.
          A count/age policy cannot express "kill this conversation
          mid-conversation", and waiting for a TTL would be a flaky test.

        The tombstone is then read back and asserted on, because a 404 alone
        cannot distinguish "the server forgot it" from "it never existed" — and
        if the seed silently failed, every assertion below would be about a
        workstream that was never there.
        """
        self.mock.set_retention(max_workstreams=1)
        self.assertTrue(
            self.mock.retention()["current"]["enabled"],
            "retention did not turn on; this case would be asserting against a "
            "mock that never forgets",
        )
        self.mock.expire_workstream(WS_ID, reason="OTI-5910 durability")

        forgotten = self.mock.retention()["expired"]
        self.assertIn(
            WS_ID, [row.get("ws_id") for row in forgotten],
            "the mock has no tombstone for %s, so it did not forget it — every "
            "assertion below would be about a workstream that never existed. "
            "Tombstones: %r" % (WS_ID, forgotten),
        )
        self.assertNotIn(
            WS_ID, self.mock.workstream_ids(),
            "%s is still on the mock; the 404 this case needs has not happened"
            % WS_ID,
        )

    # -- reading Odoo's durable copy ---------------------------------------

    def _archived_bodies(self, session):
        """The conversation Odoo holds after the server forgot it.

        Read from `turnstone.turn` (Decision 001 §2), which is the record whose
        whole purpose is to outlive the workstream. Its absence is reported as
        the gap it is rather than as a confusing AttributeError: an archive that
        does not exist cannot keep a promise.

        Ordered by `id` rather than the design's `observed_seq`: `id` exists on
        every model, and on an append-only table it is monotone, so this helper
        does not fail for the wrong reason if a field is named differently than
        the design proposes.
        """
        if ARCHIVE_MODEL not in self.env:
            self.fail(
                "Odoo holds no durable copy of this conversation: the model "
                "`%s` does not exist. `sync_from_server()` cleared the mirrored "
                "transcript on the 404 and that was the only copy. This is the "
                "gap OTI-5907 designed (`turnstone.turn`, an append-only "
                "observed history beside the replaceable view) and OTI-5910 "
                "exists to expose — the test is correct and the code is not."
                % ARCHIVE_MODEL
            )
        rows = self.env[ARCHIVE_MODEL].sudo().search(
            [("session_id", "=", session.id)], order="id"
        )
        return [row.body or "" for row in rows]

    # -- 1. the promise ----------------------------------------------------

    def test_the_conversation_survives_the_workstream_being_expired(self):
        """AC 1 + AC 2: expiry, then a real sync, then the history is still here.

        The journey, in the order a real deployment produces it:

        1. a multi-turn conversation is mirrored into Odoo (six turns, over HTTP);
        2. the server forgets the workstream — retention on, then expired, and
           every read surface answers `404 {"error": "workstream not found"}`;
        3. `sync_from_server()` runs for real. It must not raise (a chat polls
           every two seconds and an exception per poll is an error banner over an
           intact conversation), and it must not take the history with it;
        4. every turn is still in Odoo afterwards, in order.

        Step 4 is the one that fails today. Today's 404 path calls
        `_record_remote_gone()`, which unlinks `message_ids` — the only copy.
        """
        session = self._seed_and_sync()
        mirrored = [row["body"] for row in session._as_dict()["messages"]]
        self.assertEqual(len(mirrored), TURNS, "the fixture did not mirror")

        self._forget_it(session)

        # Step 3: no exception. `sync_from_server` is what the chat and every
        # action call, so a raise here is a broken chat, not just a lost record.
        try:
            payload = session.sync_from_server()
        except Exception as exc:  # noqa: BLE001 - the point is "must not raise"
            self.fail(
                "sync_from_server() raised on a workstream Turnstone has "
                "forgotten: %r. A 404 is a statement about the session, not a "
                "transport failure, and the chat polls this every two seconds."
                % (exc,)
            )

        # Step 4: the conversation is still Odoo's.
        archived = self._archived_bodies(session)
        self.assertEqual(
            archived, mirrored,
            "the conversation was not preserved. Odoo mirrored %d turns and "
            "holds %d after the server forgot the workstream. A 404 may clear "
            "the disposable VIEW (turnstone.message, what the chat renders) but "
            "must never touch the observed history — Decision 001 §1 and §4, "
            "OTI-5907." % (len(mirrored), len(archived)),
        )

        # And the view being empty is a *disclosed* state, not a silent blank.
        self.assertTrue(
            payload["remote_gone"],
            "the view is empty and nothing says why; `remote_gone` is how an "
            "empty transcript stops looking like data loss",
        )
        self.assertIn(WS_ID, payload["sync_note"] or "")

    def test_the_history_is_readable_with_turnstone_unreachable(self):
        """AC 3: Odoo must not need the server to read history it already holds.

        This is the operational meaning of "Odoo does not depend on Turnstone for
        history it already holds". After the workstream is expired, every socket
        is made to fail, and the conversation is read from Odoo alone.

        A test that only re-read the transcript while the mock was still
        answering could pass on a cache or on a lucky poll. Cutting the network
        removes the ambiguity: either the turns are in Odoo, or they are gone.
        """
        session = self._seed_and_sync()
        mirrored = [row["body"] for row in session._as_dict()["messages"]]
        self._forget_it(session)
        session.sync_from_server()

        def no_network(*args, **kwargs):
            raise AssertionError(
                "reading this session's history opened a network connection. "
                "Odoo already held every turn, so the read must not depend on "
                "Turnstone being there."
            )

        with patch("urllib.request.urlopen", no_network):
            archived = self._archived_bodies(session)

        self.assertEqual(
            archived, mirrored,
            "the conversation is not readable without Turnstone. Odoo mirrored "
            "%d turns and can produce %d with the server gone (OTI-5907's "
            "`turnstone.turn` archive is what makes this true)."
            % (len(mirrored), len(archived)),
        )


@tagged("post_install", "-at_install")
class TestDurabilityIsDisclosed(TurnstoneTransactionCase):
    """Permanent guards: what must stay true whether or not the gap is fixed.

    Everything here passes against today's code and must keep passing after
    OTI-5907. They are the half of the guarantee that is not about the archive —
    a lost conversation must never be a *silent* one, and a send against a
    forgotten workstream must fail honestly rather than appear to work.
    """

    def _forgotten_session(self):
        """A mirrored conversation whose workstream the server then expired."""
        self.mock.seed_transcript(WS_ID, _transcript(0, TURNS))
        session = self.make_session(name="Forgotten chat", ws_id=WS_ID)
        session.sync_from_server()
        self.assertEqual(len(session.message_ids), TURNS)

        self.mock.set_retention(max_workstreams=1)
        self.mock.expire_workstream(WS_ID, reason="OTI-5910 disclosure")
        self.assertIn(WS_ID, [r.get("ws_id") for r in self.mock.retention()["expired"]])
        return session

    def test_a_forgotten_conversation_is_never_a_silent_blank(self):
        """The failure mode the whole epic exists to end: an unexplained empty chat.

        Before OTI-5744 an empty transcript was indistinguishable from "the
        module lost my history". `remote_gone` and `sync_note` are what make the
        two different, and they are the reason an empty *view* is acceptable at
        all while the archive is the answer (Decision 001 §4).

        This is the guard that must never regress: if a future change clears the
        transcript without saying so, this fails even if the archive is perfect.
        """
        session = self._forgotten_session()
        payload = session.sync_from_server()

        self.assertTrue(payload["remote_gone"], "an unexplained empty transcript")
        self.assertTrue(
            (payload["sync_note"] or "").strip(),
            "the sync cleared the transcript and wrote no note explaining it",
        )
        self.assertIn(
            WS_ID, payload["sync_note"],
            "the note must name the workstream it is about, or a user with "
            "several chats cannot tell which one is affected",
        )
        self.assertEqual(
            payload["state"], "error",
            "a session whose workstream is gone is not 'Ready'",
        )

    def test_the_forgetting_is_recorded_once_however_often_the_chat_polls(self):
        """The audit trail must survive polling, or it buries itself.

        The chat refreshes every couple of seconds. One audit row per poll would
        make the log that exists to answer "what happened to this session"
        unreadable — the same argument OTI-5744 made when it added the flag.
        """
        session = self._forgotten_session()
        for _poll in range(3):
            session.sync_from_server()

        rows = self.env["turnstone.audit.log"].search([
            ("session_id", "=", session.id),
            ("action", "=", "sync_remote_gone"),
        ])
        self.assertEqual(
            len(rows), 1,
            "the forgetting is recorded once, not once per poll",
        )
        self.assertIn(WS_ID, rows.detail or "")

    def test_sending_to_a_forgotten_conversation_fails_honestly(self):
        """AC: the send must fail loudly, and say the conversation is gone.

        This is the trigger for resurrection (OTI-5909). What makes it honest is
        three things together, and each is asserted because each has a way of
        going wrong that looks fine:

        * it **raises a `UserError`** — the controller turns that into
          `{"error": str(exc)}`, which is the toast the user sees. A silent
          no-op, or a `True` with nothing sent, is the failure mode where the
          user's message vanishes;
        * the message **says Turnstone no longer has this conversation**. A
          failure that surfaces as an unexplained refusal is not an explanation;
          the user has to be able to tell "the server forgot this chat" from
          "the network is down" and from "Odoo broke";
        * the session does **not** end up claiming to be working. `action_send`
          writes `state="thinking"` only after the send succeeds, so a regression
          that moved that write earlier would show a spinner over a dead chat;
        * and the failed send **changes no history** — an error must not be a
          second way to lose turns.
        """
        session = self._forgotten_session()
        session.sync_from_server()
        before = [(m.role, m.body) for m in session.message_ids]

        with self.assertRaises(UserError) as caught:
            session.action_send("one more question")

        message = str(caught.exception)
        self.assertTrue(
            message.strip(),
            "the send failed with no message; the user sees an empty toast",
        )
        self.assertIn(
            "Turnstone", message,
            "the error must say who no longer has the conversation: %r" % message,
        )
        self.assertTrue(
            any(word in message.lower() for word in ("no longer", "deleted", "gone")),
            "the error does not tell the user the conversation is gone on the "
            "server, which is the whole reason the send failed: %r" % message,
        )

        self.assertNotEqual(
            session.state, "thinking",
            "a send that failed must not leave the chat claiming to be working",
        )
        self.assertEqual(
            [(m.role, m.body) for m in session.message_ids], before,
            "a failed send changed the stored transcript; an error path must "
            "not be a second way to lose turns",
        )
