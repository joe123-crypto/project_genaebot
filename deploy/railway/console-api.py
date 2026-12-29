#!/usr/bin/env python3
"""Serve the operator console's read model over HTTP, beside the gateway.

Campaign and membership reads use workspace/bin/console-read, which never
writes or contacts the gateway. Account routes use a separate authenticated
gateway control bridge for live status, pairing, pause/start, and unlink.

It runs as a backgrounded child of the entrypoint, is never waited on, and wraps
main() so a fault can only ever kill this process. It does not own the
container's healthcheck, so a failure here cannot make the platform restart the
bot. The gateway keeps 18789 to itself; this listens on CONSOLE_API_PORT.

Two limits exist because this shares a container with the gateway, where the
real hazard is not a crash but unbounded subprocess fan-out exhausting memory:

  * at most MAX_CONCURRENCY bridge processes at any moment (503 beyond that)
  * successful responses are cached for CACHE_TTL_SECONDS

Read routes, GET or HEAD:

  /internal/console/health            no auth; {"ok": true} and nothing else
  /internal/console/overview          bearer
  /internal/console/groups            bearer
  /internal/console/campaigns         bearer
  /internal/console/preview/<slug>    bearer

These read routes take an optional ?date=YYYY-MM-DD.
Account routes (bearer, no cache):
  GET /internal/console/accounts
  GET /internal/console/accounts/link-sessions/<id>
  POST /internal/console/accounts                  {"id": "sales"}
  POST /internal/console/accounts/<id>/<action>    {} (link/unlink/pause/start)
The account helper holds one persistent Node bridge; conflicting requests get
409. QR sessions are temporary, while account enablement and login live in the
gateway's durable state. Request bodies are bounded to 2048 bytes.

Operator-config writes (bearer, no cache):
  POST /internal/console/config/<collection>/<id>
       {"fields": {...}, "actor": "...", "dryRun": false}      change fields
       {"delete": true, "reason": "...", "actor": "..."}      delete (groups only)

<collection> is groups, lines, campaigns or settings, and <id> is
percent-encoded because a group JID carries an "@". Every change goes through
workspace/bin/console-write, which judges it with the bot's own
promo_membership.validate and refuses anything that would stop a group being
advertised to; this process only checks that a request is worth forwarding.
Writes are serialised, never cached, and clear the read cache afterwards. A
request body is bounded to 2048 bytes, or 64 KiB for campaigns, whose captions
the bot's own validator allows up to 60 KiB; the envelope is transport sizing
only, and what a field may hold is console-write's call. They need
GCP_SERVICE_ACCOUNT_WRITE_B64 -- a key with Cloud Datastore User, separate from
the read-only runtime key the cron runs carry -- and answer 503 without it,
which is how the write surface ships inert.

Group actions (bearer, no cache):
  POST /internal/console/groups/<jid>/actions
       {"leave": true, "clearRecords": true, "account": "ads", "actor": "..."}
  POST /internal/console/groups/<jid>/remove-discovery
       {"observedThrough": "2026-11-16T00:41:00.000Z"}

The two things a config delete cannot do for itself: take the account's number
out of the WhatsApp group, and forget the per-campaign send history for it. At
least one must be asked for. Neither writes Firestore, so neither needs the
write key; the leave is queued for the channel monitor, which holds the only
socket that can perform it, and a result that does not arrive in time is
reported as unconfirmed rather than failed. GENAIE_GROUP_ACTIONS=0 answers 503.

Environment:
  CONSOLE_API_TOKEN   required, >= MIN_TOKEN_LENGTH chars; the server refuses to
                      start without it, so it can never come up unauthenticated
  CONSOLE_API_PORT    default 18790
  CONSOLE_API_BIND    default 0.0.0.0
  CONSOLE_READ_BIN    default $OPENCLAW_STATE_DIR/workspace/bin/console-read
  CONSOLE_WRITE_BIN   default $OPENCLAW_STATE_DIR/workspace/bin/console-write
  CONSOLE_GROUP_ACTION_BIN
                      default $OPENCLAW_STATE_DIR/workspace/bin/console-group-action
  GENAIE_GROUP_ACTIONS
                      set to 0 to switch group actions off; the route then
                      answers 503 and the monitor's helper stays inactive

SIGTERM is not forwarded here (tini runs without -g), so this process is killed
outright at container teardown. The gateway owns persisted state; pairing
sessions are temporary and can be resumed through a new Link attempt.

Std-lib only.
"""

import hashlib
import datetime
import hmac
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

# Also works when loaded by importlib in the deployment tests.
sys.path.insert(0, os.path.dirname(__file__))
sys.path.append(os.path.normpath(os.path.join(os.path.dirname(__file__), "../../workspace/lib")))
# release_window and gateway_campaigns sit beside this file in the image and one
# directory up in the repository.
sys.path.append(os.path.normpath(os.path.join(os.path.dirname(__file__), "..")))
import campaign_clicks
from console_accounts import AccountControls
from console_customer_bot import BODY_LIMIT as CUSTOMER_BOT_BODY_LIMIT, Conflict as CustomerBotConflict, CustomerBot
import gateway_campaigns
import release_window

PREFIX = "/internal/console/"
DATA_ROUTES = ("overview", "groups", "campaigns", "capabilities", "settings", "navigation")
SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")
DATE_RE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")

# Operator-config writes. The collections are operator_writer.EDITABLE's keys;
# this process does not import the bot's modules (it lives in the image, they
# live on the volume), so it checks the shape of a request and leaves every
# judgement about the DATA to console-write, which uses the bot's own validator.
CONFIG_COLLECTIONS = ("groups", "lines", "campaigns", "settings")
# A document id is a group JID, a line id, a campaign slug or "defaults".
DOC_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}\Z")
# Statuses console-write is allowed to choose. Anything else means it returned
# something we do not understand, which is a bad gateway, not the caller's fault.
WRITE_STATUSES = frozenset((200, 400, 404, 409, 503))
WRITE_TIMEOUT_SECONDS = 30
WRITE_KEY_VAR = "GCP_SERVICE_ACCOUNT_WRITE_B64"

# Group actions: leaving a WhatsApp group and forgetting a group's local
# records. Neither touches Firestore, so neither is gated on the write key --
# the capability here is the gateway, not a credential.
GROUP_ACTION_KEYS = frozenset(("leave", "clearRecords", "account", "actor"))
GROUP_ACTIONS_VAR = "GENAIE_GROUP_ACTIONS"

# A second bearer token, for the release gates. They need one read and must not
# be able to change anything, while CONSOLE_API_TOKEN authorizes every route
# including the writes and the account controls -- so CI holds this one instead.
# GATE_ROUTES is deliberately the single read the gates make: the account routes
# in particular stay out of it, because a link session carries pairing QR data.
GATE_TOKEN_VAR = "CONSOLE_API_GATE_TOKEN"
# Facebook lines (console-facebook): a session push carries a browser storage
# state; browser operations can take a few minutes.
FACEBOOK_BODY_LIMIT = 544 * 1024
FACEBOOK_TIMEOUT_SECONDS = 360
# Telegram lines (console-telegram): small JSON requests; reading every chat of
# a busy account can take a couple of minutes. A sign-in step talks to Telegram
# once, then writes the line's document.
TELEGRAM_BODY_LIMIT = 16 * 1024
TELEGRAM_TIMEOUT_SECONDS = 240
TELEGRAM_WRITE_TIMEOUT_SECONDS = 60
TELEGRAM_READ_TIMEOUT_SECONDS = 30
# Only finish writes Firestore, and it never talks to Telegram, so the config
# write lock is never held behind a Telegram request.
TELEGRAM_WRITES = ("finish",)
# Reads of the volume and the config: never queued behind a slow refresh.
TELEGRAM_READS = ("lines", "groups")
GATE_ROUTES = ("campaigns",)

MIN_TOKEN_LENGTH = 32
MAX_CONCURRENCY = 2
CACHE_TTL_SECONDS = 30.0
CACHE_MAX_ENTRIES = 32
BRIDGE_TIMEOUT_SECONDS = 60
BRIDGE_EXIT_NOT_FOUND = 3  # console-read's EXIT_NOT_FOUND
# Re-deriving the campaigns' run timeouts lists every group, and the project
# lives on a Firestore read quota it has already run out of once. So the
# reconciler does it when a write woke it, on its first pass after a start (which
# is also what brings existing campaigns into line after a deploy), and
# otherwise this often -- not on every five-minute (or one-minute) pass.
TIMEOUT_SYNC_SECONDS = 3600
DEFAULT_PORT = 18790  # beside the gateway's 18789, clear of common dev ports
DEFAULT_BIND = "0.0.0.0"
DEFAULT_STATE_DIR = "/home/joseph/.openclaw"


def log(message):
    sys.stdout.write("[console-api] %s\n" % message)
    sys.stdout.flush()


def log_code_route(request, status, body):
    """One line per Telegram code request: where Telegram says it sent the code
    (app, sms, call, email, ...) and where a resend would go, or why it was
    refused. Telegram can claim "app" and deliver nothing, and this is the only
    record of it. Never the phone number or the code."""
    try:
        answer = json.loads(body)
    except ValueError:
        answer = {}
    if not isinstance(answer, dict):
        answer = {}
    line = str(request.get("line") or "tg-%s" % request.get("name"))
    line = re.sub(r"[^A-Za-z0-9_-]", "?", line)[:44]  # the console's text, so nothing that breaks a log line
    if status == 200:
        log("telegram/%s %s: code sent via %r, next %r, resend after %r s" % (
            request.get("op"), line, answer.get("delivery"), answer.get("nextDelivery"), answer.get("timeout")))
    else:
        log("telegram/%s %s: %s %r" % (request.get("op"), line, status, str(answer.get("error") or "")[:200]))


def log_qr_outcome(request, status, body):
    """No QR URLs, tokens, phone numbers, sessions or raw refusal text."""
    try:
        answer = json.loads(body)
    except ValueError:
        answer = {}
    if not isinstance(answer, dict):
        answer = {}
    step = answer.get("step")
    outcome = step if step in ("qr_ready", "password_needed", "authorized", "signed_in") else "cancelled" if answer.get("cancelled") is True else "refused"
    if outcome == "qr_ready" and answer.get("recovering") is True:
        outcome = "qr_recovering"
    expires = answer.get("expiresAt")
    expiry = ", expiresAt %s" % expires if outcome == "qr_ready" and type(expires) is int and 0 < expires < 9007199254740992 else ""
    log("telegram/%s: status %s, outcome %s%s" % (request["op"], status, outcome, expiry))


def default_bridge():
    return _volume_bin("console-read")


def default_write_bridge():
    return _volume_bin("console-write")


def default_action_bridge():
    return _volume_bin("console-group-action")


def _volume_bin(name):
    state = os.environ.get("OPENCLAW_STATE_DIR") or DEFAULT_STATE_DIR
    return os.path.join(state, "workspace", "bin", name)


class Bridge:
    """Runs console-read under a concurrency cap, with a short success cache."""

    def __init__(self, path, timeout=BRIDGE_TIMEOUT_SECONDS,
                 concurrency=MAX_CONCURRENCY, ttl=CACHE_TTL_SECONDS):
        self.path = path
        self.timeout = timeout
        self.ttl = ttl
        self.slots = threading.BoundedSemaphore(concurrency)
        self.lock = threading.Lock()
        self.cache = {}
        self.runs = 0
        self.generation = secrets.token_hex(16)
        self.config_generation = self.generation

    def invalidate(self, config=True):
        with self.lock:
            self.cache.clear()
            self.generation = secrets.token_hex(16)
            if config:
                self.config_generation = self.generation

    def cached(self, key):
        now = time.monotonic()
        with self.lock:
            entry = self.cache.get(key)
            if entry is None:
                return None
            expires, body = entry
            if expires <= now:
                del self.cache[key]
                return None
            return body

    def store(self, key, body, generation=None):
        now = time.monotonic()
        with self.lock:
            if generation is not None and generation != self.generation:
                return
            # Drop whatever expired before trimming, so a burst of distinct
            # requests cannot evict live entries while dead ones sit there.
            for stale in [k for k, (expires, _) in self.cache.items() if expires <= now]:
                del self.cache[stale]
            while len(self.cache) >= CACHE_MAX_ENTRIES:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (now + self.ttl, body)

    def run(self, args):
        """Return (status, body). Never raises, and never leaks stderr."""
        key = tuple(args)
        fresh = "--fresh-config" in args
        body = None if fresh else self.cached(key)
        if body is not None:
            return 200, body

        if not self.slots.acquire(blocking=False):
            log("busy: refused %s" % " ".join(args))
            return 503, b'{"error": "busy"}'
        try:
            body = None if fresh else self.cached(key)
            if body is not None:
                return 200, body
            with self.lock:
                self.runs += 1
                generation = self.generation
                config_generation = self.config_generation
            try:
                done = subprocess.run(
                    [sys.executable, "-I", self.path] + list(args),
                    capture_output=True, timeout=self.timeout,
                    env={**os.environ, "GENAIE_CONSOLE_CONFIG_GENERATION": config_generation},
                )
            except subprocess.TimeoutExpired:
                log("timeout after %ss: %s" % (self.timeout, " ".join(args)))
                return 504, b'{"error": "bridge timed out"}'
            except OSError as exc:
                log("cannot run %s: %s" % (self.path, exc))
                return 502, b'{"error": "bridge unavailable"}'

            if done.returncode == 0:
                if not fresh:
                    self.store(key, done.stdout, generation)
                return 200, done.stdout

            # Something the caller named does not exist. That is their error,
            # not a failure of ours, so it must not read as a bad gateway.
            if done.returncode == BRIDGE_EXIT_NOT_FOUND and curated(done.stdout):
                return 404, done.stdout

            # The bridge's own {"error": ...} is a curated message and safe to
            # pass on. Anything else means it crashed, and stderr may carry a
            # traceback or a path, so that only ever reaches the container log.
            log("bridge exited %d: %s | %s" % (
                done.returncode,
                (done.stderr or b"").decode("utf-8", "replace").strip()[:500],
                " ".join(args),
            ))
            if curated(done.stdout):
                return 502, done.stdout
            return 502, b'{"error": "bridge failed"}'
        finally:
            self.slots.release()


class WriteBridge:
    """Runs console-write, one change at a time.

    Serialised rather than capped: ``operator_writer`` reads the live config,
    applies one patch and writes the whole document back, so two writes running
    at once could each miss the other's change. One at a time removes that race
    for everything coming through this API. It cannot remove it for a Firebase
    Console edit made at the same moment -- Firestore has no transaction here and
    the Console does not come through this path -- so the audit trail is what
    tells an operator what actually happened.

    Nothing is cached: a write's answer is about this moment, and serving a
    stale one would tell an operator a change landed that did not."""

    def __init__(self, path, timeout=WRITE_TIMEOUT_SECONDS, label=None):
        self.path = path
        self.timeout = timeout
        self.lock = threading.Lock()
        self.runs = 0
        # What a log line calls the thing being changed. Group actions name a
        # jid rather than a collection and id.
        self.label = label or (lambda request: "%s/%s" % (request.get("collection"),
                                                          request.get("id")))

    def run(self, request):
        """Return (status, body). Never raises, and never leaks stderr."""
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
        with self.lock:
            self.runs += 1
            try:
                done = subprocess.run(
                    [sys.executable, "-I", self.path], input=payload,
                    capture_output=True, timeout=self.timeout,
                )
            except subprocess.TimeoutExpired:
                # The change may or may not have landed. Say so rather than
                # implying it did not; a caller re-reads instead of retrying.
                log("write timed out after %ss: %s"
                    % (self.timeout, self.label(request)))
                return 504, b'{"error": "the change may or may not have been ' \
                             b'applied; re-read before retrying"}'
            except OSError as exc:
                log("cannot run %s: %s" % (self.path, exc))
                return 502, b'{"error": "write bridge unavailable"}'

        status = write_status(done.stdout)
        if status is None:
            log("write bridge exited %d: %s | %s" % (
                done.returncode,
                (done.stderr or b"").decode("utf-8", "replace").strip()[:500],
                self.label(request)))
            return 502, b'{"error": "write bridge failed"}'
        return status, done.stdout


def write_status(stdout):
    """The status console-write chose, or ``None`` when its answer is not one
    this process is willing to pass on."""
    try:
        payload = json.loads(stdout or b"")
    except ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        return None
    status = payload.get("status")
    if status in WRITE_STATUSES and payload["ok"] == (status == 200):
        return status
    return None


def curated(stdout):
    """True when stdout is the bridge's own single-key error document."""
    try:
        payload = json.loads(stdout or b"")
    except ValueError:
        return False
    return isinstance(payload, dict) and set(payload) <= {"error", "code", "upstreamStatus", "quota", "retryAfterSeconds"} \
        and isinstance(payload.get("error"), str)


class Handler(BaseHTTPRequestHandler):
    server_version = "genaie-console-api"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(60)

    def log_message(self, fmt, *args):
        log(fmt % args)

    def do_GET(self):
        self.respond(with_body=True)

    def do_HEAD(self):
        self.respond(with_body=False)

    def send_any(self, status, body, with_body, headers=()):
        # Anything refused may have an unread body behind it, which a kept-alive
        # HTTP/1.1 connection would then read as the next request.
        if status >= 400:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", next((value for name, value in headers if name.lower() == "cache-control"), "no-store"))
        for name, value in headers:
            if name.lower() != "cache-control":
                self.send_header(name, value)
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def refuse_other_methods(self):
        self.send_any(405, b'{"error": "method not allowed"}', True,
                      headers=(("Allow", "GET, HEAD"),))

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = refuse_other_methods

    def account_request(self, route, query, method, with_body=True):
        """Account routes never enter the read bridge or its 30-second cache."""
        if query:
            self.send_any(400, b'{"error":"Account routes take no query parameters."}', with_body)
            return
        parts = route.split("/")
        request = None
        if method == "GET" and parts == ["accounts"]:
            request = {"action": "list"}
        elif method == "GET" and len(parts) == 3 and parts[:2] == ["accounts", "link-sessions"]:
            if re.fullmatch(r"[a-f0-9-]{36}", parts[2]):
                request = {"action": "link-status", "sessionId": parts[2]}
        elif method == "POST":
            try:
                size = int(self.headers.get("Content-Length") or "0")
                if self.headers.get("Transfer-Encoding") or not 0 < size <= 2048:
                    raise ValueError()
                if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                    raise ValueError()
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError()
                if parts == ["accounts"] and set(payload) == {"id"}:
                    request = {"action": "link", "accountId": payload["id"], "create": True}
                elif (len(parts) == 3 and parts[0] == "accounts" and parts[2] == "delete"
                      and set(payload) == {"actor"} and isinstance(payload["actor"], str) and len(payload["actor"]) <= 500):
                    request = {"action": "delete", "accountId": parts[1], "actor": payload["actor"]}
                elif (len(parts) == 3 and parts[0] == "accounts" and parts[2] == "recover"
                      and set(payload) == {"reviewed"} and isinstance(payload["reviewed"], bool)):
                    request = {"action": "recover", "accountId": parts[1], "reviewed": payload["reviewed"]}
                elif (len(parts) == 3 and parts[0] == "accounts"
                      and parts[2] in {"link", "unlink", "pause", "start"} and not payload):
                    request = {"action": parts[2], "accountId": parts[1]}
                if request and (not isinstance(request["accountId"], str) or
                                not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", request["accountId"])):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError):
                self.send_any(400, b'{"error":"Invalid account request."}', True)
                return
        if request is None:
            self.send_any(404, b'{"error":"not found"}', with_body)
            return
        status, body = self.server.console["accounts"].run(request)
        # An uncertain write may still have reached the gateway; clear cached
        # configuration reads even on failure, and never replay it automatically.
        if method == "POST":
            bridge = self.server.console["bridge"]
            bridge.invalidate(config=parts[-1] == "delete")
        headers = ()
        if status == 200 and request["action"] == "link-status":
            # The bridge snapshot has no observation timestamp: its validator
            # changes only with QR, state or deadline. Authorize before this read.
            etag = '"pairing-' + hashlib.sha256(body).hexdigest() + '"'
            headers = (("ETag", etag), ("Cache-Control", "private, no-store"))
            if self.headers.get("If-None-Match") == etag:
                status, body = 304, b""
        self.send_any(status, body, with_body, headers=headers)

    def facebook_request(self, query):
        """POST /internal/console/facebook

        Body: one console-facebook request, ``{"op": ..., ...}``. A session push
        carries a browser storage state, so this envelope is larger than the
        config routes'; what the request means is console-facebook's judgement.
        Browser operations take minutes and run on their own bridge, so they
        never hold up config writes. A session push writes the line's Firestore
        document, so it is serialized with them instead."""
        if query:
            self.send_any(400, b'{"error":"The Facebook route takes no query parameters."}', True)
            return
        try:
            size = int(self.headers.get("Content-Length") or "0")
            if self.headers.get("Transfer-Encoding") or not 0 < size <= FACEBOOK_BODY_LIMIT:
                raise ValueError()
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                raise ValueError()
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError()
            request = json.loads(raw)
            if not isinstance(request, dict) or not isinstance(request.get("op"), str):
                raise ValueError()
        except (ValueError, TypeError, RecursionError):
            self.send_any(400, b'{"error":"Invalid Facebook request."}', True)
            return
        if request == {"op": "lines"}:
            self.channel_lines("facebook")
            return
        writes = request["op"] == "session"
        bridge = self.server.console["bridge"]
        status, body = (self.channel_write("facebookWrites", request) if writes
                        else self.server.console["facebook"].run(request))
        if writes or request["op"] in ("refresh", "remove", "check"):
            # A new line, a new inventory or a lost session changes the roster.
            bridge.invalidate(config=writes)
        self.send_any(status, body, True)

    def telegram_request(self, query):
        """POST /internal/console/telegram

        Body: one console-telegram request, ``{"op": ..., ...}``.

        Three bridges, so nothing waits on what it does not need: ``lines`` and
        ``groups`` read on their own; the requests that talk to Telegram
        (sign-in steps, checks, a refresh that can take minutes) run one at a
        time on another; and ``finish``, the only Firestore write, runs under
        the config-write lock. When ``code`` or ``password`` answers
        ``authorized`` this runs ``finish`` straight away, so the console sees
        one answer, ``signed_in``. A 2FA password passes through here to
        console-telegram's stdin and is never logged: the bridges log only
        ``telegram/<op>``."""
        if query:
            self.send_any(400, b'{"error":"The Telegram route takes no query parameters."}', True)
            return
        try:
            size = int(self.headers.get("Content-Length") or "0")
            if self.headers.get("Transfer-Encoding") or not 0 < size <= TELEGRAM_BODY_LIMIT:
                raise ValueError()
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                raise ValueError()
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError()
            request = json.loads(raw)
            if not isinstance(request, dict) or not isinstance(request.get("op"), str):
                raise ValueError()
        except (ValueError, TypeError, RecursionError):
            self.send_any(400, b'{"error":"Invalid Telegram request."}', True)
            return
        if request == {"op": "lines"}:
            self.channel_lines("telegram")
            return
        op = request["op"]
        writes = op in TELEGRAM_WRITES
        bridge = self.server.console["bridge"]
        name = "telegramWrites" if writes else "telegramReads" if op in TELEGRAM_READS else "telegram"
        status, body = (self.channel_write(name, request) if writes
                        else self.server.console[name].run(request))
        if op in ("login", "resend"):
            log_code_route(request, status, body)
        if op in ("qr_start", "qr_poll", "qr_cancel"):
            log_qr_outcome(request, status, body)
        if op in ("code", "password", "qr_poll") and status == 200:
            try:
                authorized = json.loads(body).get("step") == "authorized"
            except (ValueError, AttributeError):
                authorized = False
            if authorized:
                finish = {"op": "finish", "line": request.get("line")}
                if isinstance(request.get("actor"), str):
                    finish["actor"] = request["actor"]
                if "attemptId" in request:
                    finish["attemptId"] = request["attemptId"]
                status, body = self.channel_write("telegramWrites", finish)
                writes = True
        if writes or op in ("refresh", "remove", "check"):
            # A new line, a new inventory or a lost session changes the roster.
            bridge.invalidate(config=writes)
        self.send_any(status, body, True)

    def channel_write(self, name, request):
        """Account lists must wait for the indexed result of a configuration write."""
        live = self.server.console.get("live")
        if live is not None:
            live.begin_write()
        try:
            return self.server.console[name].run(request)
        finally:
            live = self.server.console.get("live")
            if live is not None:
                live.fence()

    def channel_lines(self, channel):
        """Account cards are display reads, never a fresh directory download.

        The shared index keeps the workspace boundary and committed-write fence.
        Sending and sign-in operations continue through their existing bridges.
        """
        try:
            payload = live_views(self.server.console).handle(channel + "-accounts", "")
            self.send_any(payload["status"], json.dumps(payload).encode(), True)
        except Exception:
            payload = {"ok": False, "status": 503,
                       "error": "Account status is synchronizing or unavailable. Previous data is retained."}
            self.send_any(503, json.dumps(payload).encode(), True, headers=(("Retry-After", "30"),))

    def customer_bot_request(self, query, method, with_body=True, route="customer-bot"):
        def respond(status, payload):
            self.send_any(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), with_body)

        if query:
            return respond(400, {"error": "The customer bot route takes no query parameters."})
        store = CustomerBot(os.environ.get("OPENCLAW_STATE_DIR") or DEFAULT_STATE_DIR)
        if method == "GET":
            try:
                current = store.read()
            except (OSError, ValueError, AttributeError):
                return respond(503, {"error": "The customer bot's live content is unavailable."})
            return respond(200, store.with_replies(current))
        try:
            size = int(self.headers.get("Content-Length") or "0")
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if self.headers.get("Transfer-Encoding") or not 0 < size <= CUSTOMER_BOT_BODY_LIMIT or content_type != "application/json":
                raise ValueError()
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError()
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError, TimeoutError):
            return respond(400, {"error": "Invalid customer bot request."})
        if route == "customer-bot/replies":
            try:
                return respond(200, store.set_replies(payload))
            except ValueError as error:
                return respond(400, {"error": str(error)})
            except OSError:
                return respond(503, {"error": "The reply mode could not be confirmed. Check it before retrying."})
        try:
            published = store.publish(payload)
        except CustomerBotConflict as error:
            return respond(409, {"current": store.with_replies(error.current)})
        except ValueError as error:
            return respond(400, {"error": str(error)})
        except OSError:
            return respond(503, {"error": "The publish could not be confirmed. Check the live content before retrying."})
        return respond(200, store.with_replies(published))

    def config_request(self, route, query, with_body=True):
        """POST /internal/console/config/<collection>/<id>

        Body: {"fields": {...}, "actor": "...", "dryRun": false}. The id is
        percent-encoded by the caller, because a group JID carries an "@".

        This checks only that the request has a shape worth forwarding. What a
        legal value is, and whether the change would stop a group being
        advertised to, is console-write's judgement -- it has the bot's own
        validator and this process does not."""
        if query:
            self.send_any(400, b'{"error":"Config routes take no query parameters."}',
                          with_body)
            return
        if not (os.environ.get(WRITE_KEY_VAR) or "").strip():
            # The key is the capability. Without it the route is honest about why
            # rather than pretending it does not exist, because an operator who
            # has just set a token needs to know what else is missing.
            self.send_any(503, b'{"error":"Operator-config writes are not enabled '
                               b'on this gateway."}', with_body)
            return
        # The route is settled before the body is looked at, so "no such
        # document" and "that change is not a change" cannot answer alike.
        parts = route.split("/")
        is_batch = route == "config/batch/groups"
        try:
            doc_id = unquote(parts[2]) if len(parts) == 3 else ""
        except UnicodeError:
            doc_id = ""
        if not is_batch and not (len(parts) == 3 and parts[0] == "config"
                and parts[1] in CONFIG_COLLECTIONS and DOC_ID_RE.match(doc_id)):
            self.send_any(404, b'{"error":"not found"}', with_body)
            return

        # Only campaigns carry a large field -- captions, which the bot's own
        # validator bounds at 60 KiB. The other collections hold scalars and
        # short strings, so they keep the tighter envelope rather than
        # inheriting the room captions need.
        roomy = is_batch or parts[1] == "campaigns"
        try:
            size = int(self.headers.get("Content-Length") or "0")
            if self.headers.get("Transfer-Encoding") or not 0 < size <= (64 * 1024 if roomy else 2048):
                raise ValueError()
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                raise ValueError()
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError()
            if set(payload) - ({"changes", "actor", "dryRun"} if is_batch else {"fields", "delete", "reason", "actor", "dryRun", "expectedRevision"}):
                raise ValueError()
            # Exactly one operation: change named fields, or delete the document.
            # Which collections may be deleted, and what a legal reason is, is
            # console-write's call; this only refuses a request with no clear verb.
            if is_batch and (not isinstance(payload.get("changes"), list) or not 1 <= len(payload["changes"]) <= 100):
                raise ValueError()
            if not is_batch and ("fields" in payload) == ("delete" in payload):
                raise ValueError()
            if "fields" in payload and not isinstance(payload["fields"], dict):
                raise ValueError()
            if "delete" in payload and payload["delete"] is not True:
                raise ValueError()
        except (ValueError, TypeError, UnicodeError):
            self.send_any(400, b'{"error":"Invalid config change."}', True)
            return

        request = {"collection": "groups"} if is_batch else {"collection": parts[1], "id": doc_id}
        for name in ("fields", "delete", "reason", "actor", "dryRun", "changes", "expectedRevision"):
            if name in payload:
                request[name] = payload[name]

        bridge = self.server.console["bridge"]
        if not request.get("dryRun"):
            bridge.invalidate()
        status, body = self.server.console["writes"].run(request)
        # A change the caller can see means every cached read of it is wrong. An
        # uncertain write may still have landed, so clear on failure too.
        bridge.invalidate(config=not request.get("dryRun"))
        # A group write can change how many groups a campaign posts to, and its
        # run timeout follows that count (console_campaigns.sync_run_timeouts),
        # so it wakes the reconciler just as a campaign write does.
        if (status == 200 and request["collection"] in ("campaigns", "groups") and not request.get("dryRun")
                and self.server.console.get("reconcileWake") is not None):
            self.server.console["reconcileWake"].set()
        self.send_any(status, body, with_body)

    def campaign_create_request(self, split, delete_slug=None):
        if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
            self.send_any(401, b'{"error":"unauthorized"}', True)
            return
        if not (os.environ.get(WRITE_KEY_VAR) or "").strip():
            self.send_any(503, b'{"error":"Campaign writes are not enabled."}', True)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if split.query or not 0 < length <= 60 * 1024 or self.headers.get("Transfer-Encoding"):
                raise ValueError("invalid request size")
            if self.headers.get_content_type() != "application/json":
                raise ValueError("use application/json")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete request")
            request = json.loads(raw)
            if not isinstance(request, dict) or "reconcile" in request or "delete" in request:
                raise ValueError("invalid campaign request")
        except (ValueError, TypeError):
            self.send_any(400, b'{"error":"Invalid campaign creation request."}', True)
            return
        if delete_slug is not None:
            if set(request) - {"actor"}:
                self.send_any(400, b'{"error":"Invalid campaign deletion request."}', True)
                return
            request = {"delete": delete_slug, **request}
        bridge = self.server.console["bridge"]
        bridge.invalidate()
        status, body = self.server.console["campaigns"].run(request)
        bridge.invalidate()
        if delete_slug is not None and self.server.console.get("reconcileWake") is not None:
            self.server.console["reconcileWake"].set()
        self.send_any(status, body, True)

    def schedule_request(self, split):
        if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
            self.send_any(401, b'{"error":"unauthorized"}', True)
            return
        if not (os.environ.get(WRITE_KEY_VAR) or "").strip():
            self.send_any(503, b'{"error":"Schedule writes are not enabled."}', True)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if split.query or not 0 < size <= 60 * 1024 or self.headers.get("Transfer-Encoding"):
                raise ValueError()
            if self.headers.get_content_type() != "application/json":
                raise ValueError()
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError()
            request = json.loads(raw)
            if not isinstance(request, dict) or set(request) - {"changes", "date", "timezone", "actor", "operationId"}:
                raise ValueError()
        except (ValueError, TypeError):
            self.send_any(400, b'{"error":"Invalid schedule change."}', True)
            return
        bridge = self.server.console["bridge"]
        bridge.invalidate()
        status, body = self.server.console["schedules"].run(request)
        bridge.invalidate()
        # Unknown outcomes can also have committed desired state.
        if self.server.console.get("reconcileWake") is not None:
            self.server.console["reconcileWake"].set()
        self.send_any(status, body, True)

    def group_action_request(self, route, query, with_body=True, *, removal=False):
        """Validate the envelope before handing a volume action to the bridge."""
        if query:
            self.send_any(400, b'{"error":"Group action routes take no query '
                               b'parameters."}', with_body)
            return
        if (os.environ.get(GROUP_ACTIONS_VAR) or "").strip() == "0":
            self.send_any(503, b'{"error":"Group actions are switched off on this '
                               b'gateway."}', with_body)
            return
        parts = route.split("/")
        try:
            doc_id = unquote(parts[1]) if len(parts) == 3 else ""
        except UnicodeError:
            doc_id = ""
        if removal:
            self.send_any(410, b'{"error":"Discovery defines the roster. Reset settings or leave the WhatsApp group instead."}', with_body)
            return
        operation = "actions"
        if not (len(parts) == 3 and parts[0] == "groups" and parts[2] == operation
                and DOC_ID_RE.match(doc_id)):
            self.send_any(404, b'{"error":"not found"}', with_body)
            return

        try:
            size = int(self.headers.get("Content-Length") or "0")
            if self.headers.get("Transfer-Encoding") or not 0 < size <= 2048:
                raise ValueError()
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                raise ValueError()
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError()
            if removal:
                if set(payload) != {"observedThrough"} or not isinstance(payload["observedThrough"], str):
                    raise ValueError()
            else:
                if set(payload) - GROUP_ACTION_KEYS:
                    raise ValueError()
                for name in ("leave", "clearRecords"):
                    if name in payload and not isinstance(payload[name], bool):
                        raise ValueError()
                if not (payload.get("leave") or payload.get("clearRecords")):
                    raise ValueError()
        except (ValueError, TypeError, UnicodeError):
            self.send_any(400, b'{"error":"Invalid group action."}', True)
            return

        status, body = self.server.console["actions"].run({"jid": doc_id, **payload})
        self.server.console["bridge"].invalidate(config=False)
        self.send_any(status, body, with_body)

    def group_join_request(self, query):
        if query:
            self.send_any(400, b'{"error":"Group join takes no query parameters."}', True)
            return
        if (os.environ.get(GROUP_ACTIONS_VAR) or "").strip() == "0":
            self.send_any(503, b'{"error":"Group actions are switched off on this gateway."}', True)
            return
        try:
            size = int(self.headers.get("Content-Length") or "0")
            if self.headers.get("Transfer-Encoding") or not 0 < size <= 2048:
                raise ValueError()
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                raise ValueError()
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict) or set(payload) != {"account", "inviteLink", "requestId", "actor"}:
                raise ValueError()
            if not all(isinstance(value, str) for value in payload.values()):
                raise ValueError()
        except (ValueError, TypeError, UnicodeError):
            self.send_any(400, b'{"error":"Invalid group join request."}', True)
            return
        # A fresh gateway read, not the display roster or the read cache.
        status, body = self.server.console["accounts"].run({"action": "list"})
        if status != 200:
            self.send_any(status, body, True)
            return
        try:
            line = next((line for line in json.loads(body)["accounts"] if line.get("id") == payload["account"]), None)
            active = line and all(line.get(key) is True for key in ("enabled", "linked", "running", "connected"))
        except (ValueError, KeyError, TypeError):
            active = False
        if not active:
            self.send_any(409, b'{"error":"This line is no longer active and connected."}', True)
            return
        status, body = self.server.console["joins"].run(payload)
        self.send_any(status, body, True)

    def do_POST(self):
        split = urlsplit(self.path)
        if split.path == PREFIX + "groups/join":
            if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
                self.send_any(401, b'{"error":"unauthorized"}', True)
                return
            # Membership requests do not write configuration or fence the index.
            self.group_join_request(split.query)
            return
        if split.path.startswith(PREFIX + "groups/") and split.path.endswith("/remove-discovery"):
            if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
                self.send_any(401, b'{"error":"unauthorized"}', True)
                return
            self.group_action_request(split.path[len(PREFIX):], split.query, removal=True)
            return
        if split.path in (PREFIX + "customer-bot", PREFIX + "customer-bot/replies"):
            if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
                self.send_any(401, b'{"error":"unauthorized"}', True)
                return
            # This copy is on the volume and has no effect on the Firestore index.
            self.customer_bot_request(split.query, "POST", route=split.path[len(PREFIX):])
            return
        if split.path == PREFIX + "facebook":
            if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
                self.send_any(401, b'{"error":"unauthorized"}', True)
                return
            self.facebook_request(split.query)
            return
        if split.path == PREFIX + "telegram":
            if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
                self.send_any(401, b'{"error":"unauthorized"}', True)
                return
            self.telegram_request(split.query)
            return
        live = self.server.console.get("live")
        if live is not None:
            live.begin_write()
        try:
            return self._do_POST()
        finally:
            live = self.server.console.get("live")
            if live is not None:
                live.fence()

    def _do_POST(self):
        split = urlsplit(self.path)
        deletion = re.fullmatch(re.escape(PREFIX) + r"campaigns/([a-z0-9][a-z0-9-]{0,63})/delete", split.path)
        if deletion:
            self.campaign_create_request(split, deletion.group(1))
            return
        if split.path == PREFIX + "schedule":
            self.schedule_request(split)
            return
        if split.path == PREFIX + "campaigns/create":
            self.campaign_create_request(split)
            return
        if split.path.startswith(PREFIX + "config/"):
            if not authorized(self.headers.get("Authorization"),
                              self.server.console["token"]):
                self.send_any(401, b'{"error":"unauthorized"}', True)
                return
            self.config_request(split.path[len(PREFIX):], split.query)
            return
        if split.path.startswith(PREFIX + "groups/"):
            if not authorized(self.headers.get("Authorization"),
                              self.server.console["token"]):
                self.send_any(401, b'{"error":"unauthorized"}', True)
                return
            self.group_action_request(split.path[len(PREFIX):], split.query)
            return
        if not split.path.startswith(PREFIX + "accounts"):
            self.refuse_other_methods()
            return
        if not authorized(self.headers.get("Authorization"), self.server.console["token"]):
            self.send_any(401, b'{"error":"unauthorized"}', True)
            return
        self.account_request(split.path[len(PREFIX):], split.query, "POST")

    def campaign_click_redirect(self, link_id, with_body):
        store = self.server.console["campaignClicks"]
        try:
            destination = store.destination(link_id) if campaign_clicks.LINK_ID.fullmatch(link_id) else None
        except (OSError, sqlite3.Error) as exc:
            log("campaign click destination unavailable (%s)" % type(exc).__name__)
            self.send_any(503, b'{"error":"Campaign link unavailable."}', with_body)
            return
        if destination is None:
            self.send_any(404, b'{"error":"not found"}', with_body)
            return
        if with_body and not campaign_clicks.is_preview(self.headers):
            try:
                store.increment(link_id)
            except (OSError, sqlite3.Error) as exc:
                log("campaign click increment unavailable (%s)" % type(exc).__name__)
        self.send_any(302, b"", with_body, headers=(("Location", destination),
                                                   ("Referrer-Policy", "no-referrer")))

    def release_window_report(self, query, with_body):
        """Whether this bot may be restarted now without cutting a campaign off.

        The operator console asks before it rolls a new image out to this bot,
        and deploys only on ``quiet``. It is this bot's own campaigns, read
        through the same bridge as ``campaigns``, and the same arithmetic as
        the gateway's release gate (``release_window.py``). A list it cannot
        read is a 503, never a quiet answer: whoever asked must not restart a
        bot that could not see its own schedule."""
        def respond(status, payload):
            self.send_any(status, json.dumps(payload).encode("utf-8"), with_body)

        if query:
            return respond(400, {"error": "The release window takes no query parameters."})
        status, body = self.server.console["bridge"].run(["campaigns"])
        if status != 200:
            return respond(503, {"error": "The campaign list could not be read, so a restart cannot be judged safe."})
        try:
            rows = gateway_campaigns.parse(body.decode("utf-8", "replace"), allow_empty=True)
            answer = release_window.window(rows, datetime.datetime.now(datetime.timezone.utc))
        except (gateway_campaigns.Unavailable, ValueError, KeyError) as exc:
            log("release window: %s" % exc)
            return respond(503, {"error": "The campaign list could not be judged, so a restart cannot be judged safe."})
        return respond(200, answer)

    def campaign_click_report(self, query, with_body):
        fields = parse_qs(query, keep_blank_values=True)
        slugs = fields.get("slug", [])
        if query and (set(fields) != {"slug"} or len(slugs) != 1 or not SLUG_RE.fullmatch(slugs[0])):
            self.send_any(400, b'{"error":"Use one valid campaign slug, or omit it for totals."}', with_body)
            return
        try:
            clicks = self.server.console["campaignClicks"]
            payload = clicks.report(slugs[0]) if slugs else clicks.totals()
        except (OSError, sqlite3.Error) as exc:
            log("campaign click report unavailable (%s)" % type(exc).__name__)
            self.send_any(503, b'{"error":"Campaign click counts are unavailable."}', with_body)
            return
        self.send_any(200, json.dumps(payload).encode(), with_body)

    def respond(self, with_body):
        config = self.server.console
        split = urlsplit(self.path)

        # Read-only means no request ever carries a body, so refuse one rather
        # than read it. A length we cannot parse is refused the same way.
        try:
            declared = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            declared = -1
        if declared != 0 or self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            self.send_any(400, b'{"error": "unexpected request body"}', with_body)
            return

        if split.path.startswith("/go/"):
            self.campaign_click_redirect(split.path[len("/go/"):], with_body)
            return

        if not split.path.startswith(PREFIX):
            self.send_any(404, b'{"error": "not found"}', with_body)
            return
        route = split.path[len(PREFIX):]

        if route == "health":
            self.send_any(200, b'{"ok": true}', with_body)
            return

        if not authorized_read(self.headers.get("Authorization"), config, route):
            self.send_any(401, b'{"error": "unauthorized"}', with_body,
                          headers=(("WWW-Authenticate", "Bearer"),))
            return

        if route == "customer-bot":
            self.customer_bot_request(split.query, "GET", with_body)
            return

        if route == "accounts" or route.startswith("accounts/"):
            if not with_body:
                self.send_any(405, b'{"error":"Use GET for account status."}', False)
                return
            self.account_request(route, split.query, "GET", with_body)
            return

        if route == "live/campaign-clicks":
            self.campaign_click_report(split.query, with_body)
            return

        if route == "release-window":
            self.release_window_report(split.query, with_body)
            return

        if route.startswith("live/"):
            view = route[5:]
            if view not in ("groups", "campaigns", "schedule", "settings", "lines", "metrics", "discoveries", "navigation", "campaign", "captions", "detail", "preview", "group", "status"):
                self.send_any(404, b'{"error":"Unknown live view."}', with_body)
                return
            try:
                live_views(config)
                payload = config["live"].handle(view, split.query)
                self.send_any(200, json.dumps(payload).encode(), with_body)
            except ValueError:
                self.send_any(400, b'{"error":"Invalid live-view query."}', with_body)
            except Exception:
                self.send_any(503, b'{"error":"Live view is synchronizing or unavailable. Previous data is retained."}', with_body,
                              headers=(("Retry-After", "5"),))
            return

        try:
            args = plan(route, split.query)
        except Refuse as exc:
            self.send_any(exc.status, exc.body, with_body)
            return

        status, body = config["bridge"].run(args)
        headers = (("Retry-After", "1"),) if status == 503 else ()
        self.send_any(status, body, with_body, headers=headers)


class Refuse(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.body = json.dumps({"error": message}).encode("utf-8")


def plan(route, query):
    """Map a validated route and query onto console-read arguments."""
    parts = route.split("/")
    if parts[0] in DATA_ROUTES and len(parts) == 1:
        args = [parts[0]]
    elif parts[0] in ("preview", "captions", "campaign", "campaign-state", "campaign-groups") and len(parts) == 2:
        if not SLUG_RE.match(parts[1]):
            raise Refuse(404, "not found")
        args = [parts[0], parts[1]]
    elif parts[0] in ("group", "groups-by-id") and len(parts) == 2:
        jid = unquote(parts[1])
        jids = jid.split(",") if parts[0] == "groups-by-id" else [jid]
        if not 1 <= len(jids) <= 100 or any(not DOC_ID_RE.match(item) or not item.endswith("@g.us") for item in jids):
            raise Refuse(404, "not found")
        args = [parts[0], jid]
    else:
        raise Refuse(404, "not found")

    fields = parse_qs(query, keep_blank_values=True)
    unknown = sorted(set(fields) - {"date", "fresh"})
    if unknown:
        raise Refuse(400, "unsupported query parameter: %s" % ", ".join(unknown))
    dates = fields.get("date") or []
    if len(dates) > 1:
        raise Refuse(400, "date may only be given once")
    if dates:
        if not DATE_RE.match(dates[0]):
            raise Refuse(400, "date wants YYYY-MM-DD")
        args += ["--date", dates[0]]
    if "fresh" in fields:
        if fields["fresh"] != ["1"]:
            raise Refuse(400, "fresh must be given once with value 1")
        args += ["--fresh-config"]
    return args


def timeout_sync_due(woken, synced_at, now, interval=TIMEOUT_SYNC_SECONDS):
    """Whether this reconciler pass re-derives the run timeouts (see
    ``TIMEOUT_SYNC_SECONDS``): a write woke it, none has succeeded since the
    start, or the last one is ``interval`` old."""
    return bool(woken) or synced_at is None or now - synced_at >= interval


def authorized(header, token):
    presented = ""
    if header:
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "bearer":
            presented = value.strip()
    # Compare even when nothing was presented, so a missing header and a wrong
    # one cost the same.
    return hmac.compare_digest(presented.encode("utf-8"), token.encode("utf-8"))


def authorized_read(header, config, route):
    """The full token on any read, or the gate token on a route it is scoped to."""
    if authorized(header, config["token"]):
        return True
    gate = config.get("gateToken") or ""
    return bool(gate) and route in GATE_ROUTES and authorized(header, gate)


def live_views(config):
    with config["liveLock"]:
        if config.get("live") is None:
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(config["bridge"].path)), "lib"))
            from console_live_api import LiveViews
            config["live"] = LiveViews(config["bridge"].path)
        return config["live"]


def build_server(bind, port, token, bridge_path, write_path=None,
                 action_path=None, gate_token=None, **kwargs):
    if len(token or "") < MIN_TOKEN_LENGTH:
        raise ValueError(
            "CONSOLE_API_TOKEN must be at least %d characters" % MIN_TOKEN_LENGTH)
    if gate_token:
        if len(gate_token) < MIN_TOKEN_LENGTH:
            raise ValueError(
                "%s must be at least %d characters" % (GATE_TOKEN_VAR, MIN_TOKEN_LENGTH))
        if hmac.compare_digest(gate_token.encode("utf-8"), token.encode("utf-8")):
            # Copying CONSOLE_API_TOKEN into the gate variable would hand the
            # read-scoped holder every write route; refuse rather than pretend.
            raise ValueError("%s must differ from CONSOLE_API_TOKEN" % GATE_TOKEN_VAR)
    server = ThreadingHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    close_server = server.server_close
    def close():
        server.console["accounts"].close()
        if server.console.get("live") is not None:
            server.console["live"].close()
        close_server()
    server.server_close = close
    server.console = {"live": None, "liveLock": threading.Lock(), "token": token,
                      "gateToken": gate_token or "", "bridge": Bridge(bridge_path, **kwargs),
                      "accounts": AccountControls(),
                      "joins": WriteBridge(_volume_bin("console-group-join"),
                                           label=lambda request: "group join/%s" % request.get("account")),
                      "campaignClicks": campaign_clicks.ClickStore(),
                      "writes": WriteBridge(write_path or default_write_bridge()),
                      "schedules": WriteBridge(_volume_bin("console-schedule"), timeout=30),
                      "campaigns": WriteBridge(_volume_bin("console-campaign-create"), timeout=120),
                      "facebook": WriteBridge(_volume_bin("console-facebook"), timeout=FACEBOOK_TIMEOUT_SECONDS,
                                              label=lambda request: "facebook/%s" % request.get("op")),
                      "facebookWrites": WriteBridge(_volume_bin("console-facebook"), timeout=60,
                                                    label=lambda request: "facebook/%s" % request.get("op")),
                      "telegram": WriteBridge(_volume_bin("console-telegram"), timeout=TELEGRAM_TIMEOUT_SECONDS,
                                              label=lambda request: "telegram/%s" % request.get("op")),
                      "telegramWrites": WriteBridge(_volume_bin("console-telegram"), timeout=TELEGRAM_WRITE_TIMEOUT_SECONDS,
                                                    label=lambda request: "telegram/%s" % request.get("op")),
                      "telegramReads": WriteBridge(_volume_bin("console-telegram"), timeout=TELEGRAM_READ_TIMEOUT_SECONDS,
                                                   label=lambda request: "telegram/%s" % request.get("op")),
                      "actions": WriteBridge(
                          action_path or default_action_bridge(),
                          label=lambda request: "groups/%s" % request.get("jid"))}
    server.console["schedules"].lock = server.console["writes"].lock
    server.console["campaigns"].lock = server.console["writes"].lock
    server.console["facebookWrites"].lock = server.console["writes"].lock
    server.console["telegramWrites"].lock = server.console["writes"].lock
    return server


def main():
    token = os.environ.get("CONSOLE_API_TOKEN") or ""
    bridge_path = os.environ.get("CONSOLE_READ_BIN") or default_bridge()
    bind = os.environ.get("CONSOLE_API_BIND") or DEFAULT_BIND
    try:
        port = int(os.environ.get("CONSOLE_API_PORT") or DEFAULT_PORT)
    except ValueError:
        log("CONSOLE_API_PORT is not a number; refusing to start")
        return 78

    try:
        server = build_server(
            bind, port, token, bridge_path,
            os.environ.get("CONSOLE_WRITE_BIN") or default_write_bridge(),
            os.environ.get("CONSOLE_GROUP_ACTION_BIN") or default_action_bridge(),
            gate_token=os.environ.get(GATE_TOKEN_VAR) or "")
    except ValueError as exc:
        log("%s; refusing to start" % exc)
        return 78
    except OSError as exc:
        log("cannot bind %s:%d (%s); refusing to start" % (bind, port, exc))
        return 78

    try:
        server.console["campaignClicks"].start_daily()
    except (OSError, sqlite3.Error) as exc:
        log("campaign click daily initialization unavailable (%s)" % type(exc).__name__)
    if not os.path.exists(bridge_path):
        log("warning: bridge not found at %s; requests will answer 502" % bridge_path)
    # A durable Firestore desired schedule is retried after API/gateway restart.
    stop_reconcile = threading.Event()
    wake_reconcile = threading.Event()
    server.console["reconcileWake"] = wake_reconcile
    def reconcile_campaigns():
        synced_at = drift_at = None
        retry_at = 0
        reported = None
        while not stop_reconcile.is_set():
            wake_reconcile.clear()
            delay = 300
            try:
                if not (os.environ.get(WRITE_KEY_VAR) or "").strip():
                    wake_reconcile.wait(delay)
                    continue
                live = live_views(server.console)
                index = live.index
                index.on_publish = wake_reconcile.set
                if not index.pinned:
                    index.pin()
                now = time.monotonic()
                if now < retry_at:
                    wake_reconcile.wait(min(300, retry_at - now))
                    continue
                import console_campaigns
                import console_schedule_entries
                if drift_at is None or now - drift_at >= 300:
                    # Inventory and comparisons are local: an unchanged drift
                    # pass never contacts Firestore or opens a transaction.
                    call = console_campaigns.GatewaySnapshot()
                    jobs = call(["list", "--all", "--json"]).get("jobs", [])
                    dirty = [slug for slug, doc in index.scheduler_documents().items()
                             if doc.get("kind") == "console" and not doc.get("deleted")
                             and "scheduleEntries" in doc
                             and not console_schedule_entries.jobs_match(slug, doc, jobs)]
                    dirty += [slug for slug, operation in index.documents("campaign_deletions")
                              if any(job.get("name") in operation.get("jobNames", []) for job in jobs)]
                    if dirty:
                        index.enqueue(dirty)
                    drift_at = now
                work = index.work()
                full = synced_at is None or now - synced_at >= TIMEOUT_SYNC_SECONDS
                if full or work:
                    if full:
                        synced_at = now
                    status, body = server.console["campaigns"].run({
                        "reconcile": True, "full": full, "slugs": [item["slug"] for item in work],
                        "syncTimeouts": full or any(item["timeouts"] for item in work)})
                    result = json.loads(body)
                    processed = set(result.get("processed", []))
                    index.acknowledge([item for item in work if item["slug"] in processed])
                    missing = set(result.get("failed", [])) - {item["slug"] for item in work}
                    if missing:
                        index.enqueue(missing)
                    problems = result.get("scheduleProblems") or []
                    if status != 200 or result.get("pending"):
                        problem = json.dumps(problems or {key: result.get(key) for key in
                            ("error", "code", "quota", "upstreamStatus")}, sort_keys=True)
                        if problem != reported:
                            log("campaign schedule reconciliation pending: %s" % problem)
                        reported = problem
                        details = [item for item in problems if isinstance(item, dict)] + [result]
                        delay = max([60] + [item.get("retryAfterSeconds", 300 if item.get("quota") == "daily" else 60)
                                            for item in details])
                        retry_at = now + delay
                    else:
                        reported = None
                        retry_at = 0
            except Exception as exc:
                problem = type(exc).__name__
                if problem != reported:
                    log("campaign scheduler unavailable (%s); preserving queued work" % problem)
                reported = problem
                delay = 60
                retry_at = time.monotonic() + delay
            wake_reconcile.wait(min(delay, 300))
    threading.Thread(target=reconcile_campaigns, daemon=True).start()
    def random_worker():
        environment = dict(os.environ)
        for key in (WRITE_KEY_VAR, GATE_TOKEN_VAR, "CONSOLE_API_TOKEN", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
            environment.pop(key, None)
        command = [sys.executable, str(Path(bridge_path).with_name("run-random-delivery"))]
        while not stop_reconcile.is_set():
            child = None
            try:
                live_views(server.console).index.pin()
                child = subprocess.Popen(command, env=environment)
                while not stop_reconcile.wait(1) and child.poll() is None:
                    pass
            except Exception as exc:
                log("random delivery worker unavailable (%s)" % type(exc).__name__)
            finally:
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
            stop_reconcile.wait(30)
    threading.Thread(target=random_worker, daemon=True, name="random-delivery").start()
    log("listening on %s:%d, bridge %s" % (bind, port, bridge_path))
    try:
        server.serve_forever()
    finally:
        stop_reconcile.set()
        wake_reconcile.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
    except BaseException as exc:  # never take anything else down with us
        log("fatal: %s: %s" % (type(exc).__name__, exc))
        sys.exit(1)
