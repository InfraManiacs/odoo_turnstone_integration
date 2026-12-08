"""Thin HTTP client for the Turnstone console API.

Everything this module knows about Turnstone goes through here. Two rules it
exists to enforce:

1. The API token never leaves the server. Controllers call this; the browser
   calls controllers.
2. Turnstone is the source of truth. We mirror sessions into Odoo records so
   they are searchable and access-controlled, but we never invent state —
   if Turnstone says a session is idle, it is idle.
"""

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from odoo import _
from odoo.exceptions import UserError

from .redaction import redact

_logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30
# Creating a session with an initial_message can block while the first turn is
# dispatched, and a tool-heavy turn is slower still.
LONG_TIMEOUT = 120

# -- retrying a read that a 404 may not have meant --------------------------
#
# A 404 from `/cluster/ws/{id}/detail` does NOT only mean "expired". Through the
# route proxy it also means a routing/ownership miss for a node that does not
# host the workstream ("Transparent retry on 404 (at most once) … it can heal on
# one retry", `console/server.py:2973-2981`), and it is the console's identical
# body for a row the caller may not see. So the read is retried before the 404
# is believed, because `turnstone_session._sync_from_server()` clears the
# transcript the moment `TurnstoneNotFound` is raised, and one transient blip
# must not cost the conversation (decision 004, OTI-5969).
#
# Transport failures are retried for the same reason: a reset connection is not
# evidence about the workstream either.
#
# The bounds are load-bearing: 3 attempts total with 0.5 s then 1.5 s between
# them (~2 s worst case) fits inside the chat's 2 s poll, and a deeper retry
# would turn one slow console into a hung request. IDEMPOTENT READS ONLY.
# Every POST — `send`, `cancel`, `approve`, `cancel_queued`, `close`, `retry`,
# `rewind` — is single-shot, always: a retried send is a duplicate message and a
# retried approve is a second decision the user did not make.
RETRY_ATTEMPTS = 3
#: `RETRY_ATTEMPTS - 1` is how long this is: the sleep after each failed attempt
#: except the last, which has nothing left to wait for.
RETRY_BACKOFF_SECONDS = (0.5, 1.5)
#: The one method that may be retried. Named rather than derived from "not POST"
#: so a future PUT/PATCH cannot inherit retries by accident.
RETRY_METHOD = "GET"

# How much of a failing response body is kept. A 500 body is a sentence or a
# JSON object at best and a proxy's HTML error page at worst; 500 characters is
# enough for the reason and short enough that a page cannot become a log line.
# Applied AFTER redaction, never before: a body cut at the wrong character
# leaves a prefix of the token, which no pattern can match afterwards.
BODY_EXCERPT_CHARS = 500

# How many conversation rows a session detail read asks for.
#
# `GET /cluster/ws/{id}/detail` takes exactly one query parameter,
# `message_limit` -- "Max conversation rows in the tail (default 20, clamped to
# 200)" -- and two things about it are easy to miss, both of which cost real
# history:
#
#   * the default is 20, and the rows are the TAIL: the last 20 turns, not the
#     first. A client that sends nothing gets a truncated conversation;
#   * the response carries no `total`, `has_more` or `offset`, so a caller that
#     receives 20 rows cannot tell a tail from a whole transcript.
#
# Sending nothing is therefore not a neutral default. On a real Turnstone 1.8.3,
# 82 of 107 workstreams answered at exactly 20 rows with no limit sent, and all
# 82 were truncated when asked for 500 -- 7,698 turns never served (OTI-5763).
# 200 is the server's hard clamp: asking for more does not help. It is still a
# tail for the sessions that exceed 200 rows, but that is for the sync guard to
# disclose (OTI-5772), not something this call can fix. Do not put this
# parameter on any other endpoint: none of them accept it.
SESSION_DETAIL_MESSAGE_LIMIT = 200

# -- what a send actually did ----------------------------------------------
#
# `POST .../send` is one call and five different outcomes. 1.8.3's
# `SendResponse.status` is a free-form string in the schema, but the server
# documents exactly five values, and the difference between them is the whole
# question the owner asked ("are we queuing the message can we send now"):
#
#   ok                 "fresh turn dispatched" -- the agent has it
#   queued             "folded into the live turn's interjection queue"
#   queued+deferred    "parked on the workstream's deferred-send list ... it is
#                       NOT in a live turn's interjection queue"
#   queue_full         "caller should back off" -- NOTHING was accepted
#   attachments_busy   "attachments can't ride a queued turn" -- NOTHING accepted
#
# The two refusals are load-bearing in the opposite direction from the two
# queues: a refused message must be handed back to its sender, so it must never
# be recorded as waiting behind the turn. `deferred` is a third axis rather than
# a sixth outcome -- it is `queued` with a different promise, and collapsing the
# two would tell a user their message will arrive with the current turn when it
# will in fact arrive afterwards as its own send.

#: The statuses that mean "the server is holding this message for later".
SEND_QUEUED_STATUSES = frozenset({"queued"})

#: The statuses that mean "the server refused it" -- keep the user's text.
SEND_REFUSED_STATUSES = frozenset({"queue_full", "attachments_busy"})


class TurnstoneError(UserError):
    """A Turnstone API call failed in a way the user should see."""


class TurnstoneConflict(TurnstoneError):
    """Turnstone answered HTTP 409: the resource is already there.

    A subclass so every existing ``except TurnstoneError`` still catches it.
    It exists because 409 means something different from every other failure
    for a create: the caller is not being refused, it is being told that the
    thing it asked for already exists -- which, when the caller supplied the
    id itself, is the "this already happened" answer a retried request needs
    (``create_session``'s ``ws_id``). The message text is useless for that
    decision -- it is translated.
    """


class TurnstoneNotFound(TurnstoneError):
    """Turnstone answered HTTP 404: the resource is not there any more.

    A subclass so every existing ``except TurnstoneError`` still catches it.
    It exists because 404 means something different from every other failure
    for a session: the workstream is gone, rather than unreachable, and only a
    caller that can tell the two apart may act on the difference. The same
    message text is useless for that decision -- it is translated.

    Raised by ``_request`` only after ``RETRY_ATTEMPTS`` GET attempts have all
    answered 404. A 404 the first time is not proof of expiry: through the route
    proxy it can be a routing/ownership miss that heals on one retry (decision
    004, OTI-5969).
    """


class TurnstoneUnreachable(TurnstoneError):
    """The server was never reached: `URLError` — a reset, a timeout, a DNS miss.

    A subclass so every existing ``except TurnstoneError`` still catches it, and
    the message is the one callers have always seen ("Cannot reach Turnstone
    at …"). It exists for one decision only: ``_request`` retries a `GET` on
    this and on ``TurnstoneNotFound``, and must not retry the statuses that are
    statements about the request (401/403/409/5xx). Without a class the two
    would be indistinguishable inside a ``TurnstoneError``, since
    ``_request_once`` has already replaced the urllib exception by the time the
    retry sees it.

    It is deliberately NOT a ``TurnstoneNotFound``: an unreachable server is not
    evidence about the workstream, so the session layer must not clear a
    transcript on it.
    """


class SendOutcome:
    """What one ``POST .../send`` actually did, read from its response body.

    A tiny value object rather than the raw dict, because three separate
    readers need the same three facts and none of them should be re-deriving
    them from a string:

    * ``status`` -- `TurnstoneClient.send`'s own return value,
    * ``deferred`` -- whether a queued message sits on the deferred-send list
      (a DIFFERENT promise from the interjection queue; see the block comment
      above),
    * ``msg_id`` -- the handle ``DELETE .../send`` takes to take it back.

    ``raw_status`` is kept verbatim even when it is not one of the five: a
    server that grows a sixth answer must not be silently reported as `ok`,
    because that is the one reading that tells a user their message was
    delivered. ``known`` is False exactly in that case, so a caller can say
    "the server answered something this module does not understand" rather than
    guessing.

    Deliberately not a dataclass: this module is imported by Odoo's model
    loader, and an equality/repr that nothing asserts on is not worth the
    import-time dependency.
    """

    def __init__(self, status="", deferred=False, msg_id=None):
        # Normalised once, here: a body that omits `status` (or carries a
        # non-string) is not evidence of a dispatch, so it must not read as
        # one. Same for `deferred`, which the spec declares a boolean.
        self.raw_status = status if isinstance(status, str) else ""
        self.status = self.raw_status
        self.deferred = bool(deferred)
        self.msg_id = msg_id if isinstance(msg_id, str) and msg_id else None

    @classmethod
    def from_body(cls, body):
        """The outcome a send response describes, or a no-op for a bad body.

        A body that is not an object says nothing about the send. It must not
        raise: the message has already been POSTed by the time this is read, so
        an exception here would report a delivered message as a failed one and
        invite the user to send it again (the duplicate-delivery shape OTI-5729
        §J records). `status == ""` is the honest reading -- "the server did not
        tell us" -- and ``known`` is False for it.
        """
        if not isinstance(body, dict):
            return cls()
        return cls(
            status=body.get("status"),
            deferred=body.get("deferred"),
            msg_id=body.get("msg_id"),
        )

    # -- the three questions a caller asks ---------------------------------

    @property
    def known(self):
        """Whether the server answered with one of the five documented values."""
        return self.status in (
            {"ok"} | SEND_QUEUED_STATUSES | SEND_REFUSED_STATUSES
        )

    @property
    def dispatched(self):
        """The agent has the message as a fresh turn."""
        return self.status == "ok"

    @property
    def queued(self):
        """The server is holding it for later -- interjection OR deferred.

        Both are ``queued`` sends and both must set the session's waiting flag:
        from the user's side "my message has not been acted on yet" is the same
        fact in either case, and telling them it is not queued because it is
        merely deferred would hide a message that is sitting behind a turn.
        ``deferred`` is what says WHICH promise it is on.
        """
        return self.status in SEND_QUEUED_STATUSES

    @property
    def refused(self):
        """The server declined it: keep the user's text."""
        return self.status in SEND_REFUSED_STATUSES

    def __repr__(self):
        return "SendOutcome(%r, deferred=%r, msg_id=%r)" % (
            self.status, self.deferred, self.msg_id,
        )


class TurnstoneClient:
    """Stateless wrapper around one Turnstone server's HTTP API."""

    def __init__(self, base_url, token, timeout=DEFAULT_TIMEOUT):
        if not base_url:
            raise TurnstoneError(_("No Turnstone URL configured."))
        if not token:
            raise TurnstoneError(_("No Turnstone API token configured."))
        self.base_url = base_url.rstrip("/")
        self.api = self.base_url + "/v1/api"
        self.token = token
        self.timeout = timeout

    def _redact(self, text):
        """`text` with anything credential-shaped taken out, including our token.

        The token is passed explicitly as well as matched by shape: a server
        that echoes it in some arrangement no pattern anticipates (a wrapped
        line, a quoted fragment, a hash) is still caught by the literal, and the
        literal is the only thing this client knows for certain is secret.
        """
        return redact(text, (self.token,))

    # -- transport ---------------------------------------------------------

    def _request(self, method, path, payload=None, params=None, timeout=None):
        """One API call, retried only when retrying cannot duplicate a side effect.

        A `GET` is attempted up to ``RETRY_ATTEMPTS`` times, sleeping
        ``RETRY_BACKOFF_SECONDS`` between failures, and only a 404 or a
        `urllib.error.URLError` is retried — those are the two answers that may
        not be about the resource: a transient route miss through the proxy, and
        a transport that did not reach the server. 401/403/409/5xx and a
        non-JSON body are statements rather than blips, so they raise at once, as
        they always did.

        Everything else — every POST — goes through `_request_once` exactly once.
        A retried send is a duplicate message; a retried approve resolves a cycle
        twice. There is no retry path that reaches them, and no caller has to
        know: the bound lives here, once, so `_sync_from_server` stays the code
        that decides what a 404 *means*.
        """
        if method != RETRY_METHOD:
            return self._request_once(method, path, payload, params, timeout)
        attempt = 1
        while True:
            try:
                return self._request_once(method, path, payload, params, timeout)
            except (TurnstoneNotFound, TurnstoneUnreachable, urllib.error.URLError) as exc:
                # `urllib.error.URLError` is named as well as `TurnstoneUnreachable`
                # because `_request_once` is what replaces the former with the
                # latter; this catches a raw urllib failure from a future code
                # path that forgets to. `HTTPError` is a `URLError` subclass and
                # never arrives here raw: `_request_once` classifies every status
                # before it returns, so only transport failures reach this tuple.
                if attempt >= RETRY_ATTEMPTS:
                    raise
                delay = RETRY_BACKOFF_SECONDS[attempt - 1]
                _logger.warning(
                    "Turnstone %s %s -> attempt %s of %s failed (%s); retrying in %ss",
                    method, self._redact(path), attempt, RETRY_ATTEMPTS,
                    self._describe_failure(exc), delay,
                )
                self._sleep(delay)
                attempt += 1

    def _sleep(self, seconds):
        """The one place a retry waits.

        A method rather than a bare ``time.sleep`` call, so a test can pace its
        own retry without patching the process-wide `time` module: freezing
        `time.sleep` globally would also stop the fixture's own timeouts and any
        other thread's waiting. This names the wait, and nothing else about it.
        """
        time.sleep(seconds)

    @staticmethod
    def _describe_failure(exc):
        """A short, redaction-safe word for why an attempt failed.

        The retry line is a log line, and the failure it is about has already
        been logged (and redacted) by `_request_once`. So this names only the
        shape — the status code, or "transport" for a failure that never got an
        answer — and never repeats the body, which is where a token would be.
        """
        if isinstance(exc, TurnstoneNotFound):
            return "HTTP 404"
        return "transport"

    def _request_once(self, method, path, payload=None, params=None, timeout=None):
        """One attempt. Raises exactly as `_request` always has."""
        url = self.api + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer %s" % self.token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            # Read once, clean once. Both things built from this body leave the
            # process as text someone else logs: the warning below, and the
            # `TurnstoneError` message -- which `TurnstoneError` being a
            # `UserError` means Odoo's own WSGI handler writes to the log too
            # (`odoo/http.py`, `elif isinstance(exc, UserError):
            # _logger.warning(exc)`). A 500 that echoes the request carries
            # `Authorization: Bearer <token>` in this body, so redacting only the
            # line below would leave the token in the log by the other door.
            #
            # Redact BEFORE the excerpt is cut, not after: a body cut at exactly
            # the wrong character leaves a prefix of the token, which no pattern
            # and no literal can then match. The read is whole either way, so
            # ordering the two costs nothing.
            body = self._redact(exc.read().decode())[:BODY_EXCERPT_CHARS]
            # The body, not just the code: for a 404 on a send it is the ONLY
            # place the server says WHY (``{"error": "coordinator not found"}``
            # — the coordinator was evicted from memory, the row survives,
            # OTI-6484). Discarding it here is what left the caller nothing to
            # act on and the log one INFO line.
            _logger.warning(
                "Turnstone %s %s -> HTTP %s: %s",
                method, self._redact(path), exc.code, body,
            )
            if exc.code in (401, 403):
                raise TurnstoneError(
                    _("Turnstone rejected the API token (HTTP %s). Check the connection's token "
                      "and that it has not been revoked.") % exc.code
                ) from exc
            if exc.code == 404:
                raise TurnstoneNotFound(
                    _("Turnstone has no such resource (HTTP 404 on %s). The session may have been "
                      "deleted on the server.") % path
                ) from exc
            if exc.code == 409:
                raise TurnstoneConflict(
                    _("Turnstone already has this resource (HTTP 409 on %s): %s")
                    % (path, body)
                ) from exc
            raise TurnstoneError(
                _("Turnstone returned HTTP %(code)s for %(path)s:\n%(body)s")
                % {"code": exc.code, "path": path, "body": body}
            ) from exc
        except urllib.error.URLError as exc:
            raise TurnstoneUnreachable(
                _("Cannot reach Turnstone at %(url)s: %(reason)s")
                % {"url": self.base_url, "reason": exc.reason}
            ) from exc
        except json.JSONDecodeError as exc:
            raise TurnstoneError(
                _("Turnstone returned a non-JSON response for %s. Is the URL pointing at the "
                  "Turnstone console?") % path
            ) from exc

    # -- identity ----------------------------------------------------------

    def whoami(self):
        """Who the token belongs to, and what it may do. Used to test a connection."""
        return self._request("GET", "/auth/whoami")

    def health(self):
        """Console health. Lives outside /v1/api, unlike everything else."""
        req = urllib.request.Request(
            self.base_url + "/health",
            headers={"Authorization": "Bearer %s" % self.token},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode() or "{}")
        except Exception as exc:  # noqa: BLE001 - health is best-effort
            raise TurnstoneError(
                _("Cannot reach Turnstone at %(url)s: %(err)s")
                % {"url": self.base_url, "err": exc}
            ) from exc

    # -- catalogue ---------------------------------------------------------

    def skills(self):
        """Skills, from the ADMIN endpoint rather than /skills.

        The public summary endpoint omits `kind`, and kind is the one field
        that actually matters when starting a session: a coordinator skill run
        as an interactive session has no spawn_* tools, so it cannot delegate —
        and fails by quietly doing the work in one session instead of erroring.
        The controller trims this down to name/description/kind before it
        reaches the browser.
        """
        data = self._request("GET", "/admin/skills")
        return data if isinstance(data, list) else data.get("skills", [])

    def personas(self):
        data = self._request("GET", "/admin/personas")
        return data if isinstance(data, list) else data.get("personas", [])

    def models(self):
        return self._request("GET", "/models")

    def schedules(self):
        data = self._request("GET", "/admin/schedules")
        return data if isinstance(data, list) else data.get("schedules", data.get("tasks", []))

    def schedule_runs(self, task_id):
        data = self._request("GET", "/admin/schedules/%s/runs" % task_id)
        return data if isinstance(data, list) else data.get("runs", [])

    # -- sessions ----------------------------------------------------------

    def create_session(self, name=None, skill=None, persona=None, model=None,
                       initial_message=None, kind="interactive", judge_model=None,
                       auto_approve=None, auto_approve_tools=None, ws_id=None,
                       resume_ws=None, resume_ws_exact=False):
        """Start a workstream, on whichever surface owns that kind.

        The console/route split applies to CREATION too, and Turnstone is
        explicit about it:

            coordinator workstreams must be created on the console via
            POST /v1/api/workstreams/new (with admin.coordinator scope)

        So coordinators go to the console, which only ever makes coordinators
        and therefore takes no `kind`. Interactive sessions go to the routing
        proxy, which is the only surface that accepts `kind` — the console
        would silently hand back a coordinator instead.

        The console create endpoint takes no `model`, so a coordinator runs on
        the node's default alias. Its children can still be given one, by the
        coordinator itself.

        ``resume_ws`` forks an EXISTING workstream into the new one — the
        source's transcript, persona and skill arrive as real history rather
        than as a seed message, so this is the only lossless replay Turnstone
        offers (`decisions/002-rehydrate-strategy.md` §2). It works on a
        ``state=closed`` source as well as a live one (`discoveries/
        turnstone-resume-verification.md`, OTI-5937, measured on 1.8.3).
        ``resume_ws_exact`` disables alias/prefix resolution, which a caller
        holding the full ``ws_id`` should always send so a fork can never pick
        up a similarly-named row.

        **It is a ROUTE-ONLY field.** ``RouteCreateRequest`` declares both; the
        console's ``CoordinatorCreateRequest`` declares neither, and a body
        field that endpoint does not know is not a setting — it is a lie about
        what was asked for. So a coordinator create with ``resume_ws`` is
        refused here rather than silently forked-not-forked, which is the same
        reasoning that keeps ``model`` off that path.
        """
        payload = {}
        if name:
            payload["name"] = name
        if skill:
            payload["skill"] = skill
        if persona:
            payload["persona"] = persona
        if initial_message:
            payload["initial_message"] = initial_message

        if kind == "coordinator":
            # The console create endpoint takes name/skill/persona/initial_message
            # and nothing else — model, judge_model and the auto-approve fields
            # are simply absent from its schema, so passing them would be a lie
            # rather than a setting. Callers are told this at the UI layer.
            #
            # `ws_id` is absent from that schema too: the console has no way to
            # be told which id to use, so a coordinator create cannot be made
            # idempotent this way. Dropping the argument silently is right --
            # the alternative is a create that looks keyed and is not -- and
            # the caller is told (see `TurnstoneSession._ensure_started`).
            if resume_ws:
                raise TurnstoneError(_(
                    "A coordinator session cannot resume another workstream: the "
                    "console's create endpoint has no resume field at all, so the "
                    "request would be silently ignored.",
                ))
            return self._request("POST", "/workstreams/new", payload, timeout=LONG_TIMEOUT)

        if ws_id:
            # A caller-supplied id is honoured by the routing proxy verbatim,
            # and a SECOND create with the same one answers HTTP 409
            # "Workstream already exists" instead of making a second
            # workstream. That is the native idempotency mechanism this module
            # uses to survive a transaction retry re-running a create; it is
            # not documented as an idempotency key, but it behaves as one for
            # JSON callers because the destination id is reserved before the
            # body lands. Verified against Turnstone 1.8.3 (OTI-5763 Q3).
            payload["ws_id"] = ws_id

        if resume_ws:
            payload["resume_ws"] = resume_ws
            # Only sent when it is true: `false` is the server's default, and a
            # key on every create would claim a decision no caller made.
            if resume_ws_exact:
                payload["resume_ws_exact"] = True

        payload["kind"] = "interactive"
        payload["client_type"] = "web"
        if model:
            payload["model"] = model
        if judge_model:
            payload["judge_model"] = judge_model
        if auto_approve:
            payload["auto_approve"] = True
        if auto_approve_tools:
            payload["auto_approve_tools"] = list(auto_approve_tools)
        return self._request("POST", "/route/workstreams/new", payload, timeout=LONG_TIMEOUT)

    # THE CONSOLE API AND THE NODE API ARE NOT THE SAME SURFACE.
    #
    # A coordinator is hosted by the console, and its send/approve/cancel/close
    # live at /workstreams/{id}/...  An interactive session lives on whichever
    # node the rendezvous hash placed it on, and is reached through the console's
    # routing proxy at /route/workstreams/{id}/...
    #
    # Using the wrong one does not degrade gracefully: the route proxy answers
    # HTTP 404 for a coordinator, and the console answers
    # {"error": "coordinator not found"} for an interactive session. So every
    # per-session call takes the session's kind and picks the prefix.
    @staticmethod
    def _ws_prefix(kind):
        return "/workstreams" if kind == "coordinator" else "/route/workstreams"

    # -- attachments -------------------------------------------------------
    #
    # COORDINATOR-ONLY. Uploading to an interactive session answers
    # {"error": "coordinator not found"}. Verified against 1.8.3, along with
    # which types Turnstone accepts:
    #   image/*            -> kind "image"
    #   application/pdf    -> kind "pdf"
    #   text/*, application/json -> kind "text"
    #   xlsx, docx         -> REJECTED, "Unsupported file type"
    # So Office formats have to be converted before they get here.

    def upload_attachment(self, ws_id, filename, content, mime_type):
        """Multipart upload, built by hand to avoid a requests dependency."""
        boundary = "----turnstone%s" % uuid.uuid4().hex
        body = b"".join([
            ("--%s\r\n" % boundary).encode(),
            ('Content-Disposition: form-data; name="file"; filename="%s"\r\n'
             % filename.replace('"', "")).encode(),
            ("Content-Type: %s\r\n\r\n" % mime_type).encode(),
            content,
            ("\r\n--%s--\r\n" % boundary).encode(),
        ])
        url = self.api + "/workstreams/%s/attachments" % ws_id
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": "Bearer %s" % self.token,
            "Content-Type": "multipart/form-data; boundary=%s" % boundary,
        })
        try:
            with urllib.request.urlopen(req, timeout=LONG_TIMEOUT) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            # Same shape as `_request`: this payload becomes a `TurnstoneError`
            # message, and Odoo's WSGI handler logs a `UserError` (and so this
            # subclass) verbatim. Clean it here, once, before either happens.
            payload = self._redact(exc.read().decode())[:BODY_EXCERPT_CHARS]
            try:
                message = json.loads(payload).get("error") or payload
            except json.JSONDecodeError:
                message = payload
            raise TurnstoneError(
                _("Turnstone refused %(name)s: %(err)s") % {"name": filename, "err": message}
            ) from exc
        except urllib.error.URLError as exc:
            raise TurnstoneError(
                _("Cannot reach Turnstone at %(url)s: %(reason)s")
                % {"url": self.base_url, "reason": exc.reason}
            ) from exc

    def list_attachments(self, ws_id):
        data = self._request("GET", "/workstreams/%s/attachments" % ws_id)
        return data.get("attachments", []) if isinstance(data, dict) else (data or [])

    def delete_attachment(self, ws_id, attachment_id):
        return self._request(
            "DELETE", "/workstreams/%s/attachments/%s" % (ws_id, attachment_id)
        )

    def session_detail(self, ws_id):
        """Persisted row + live block + message tail, for any session on any node.

        An interactive session lives on whichever node the rendezvous hash
        placed it on, and the console's own /workstreams/{id}/history does NOT
        see it. This cluster-wide endpoint is the one surface that returns both.

        Always asks for the whole tail the server will give
        (``SESSION_DETAIL_MESSAGE_LIMIT``). Leaving the parameter off is not a
        neutral default: the server answers with the last 20 turns, says nothing
        about having done so, and a mirror fed from that response silently
        drops the oldest turns of every conversation longer than 20 (OTI-5763).
        """
        return self._request(
            "GET",
            "/cluster/ws/%s/detail" % ws_id,
            params={"message_limit": SESSION_DETAIL_MESSAGE_LIMIT},
        )

    def send(self, ws_id, message, kind=None):
        """Deliver one prompt and return the server's ``SendResponse`` body.

        The body is returned rather than a parsed object on purpose: this method
        is the thin transport, and its shape is what every caller and every
        test against the mock already reads (``body["status"]``,
        ``body["msg_id"]``). Turning the wire fact into a verdict is a policy
        decision, and it lives in `SendOutcome` — `_send_once` makes it, once,
        for the one thing that has to act on it.

        Before OTI-5948 that body was returned and dropped by its only caller,
        which is exactly why Odoo could not tell a queued send from a dispatched
        one and never received the ``msg_id`` it would need to retract one
        (OTI-5947 §2.4). The answer was always here; nothing read it.

        **A refusal is still a return, not a raise.** ``queue_full`` and
        ``attachments_busy`` are answers to this call, not failures of it: the
        HTTP round trip succeeded and the server told us it would not take the
        message. Raising here would be read as a transport failure and invite a
        replay of the whole send.
        """
        body = self._request(
            "POST", "%s/%s/send" % (self._ws_prefix(kind), ws_id), {"message": message}
        )
        outcome = SendOutcome.from_body(body)
        if outcome.refused:
            _logger.info(
                "Turnstone refused a message for %s: %s (the agent's queue is "
                "not taking it; nothing was dispatched)",
                ws_id, outcome.status,
            )
        elif outcome.queued:
            _logger.info(
                "Turnstone queued a message for %s behind the in-flight turn "
                "(%s%s, msg_id %s)",
                ws_id, outcome.status,
                ", deferred" if outcome.deferred else "",
                outcome.msg_id or "none given",
            )
        return body

    def approve(self, ws_id, approved, feedback=None, cycle_id=None, kind=None):
        """Resolve a pending approval.

        A second click on an approval that already landed answers HTTP 409
        "stale cycle_id". That is not a failure — it means the decision was
        recorded and the agent has moved on — so it is reported as a no-op
        rather than raised. Showing the raw 409 tells the user something broke
        when in fact their click worked the first time.
        """
        payload = {"approved": bool(approved)}
        if feedback:
            payload["feedback"] = feedback
        if cycle_id:
            payload["cycle_id"] = cycle_id
        try:
            result = self._request(
                "POST", "%s/%s/approve" % (self._ws_prefix(kind), ws_id), payload
            )
        except TurnstoneError as exc:
            if "stale cycle_id" in str(exc):
                _logger.info(
                    "Approval for %s was already resolved; treating as a no-op", ws_id
                )
                return {"already_resolved": True}
            raise
        return result or {}

    def cancel(self, ws_id, kind=None):
        return self._request("POST", "%s/%s/cancel" % (self._ws_prefix(kind), ws_id), {})

    def cancel_queued(self, ws_id, msg_id, kind=None):
        """Drop a message queued behind an in-flight turn, without killing the turn.

        ``msg_id`` is required by 1.8.3's ``DequeueRequest`` and is the id a
        ``queued`` send answered with. It used to be omitted entirely (the body
        was ``{}``), which the real API refuses with 400; the mock's 501 stub
        hid that, because a client bug against a stub looks exactly like a stub
        (OTI-5947 §2.4, OTI-5954). Passing it is not optional politeness -- it
        is the only thing that says WHICH message to drop, and a session can
        hold more than one.

        ``removed`` and ``not_found`` are both 200s and both mean the message
        is not going to be sent, which is what a second click on Remove asks
        for. Neither is raised.
        """
        return self._request(
            "DELETE", "%s/%s/send" % (self._ws_prefix(kind), ws_id),
            {"msg_id": msg_id},
        )

    def retry(self, ws_id, kind=None):
        """Re-send the last user message for a fresh answer."""
        return self._request("POST", "%s/%s/retry" % (self._ws_prefix(kind), ws_id), {},
                             timeout=LONG_TIMEOUT)

    def rewind(self, ws_id, turns=1, kind=None):
        """Drop the last N conversation turns."""
        return self._request("POST", "%s/%s/rewind" % (self._ws_prefix(kind), ws_id),
                             {"turns": int(turns)})

    # -- cluster-wide visibility -------------------------------------------

    def cluster_overview(self):
        """Node count, workstream states, aggregate tokens and tool calls."""
        return self._request("GET", "/cluster/overview")

    def cluster_workstreams(self, state=None, search=None, page=1, per_page=100):
        """Every workstream on the cluster, whoever started it.

        This is also how child workstreams are found. Turnstone's
        /workstreams/{id}/children is a COORDINATOR-only endpoint and answers
        "coordinator not found" for an interactive session, but every row here
        carries parent_ws_id, so the parent/child tree can be reconstructed for
        any kind of session.
        """
        params = {"page": page, "per_page": per_page}
        if state:
            params["state"] = state
        if search:
            params["search"] = search
        data = self._request("GET", "/cluster/workstreams", params=params)
        if isinstance(data, list):
            return {"workstreams": data, "total": len(data)}
        return data

    def close(self, ws_id, kind=None):
        return self._request("POST", "%s/%s/close" % (self._ws_prefix(kind), ws_id), {})
