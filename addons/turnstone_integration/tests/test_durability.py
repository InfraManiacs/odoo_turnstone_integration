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
4. sending a new message REBUILDS the conversation, and says that it did — a
   new row seeded from the archive and linked to the old one, the old one left
   exactly as it was and still readable, and a seed that was a summary
   disclosed rather than passed off as the whole history (OTI-5966 settled that
   revive is the contract; the refusal this file used to assert was superseded
   by #5944 and is gone). What must never happen either way is a send that
   appears to work with nothing behind it, or one that quietly replaces the
   record of the conversation it continued.

THE MOCK'S RETENTION IS SWITCHED ON, NOT ASSUMED

OTI-5908's retention is OFF by default, so a test that forgets to turn it on
would pass against a mock that never forgets and prove nothing. Every case here
enables the policy at runtime and then asserts the mock really did forget the
workstream (tombstone log) rather than that it never existed. `reset()` in
`setUp` restores the startup policy, so nothing leaks into another suite.

A 404 IS BELIEVED ONLY WHEN EVERY ATTEMPT SAID SO (OTI-5971, decision 004)

Decision 004 moved the retry into the client, so the session layer still clears
on exactly one thing — `TurnstoneNotFound`, raised only after the last attempt
failed. `TestDurabilityIsDisclosed` asserts both directions **through
`sync_from_server()`**, the method the chat polls, rather than at the client
boundary: a 404 that heals on the retry leaves `message_ids` intact and
`remote_gone` false; one that survives all three attempts still clears and still
says why; a session already closed keeps its copy; and no write is retried while
the reads are. Asserting on the transcript rather than on the client's return
value is deliberate — "the conversation survived" is a fact about the rows.
"""

import io
import urllib.error
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import urlsplit

from odoo.tests import tagged

from odoo.addons.turnstone_integration.models.turnstone_client import (
    RETRY_ATTEMPTS,
    RETRY_BACKOFF_SECONDS,
    TurnstoneClient,
    TurnstoneError,
)

from .common import (
    MOCK_BASE_URL,
    MockTurnstone,
    TurnstoneTransactionCase,
    _mock_only_urlopen,
)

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


#: The body every read surface answers for a workstream the server does not
#: hold. The console's own wording, so the scripted failure is the shape the
#: product actually sees: `_request_once` logs and classifies from this body.
NOT_FOUND_BODY = b'{"error": "workstream not found"}'


def _detail_404(request):
    """The `HTTPError` a console or route proxy answers for a workstream it will not serve."""
    return urllib.error.HTTPError(
        request.full_url, 404, "Not Found", {}, io.BytesIO(NOT_FOUND_BODY),
    )


class Scripted404:
    """`urllib.request.urlopen` with the session-detail read failing on demand.

    The failure is injected at the ONE seam the client's retry loop wraps, so
    everything that decides what a 404 *means* runs unmodified: the real
    `TurnstoneClient._request`, its real backoff, `_fetch_detail`'s catch, and
    `_record_remote_gone`'s destructive write. A case that stubbed the client
    instead could not tell "the session cleared the transcript" from "the
    session was handed an exception" — which is the whole distinction OTI-5971
    is about.

    ``detail_failures`` is how many detail reads answer 404 before the real mock
    is reached; ``None`` means every one does, for the persistent case.
    ``writes_404`` additionally 404s every non-GET, so the single-shot rule can
    be asserted on the same transport that proves the retry machinery is armed —
    without that control, "nothing was retried" would also pass on a client that
    retries nothing at all.

    Everything not scripted goes to `_mock_only_urlopen`, the fixture's own pin,
    so this cannot become a way to reach a host the suite is not pinned to, and
    the transcript it serves is the mock's real one.

    ``attempts`` is every request that reached this seam, as ``(method, path)``,
    in order. "How many times did this reach the server" belongs here and not
    inside the client: counting there would count what the client *meant* to do.
    """

    def __init__(self, detail_failures=0, writes_404=False):
        self.detail_failures = detail_failures
        self.writes_404 = writes_404
        self.attempts = []

    def __call__(self, request, *args, **kwargs):
        method = request.get_method()
        path = urlsplit(request.full_url).path
        self.attempts.append((method, path))
        if method == "GET" and path.endswith("/detail") and self._fails():
            raise _detail_404(request)
        if self.writes_404 and method != "GET":
            raise _detail_404(request)
        return _mock_only_urlopen(request, *args, **kwargs)

    def _fails(self):
        if self.detail_failures is None:
            return True
        if self.detail_failures > 0:
            self.detail_failures -= 1
            return True
        return False

    # -- reading what arrived ---------------------------------------------

    def attempts_to(self, suffix, method="POST"):
        """Every attempt with this method whose path ends in ``suffix``."""
        return [
            row for row in self.attempts
            if row[0] == method and row[1].endswith(suffix)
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
    """Permanent guards: what must stay true however the conversation comes back.

    This class used to say "a lost conversation must never be a *silent* one"
    and keep it with a REFUSAL: a send against a forgotten workstream raised
    `UserError`. OTI-5944 routed the send through `continue_once()`, so the
    revival won, and OTI-5966 settled that this is the contract rather than a
    regression (revive is the feature; the owner's rule is that typing the
    reply *is* the continue affordance). The guard moved with the behaviour
    instead of being deleted, because the promise did not change — only the
    verb did:

    **a reconstructed conversation must never be a silent one.**

    What that forbids now is the same thing in the shape the product actually
    has: a conversation quietly REPLACED by a reconstruction, a send that
    vanishes into a row nobody can find, an original tidied up as though the
    conversation it recorded had not happened, or a briefing passed off as the
    whole history. Every case here asserts one of those, so the class is a
    guard rather than a label.
    """

    #: An archive no realistic window can replay: tool rows are costed at 2.5
    #: characters per token (1.76 when log-shaped), so 60 rows of 4,000
    #: characters are ~96,000 tokens against the 80,000-token budget a 200k
    #: window leaves (the fixture size `decisions/002` §3.2 measures with).
    HEAVY_TOOL_ROWS = 60
    HEAVY_TOOL_CHARS = 4000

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

    # -- a 404 is believed only when every attempt said so (OTI-5971) -------
    #
    # Decision 004 put the retry in the client and left the session layer alone,
    # so these cases are the proof of that claim at the layer that does the
    # destructive write. Each drives `sync_from_server()` — what the chat polls
    # every two seconds — with the failure scripted at the transport, and
    # asserts on `message_ids` and `remote_gone` rather than on what the client
    # returned: the conversation and the reason it is empty are the two things a
    # user can actually lose.

    def _live_session(self):
        """A conversation fully mirrored from a live mock workstream.

        Seeded BEFORE anything opens the session, so the first sync is the real
        thing: an HTTP detail response through `TurnstoneClient` into
        `_replace_transcript`. Nothing is stubbed — the failure is injected
        later, per case, and only into what the server answers.
        """
        self.mock.seed_transcript(WS_ID, _transcript(0, TURNS))
        session = self.make_session(name="Live chat", ws_id=WS_ID)
        session.sync_from_server()
        self.assertEqual(
            len(session.message_ids), TURNS,
            "the fixture did not mirror, so no case below could prove anything",
        )
        return session

    def _bodies(self, session):
        """The stored transcript, re-read from the database rather than cached."""
        session.invalidate_recordset()
        return [message.body for message in session.message_ids]

    def _gone_rows(self, session):
        """The `sync_remote_gone` audit rows for this session."""
        return self.env["turnstone.audit.log"].search([
            ("session_id", "=", session.id),
            ("action", "=", "sync_remote_gone"),
        ])

    @contextmanager
    def _scripted(self, transport):
        """Run with the transport scripted and the client's wait seam recorded.

        `TurnstoneClient._sleep` — not `time.sleep` — is the method replaced: it
        is the one place a retry waits, and patching the `time` module instead
        would also freeze the fixture's own timeouts. Recording it keeps a 2 s
        worst-case backoff out of the run AND lets a case assert the retry really
        happened, rather than inferring it from an attempt count alone.
        """
        sleeps = []

        def record_sleep(_client, seconds):
            sleeps.append(seconds)

        with patch("urllib.request.urlopen", transport), \
                patch.object(TurnstoneClient, "_sleep", record_sleep):
            yield sleeps

    def test_a_404_that_heals_on_the_retry_leaves_the_transcript_intact(self):
        """AC 1: one transient 404 must cost nothing.

        The shape OTI-5729 reports: the route proxy picks a node that does not
        host the workstream and answers 404 once; the next attempt reaches the
        node that does and serves the conversation. Before decision 004 the
        session obeyed the first of those and unlinked the transcript, so the
        retry is what makes the second answer reachable at all.

        The workstream stays on the mock throughout — nothing here expired it —
        so this case cannot pass by being about a real expiry. And because
        `_record_remote_gone` is guarded by `if not self.remote_gone`, the guard
        firing would be invisible in the flag alone: it is asserted as "no audit
        row and no note", which is what the guard existing actually means.
        """
        session = self._live_session()
        mirrored = self._bodies(session)

        # ONE detail read answers 404, exactly as a routing miss does; every
        # later attempt (and every other call) reaches the mock unmodified.
        transport = Scripted404(detail_failures=1)
        with self._scripted(transport) as sleeps:
            payload = session.sync_from_server()

        self.assertIn(
            WS_ID, self.mock.workstream_ids(),
            "the workstream is not on the mock, so this case would be about a "
            "real expiry rather than a blip",
        )
        detail_attempts = transport.attempts_to("/detail", method="GET")
        self.assertEqual(
            len(detail_attempts), 2,
            "the sync made %d detail attempt(s); a 404 that heals on attempt 2 "
            "must be attempted twice and no more (attempts: %r)"
            % (len(detail_attempts), transport.attempts),
        )
        self.assertEqual(
            sleeps, [RETRY_BACKOFF_SECONDS[0]],
            "the retry did not wait the first backoff step",
        )

        self.assertEqual(
            self._bodies(session), mirrored,
            "a transient 404 cleared the transcript: %d turns were mirrored and "
            "the blip cost them. A 404 that heals on retry is not evidence "
            "about the workstream (decision 004)." % len(mirrored),
        )
        self.assertFalse(
            session.remote_gone,
            "`remote_gone` is set, so the session believed a 404 the client "
            "had already healed",
        )
        self.assertNotEqual(
            session.state, "error",
            "a session whose 404 healed is not 'Error'",
        )
        self.assertFalse(
            session.sync_note,
            "the sync wrote a note explaining an empty transcript it did not "
            "produce: %r" % (session.sync_note,),
        )
        self.assertEqual(
            len(self._gone_rows(session)), 0,
            "`_record_remote_gone` ran on the healed attempt — the "
            "`if not self.remote_gone` guard is not what kept this session "
            "intact, the 404 was simply recorded anyway",
        )
        self.assertFalse(payload["remote_gone"])
        self.assertEqual(
            len(payload["messages"]), TURNS,
            "the payload the chat renders lost turns the database still holds",
        )

    def test_a_404_that_persists_across_every_retry_still_clears_the_transcript(self):
        """AC 2: when the retries are exhausted the old behaviour stands, exactly.

        Decision 004 narrows *when* a 404 is believed, not what happens once it
        is. A workstream Turnstone really has forgotten must still clear the
        disposable view and say why, or an expired conversation would keep
        offering a transcript nobody can refresh and the archive would be read
        forever for a session that is not coming back.

        The mock never forgets this workstream — the *client* is scripted to
        answer 404 on every attempt — which is the point: the session acts on
        the verdict the client reached after its last attempt, so this proves
        the boundary sits where the decision put it and not wherever a status
        code happens to appear.
        """
        session = self._live_session()
        mirrored = self._bodies(session)

        transport = Scripted404(detail_failures=None)
        with self._scripted(transport) as sleeps:
            payload = session.sync_from_server()

        self.assertIn(
            WS_ID, self.mock.workstream_ids(),
            "the mock expired the workstream; this case is about the client's "
            "verdict, not about retention",
        )
        detail_attempts = transport.attempts_to("/detail", method="GET")
        self.assertEqual(
            len(detail_attempts), RETRY_ATTEMPTS,
            "the 404 was believed after %d attempt(s); it must be believed only "
            "after the last of %d (attempts: %r)"
            % (len(detail_attempts), RETRY_ATTEMPTS, transport.attempts),
        )
        self.assertEqual(
            sleeps, list(RETRY_BACKOFF_SECONDS),
            "the full backoff schedule did not run before the 404 was believed",
        )

        self.assertEqual(
            self._bodies(session), [],
            "a persistent 404 left %d of %d turns behind; the view is cleared "
            "when the workstream is really gone, and the archive is the copy "
            "that survives (decision 001)" % (len(self._bodies(session)), len(mirrored)),
        )
        self.assertTrue(
            session.remote_gone,
            "the transcript was cleared and nothing says why, so the empty "
            "chat reads as data loss",
        )
        self.assertEqual(
            session.state, "error",
            "a session whose workstream is gone is not 'Ready'",
        )
        self.assertIn(
            WS_ID, session.sync_note or "",
            "the note must name the workstream it is about",
        )
        self.assertEqual(
            len(self._gone_rows(session)), 1,
            "the forgetting must be recorded exactly once, however many "
            "attempts it took to establish it",
        )
        self.assertTrue(payload["remote_gone"])
        self.assertEqual(payload["messages"], [])

    def test_a_closed_session_keeps_its_transcript_on_a_persistent_404(self):
        """AC 3: `keep_transcript=True` — a closed session's copy is the only one.

        A session already closed this side treats its workstream being gone as
        expected rather than as news: the local transcript is the only copy left
        and unlinking it would throw away the thing the user came to read. The
        outcome is still recorded — `remote_gone`, a note naming the workstream,
        one audit row saying the transcript was kept — because "why is this
        greyed out and unsyncable" still needs an answer.

        Driven through the same persistent 404 as AC 2, so the two cases differ
        only in the session's state and therefore only in what the 404 does to
        it. `state` staying `closed` is asserted too: `keep_transcript` skips
        the `error` write along with the unlink, and a row that said "Error"
        about a conversation that is merely over would be the same lie in the
        other direction.
        """
        session = self._live_session()
        mirrored = self._bodies(session)
        session.sudo().write({"state": "closed"})

        transport = Scripted404(detail_failures=None)
        with self._scripted(transport) as sleeps:
            payload = session.sync_from_server()

        self.assertEqual(
            len(transport.attempts_to("/detail", method="GET")), RETRY_ATTEMPTS,
            "a closed session must reach the same verdict by the same route",
        )
        self.assertEqual(sleeps, list(RETRY_BACKOFF_SECONDS))

        self.assertEqual(
            self._bodies(session), mirrored,
            "a closed session lost its transcript to a 404: %d turns were "
            "mirrored and %d survive. This copy is the only one there is."
            % (len(mirrored), len(self._bodies(session))),
        )
        self.assertTrue(
            session.remote_gone,
            "the transcript was kept but the reason was not recorded, so "
            "nothing downstream can explain why the row cannot sync",
        )
        self.assertEqual(
            session.state, "closed",
            "`keep_transcript` kept the transcript but rewrote the state: a "
            "closed conversation that ended is not in 'Error'",
        )
        self.assertIn(
            WS_ID, session.sync_note or "",
            "the note must name the workstream it is about",
        )
        rows = self._gone_rows(session)
        self.assertEqual(
            len(rows), 1, "the forgetting is recorded once, not once per poll",
        )
        self.assertIn(
            "kept", (rows.detail or "").lower(),
            "the audit row must say the transcript was kept, or it reads as a "
            "clear that silently did nothing: %r" % (rows.detail,),
        )
        self.assertTrue(payload["remote_gone"])
        self.assertEqual(len(payload["messages"]), TURNS)

    def test_no_write_is_retried_while_the_reads_are(self):
        """AC 4: `send`, `cancel` and `approve` are attempted exactly once.

        The retry lives in `TurnstoneClient._request`, one branch away from every
        write, and the tempting version of the fix — a bound on "all calls" —
        would make a 404 on a send a duplicate message and one on an approve a
        second decision the user never made.

        Each write is driven through the SESSION (`action_send`,
        `action_cancel_generation`, `action_approve`), because that is where the
        chat's calls land, and each is scripted to answer 404 — the one status
        that IS retried — so a retry leaking to a POST would fire here.

        The control at the end is not decoration: the same transport retries the
        detail GET `RETRY_ATTEMPTS` times. Without it this case would pass
        against a client that retried nothing, which is the bug OTI-5969 fixed.
        """
        session = self._live_session()
        transport = Scripted404(detail_failures=None, writes_404=True)

        writes = [
            ("send", lambda: session.action_send("are you there?"), "/send"),
            ("cancel", session.action_cancel_generation, "/cancel"),
            ("approve", lambda: session.action_approve(True), "/approve"),
        ]
        with self._scripted(transport):
            for label, call, suffix in writes:
                with self.subTest(write=label):
                    before = len(transport.attempts)
                    with self.assertRaises(TurnstoneError):
                        call()
                    made = transport.attempts[before:]
                    self.assertEqual(
                        len(made), 1,
                        "%s reached the server %d times; a write is single-shot "
                        "because a retried one is a duplicate (attempts: %r)"
                        % (label, len(made), made),
                    )
                    self.assertEqual(
                        made[0][0], "POST",
                        "%s went out as %s" % (label, made[0][0]),
                    )
                    self.assertTrue(
                        made[0][1].endswith(suffix),
                        "%s did not reach %s (saw %s)" % (label, suffix, made[0][1]),
                    )

            # The control: the retry these writes must NOT inherit is armed on
            # this very transport. A GET 404 is attempted RETRY_ATTEMPTS times.
            mark = len(transport.attempts)
            session.sync_from_server()
            detail_attempts = [
                row for row in transport.attempts[mark:]
                if row[0] == "GET" and row[1].endswith("/detail")
            ]
            self.assertEqual(
                len(detail_attempts), RETRY_ATTEMPTS,
                "the read was not retried on this transport, so the cases above "
                "prove nothing about writes: a client that retries nothing is "
                "single-shot too (attempts: %r)" % (transport.attempts[mark:],),
            )

    def _session_snapshot(self, session):
        """Every column a careless revive could touch on the ORIGINAL row.

        The original is the audit record of a conversation that happened
        (design/resurrection-ux.md §4, decision 4). A revive builds a new row
        from it and writes NOTHING here — not `state`, not a timestamp, not a
        "this was revived" stamp — so "untouched" is asserted over the columns
        rather than over a summary of them.
        """
        session.invalidate_recordset()
        return (
            session.state, session.name, session.ws_id, session.kind,
            session.connection_id.id, session.agent_id.id, session.user_id.id,
            session.continuation_path, session.continued_from_id.id,
            session.remote_gone, session.sync_note or "",
            session.observed_from_start, session.observed_note or "",
            session.revive_seed or "", session.revive_tier or "",
            session.revive_provenance or "",
            session.token_count, session.context_ratio,
            str(session.last_activity), str(session.write_date),
        )

    def _archive_snapshot(self, session):
        """The original's archived turns: the conversation as it happened.

        `turnstone.turn` is append-only, so "still readable" is asserted as the
        same rows, in the same order, with the same words — not merely "some
        rows exist".
        """
        rows = self.env[ARCHIVE_MODEL].sudo().search(
            [("session_id", "=", session.id)], order="observed_seq asc",
        )
        return [(row.observed_seq, row.role, row.body) for row in rows]

    def _send_requests(self):
        return [
            row for row in self.mock.request_log(limit=500)
            if row["path"].endswith("/send")
        ]

    def _workstream(self, ws_id):
        for row in self.mock.workstreams():
            if row["id"] == ws_id:
                return row
        return None

    def _forgotten_and_archived(self, turns, **vals):
        """A conversation the server forgot, whose archive Odoo still holds.

        The seed has to come from the archive, so a case that arranges a
        forgotten session and then asserts a revive must first prove there is
        something to revive FROM. `sync_from_server()` is what turns the mock's
        404 into `remote_gone` (the state `action_send()` continues from), and
        it clears the VIEW — the archive is the copy that survives, which is the
        whole reason the promise is a data promise.
        """
        self.mock.seed_transcript(WS_ID, turns)
        session = self.make_session(name="Forgotten chat", ws_id=WS_ID, **vals)
        session.sync_from_server()
        self.assertEqual(len(session.message_ids), len(turns))

        self.mock.set_retention(max_workstreams=1)
        self.mock.expire_workstream(WS_ID, reason="OTI-5967 disclosure")
        self.assertIn(
            WS_ID, [r.get("ws_id") for r in self.mock.retention()["expired"]],
            "the mock has no tombstone for %s, so this case would revive a "
            "conversation the server never forgot" % WS_ID,
        )

        session.sync_from_server()
        self.assertTrue(
            session.remote_gone,
            "the 404 did not leave the session marked gone, so the send below "
            "would not be the send this case is about",
        )
        self.assertFalse(
            session.message_ids,
            "a forgotten open conversation's view is cleared; a view that "
            "still holds rows would make the archive assertions vacuous",
        )
        self.assertTrue(
            self._archive_snapshot(session),
            "Odoo archived nothing, so there is no transcript to revive from",
        )
        return session

    def test_sending_to_a_forgotten_conversation_revives_it_and_says_so(self):
        """The contract that replaced the refusal (OTI-5966, #5944's revive).

        This case used to assert a `UserError`. That was true until OTI-5944
        routed `action_send()` through `continue_once()`, and OTI-5966 settled
        which side was right: a send on a conversation Turnstone has forgotten
        **rebuilds it and delivers the message**, because typing the reply is the
        owner's continue affordance ("if turnstone doesnt have it well have to
        start a new session (Making it look like the old one) and then handle
        having turnstone like re-hydrate the context and history").

        Four things together, each with its own way of looking fine while being
        wrong:

        * the send **lands on a NEW row** — not this one, and not nowhere. A
          revive that reused the original would overwrite the record of a
          conversation with a reconstruction of it;
        * the **original is untouched and still readable** — every column, and
          its archived turns. The row a reader trusts a month later does not
          move, and the transcript that was reconstructed from is still there
          to check the reconstruction against;
        * the user's message was **delivered exactly once**, to the new row's
          workstream — a revive that made the row and dropped the message would
          pass a row-count assertion and lose the thing the user typed;
        * and **nothing was summarised**, so no notice is owed. The condensed
          half is `test_a_condensed_revive_says_the_conversation_was_summarised`.

        The durability intent survives in its new form. The old guard said "a
        lost conversation must never be a silent one" and kept it with a
        refusal; the promise is the same and the verb is not, because the
        conversation now comes BACK: **a reconstructed conversation must never
        be a silent one.**
        """
        session = self._forgotten_and_archived(_transcript(0, TURNS))
        sessions_before = self.env["turnstone.session"].sudo().search_count([])
        before = self._session_snapshot(session)
        archive_before = self._archive_snapshot(session)

        payload = session.action_send("one more question")

        # 1. A NEW row, and the lineage that makes it the same work.
        self.assertNotEqual(
            payload["id"], session.id,
            "the send stayed on the original row; a revive is a NEW row and "
            "reusing the original would overwrite the conversation it rebuilt",
        )
        landed = self.env["turnstone.session"].sudo().browse(payload["id"])
        self.assertTrue(landed.exists(), "the send named a row that does not exist")
        self.assertEqual(
            self.env["turnstone.session"].sudo().search_count([]),
            sessions_before + 1,
            "a revive is exactly one new row",
        )
        self.assertEqual(landed.continued_from_id, session)
        self.assertEqual(landed.continuation_path, "revived")
        self.assertTrue(
            landed.ws_id,
            "the revived row has no workstream behind it, so the message has "
            "nowhere to have gone",
        )
        self.assertNotEqual(landed.state, "error", "the new conversation is not usable")
        self.assertNotIn(
            landed.revive_tier, landed.CONDENSED_TIERS,
            "six short turns fit any window, so this revive replayed the whole "
            "transcript and no summary notice is owed — a notice here would "
            "tell the user their history was compressed when it was not",
        )

        # 2. The original is the audit record, and nothing touched it.
        self.assertEqual(
            self._session_snapshot(session), before,
            "the revive wrote on the original row; a conversation that happened "
            "does not stop having happened because it was reconstructed",
        )
        self.assertEqual(
            self._archive_snapshot(session), archive_before,
            "the revive changed the archive it rebuilt the conversation from",
        )
        self.assertFalse(
            session.message_ids,
            "the revive wrote a copy of the transcript into the original's view",
        )

        # 3. The message was delivered, once, into the new conversation.
        sends = self._send_requests()
        self.assertEqual(
            len(sends), 1,
            "the user's message did not reach the revived conversation exactly "
            "once (saw %d sends)" % len(sends),
        )
        self.assertIn(
            landed.ws_id, sends[0]["path"],
            "the message went to a workstream that is not the revived row's",
        )
        revived = self._workstream(landed.ws_id)
        self.assertIsNotNone(revived, "the revive created no workstream")
        self.assertIn(
            "one more question",
            [row["content"] for row in revived["messages"]],
            "the seed was delivered but the message the user typed was not",
        )

    def test_a_condensed_revive_says_the_conversation_was_summarised(self):
        """The disclosure half: a summary must never pass for the transcript.

        A seed that does not fit the window is a briefing (#5943's notice): the
        agent may not be able to answer "what did you tell me earlier" from the
        same words the user remembers, and the user is owed that fact at the
        moment they are put in the reconstructed conversation.

        Asserted in two places because the notice depends on both:

        * the row the send landed in **records** the tier, so the fact survives
          the request; and
        * the continuation answer **reports** `condensed` for that row, which is
          the flag `continuationNotice` reads (#5943). `action_send()` runs that
          continuation inside itself and does not hand its answer back, so the
          answer is taken from the same entry point it called — which ADOPTS the
          row the send made rather than continuing again, and that is asserted
          too, or this would be testing a second revive rather than the first
          one's disclosure.
        """
        tool_rows = [
            {"role": "tool", "content": '{"rows": [%s]}' % ("x" * 4000)}
            for _ in range(self.HEAVY_TOOL_ROWS)
        ]
        turns = []
        for index, row in enumerate(tool_rows):
            turns.append({"role": "user", "content": "please run step %d" % index})
            turns.append(row)

        session = self._forgotten_and_archived(turns)
        # A 200k window (`tokens / ratio`), written AFTER the 404 because a 404
        # clears the counters it would otherwise be measuring — the same fixture
        # #5945 uses for the condensed tier. At 40% the budget is 80,000 tokens
        # and 60 tool rows of 4,000 characters are ~96,000: this transcript
        # genuinely cannot be replayed.
        session.write({"token_count": 20_000, "context_ratio": 0.1})
        self.assertIn(
            session._plan_revive_seed()["tier"], session.CONDENSED_TIERS,
            "the fixture must genuinely not fit, or this case asserts nothing "
            "about the condensed tier",
        )

        payload = session.action_send("and what about this week?")

        landed = self.env["turnstone.session"].sudo().browse(payload["id"])
        self.assertNotEqual(landed.id, session.id, "the send did not revive")
        # Read AFTER the send, because a revive legitimately adds its own row:
        # this count is what the disclosure call below must not change.
        sessions_after_send = self.env["turnstone.session"].sudo().search_count([])
        self.assertIn(
            landed.revive_tier, landed.CONDENSED_TIERS,
            "the row does not record that its seed was a summary, so nothing "
            "downstream could disclose it",
        )

        # The answer the notice is built from, for the row the send landed in.
        # A second call ADOPTS that row: it must not make a second one, or the
        # disclosure would be about a different conversation than the message.
        disclosure = session.continue_once()
        self.assertTrue(disclosure.get("adopted"), disclosure)
        self.assertEqual(disclosure["session_id"], landed.id, disclosure)
        self.assertTrue(
            disclosure["condensed"],
            "a condensed revive reported a full replay, so the notice that "
            "keeps the promise honest would never be shown",
        )
        self.assertEqual(
            self.env["turnstone.session"].sudo().search_count([]),
            sessions_after_send,
            "asking for the disclosure continued the conversation a second "
            "time; one revive is one row",
        )

