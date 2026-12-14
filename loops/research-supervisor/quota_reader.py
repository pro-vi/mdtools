"""A passive read of the Codex subscription quota: one ``account/rateLimits/read`` through a Codex app-server child.

As of Codex 0.162.0 (tag ``rust-v0.162.0``) ``codex app-server --listen stdio://`` speaks newline-delimited JSON-RPC on stdio
(no ``jsonrpc`` member, no Content-Length header). The reader starts the pinned executable with the bound Codex home,
says ``initialize``, ``initialized`` and ``account/rateLimits/read`` and nothing else, and hands ``quota.py`` only the fields
it decodes. It starts no thread or turn, logs in to nothing and buys nothing. It never opens a file in the Codex home, so a
credential there is neither read, hashed nor copied by this process. It keeps no byte of the child's stdout or stderr beyond
what it decodes: stderr goes to the null device, an error response is kept as its numeric code only, and a notification is
dropped. Whatever goes wrong becomes no observation and a fixed reason; nothing here can turn a failure into an allowed read.

``initialize`` and the account bootstrap behind it may make native auth and catalog requests to the backend, and Codex may
refresh its own stored login while it does. "Passive" means no inference and no new login, not a single request.
Calling a reader starts that executable under the account's existing login; this module does not grant the right to.
"""

from __future__ import annotations

from collections import deque
import contextlib
from dataclasses import dataclass, field
from enum import Enum
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Callable, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench.manifest import sha256_file
from bench.process_lifecycle import PhaseTimings, stop_and_reap, wait_for_exit
from quota import RATE_LIMITS_METHOD, RATE_LIMITS_PARAMS, QuotaObservation, QuotaParseError, QuotaRoute, parse_rate_limits_response

if TYPE_CHECKING:
    from control import Binding

READ_TIMEOUT_SECONDS = 300  # startup and read together; a reader may be given less, never more
EXIT_GRACE_SECONDS = 5  # chosen: how long a child told its input has ended may take to exit before its group is stopped
MAX_LINE_BYTES = 1 << 20  # chosen: the rate-limit answer is a few kilobytes; a longer line is not it
MAX_OUTPUT_BYTES = 8 << 20  # chosen: all the child may write before the answer, so a flood of notifications ends the read
CLIENT_NAME = "mdtools-quota-reader"
# Names the exact code that spoke, so a change to this file changes what the backend is told; a number kept by hand would go stale.
READER_REVISION = "r" + sha256_file(Path(__file__))[:12]
APP_SERVER_ARGUMENTS = ("app-server", "--listen", "stdio://")
# The only names a child inherits. No credential is on the list, so an API key in the controller's environment cannot change which
# login the child uses; the Codex home is set explicitly. The marker is an internal Codex 0.162.0 variable that keeps a persisted
# remote-control preference from opening a remote connection for this child.
CHILD_ENVIRONMENT = ("HOME", "USER", "LANG")
REMOTE_CONTROL_OFF = "CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED"
INITIALIZE_ID, READ_ID = 1, 2

# The fields ``quota.parse_rate_limits_response`` reads, level by level. Anything else in an answer (banners, credit details,
# display names, plan names) is dropped before the decoder sees it.
RESPONSE_FIELDS = ("ordinaryUsageAllowed", "accountId")
SNAPSHOT_FIELDS = ("limitId", "rateLimitReachedType")
WINDOW_NAMES = ("primary", "secondary")
WINDOW_FIELDS = ("usedPercent", "windowDurationMins", "resetsAt")
ADMITTED_FIELDS = frozenset((*RESPONSE_FIELDS, "rateLimits", "rateLimitsByLimitId", *SNAPSHOT_FIELDS, *WINDOW_NAMES, *WINDOW_FIELDS))

# Everything this reader may ever write to the child. Each message passes through ``_encode``, which refuses any other method.
SENDABLE_METHODS = frozenset(("initialize", "initialized", RATE_LIMITS_METHOD))


class QuotaReadOutcome(str, Enum):
    OBSERVED = "observed"
    START_FAILED = "start_failed"
    CHILD_EXITED = "child_exited"
    TIMEOUT = "timeout"
    REJECTED = "rejected"
    PROTOCOL = "protocol_violation"
    OVERSIZE = "oversize"
    HOME_MISMATCH = "home_mismatch"
    UNDECODABLE = "undecodable"
    CLOCK = "clock_stepped_back"


@dataclass(frozen=True)
class QuotaRead:
    """One read's result. ``observation`` exists only for ``OBSERVED``; it may still say denied or unknown, which is the decoder's
    to judge. ``error_code`` is the JSON-RPC code of a rejection and never carries the child's text."""

    outcome: QuotaReadOutcome
    observation: QuotaObservation | None = field(default=None, repr=False)  # holds the account id, which stays out of any printed form
    error_code: int | None = None


class _Failure(Exception):
    """Ends a read. It names an outcome and, for a rejection, a code; it never holds what the child wrote."""

    def __init__(self, outcome: QuotaReadOutcome, error_code: int | None = None) -> None:
        super().__init__(outcome.value)
        self.outcome, self.error_code = outcome, error_code


def _encode(message: Mapping[str, object]) -> bytes:
    if message.get("method") not in SENDABLE_METHODS:
        raise ValueError("this reader sends no such message")
    return json.dumps(message, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"


def _refuse_constant(name: str) -> object:
    raise ValueError("a non-finite number")


@dataclass(frozen=True)
class _Response:
    result: object
    error_code: int | None
    rejected: bool


class _Link:
    """Newline-delimited JSON-RPC over a child's pipes, under one deadline for everything it does.

    A line is decoded when it arrives and checked against the requests sent so far, so a response that comes before its request,
    a second response to the same request, or one under another or non-integer id ends the read. A request that the child sends
    ends the read too: a passive reader answers none. Notifications are dropped.
    """

    def __init__(self, process: subprocess.Popen, deadline: float) -> None:
        self._input, self._output, self._deadline = process.stdin.fileno(), process.stdout.fileno(), deadline
        self._selector = selectors.DefaultSelector()
        self._selector.register(self._output, selectors.EVENT_READ)
        self._buffer = bytearray()
        self._total = 0
        self._outstanding: set[int] = set()
        self._arrived: deque[_Response] = deque()

    def __enter__(self) -> _Link:
        return self

    def __exit__(self, *exc: object) -> None:
        self._selector.close()

    def call(self, identifier: int, method: str, params: Mapping[str, object]) -> object:
        """Send one request and return its ``result``. A JSON-RPC error response ends the read, keeping its code."""
        self.send({"id": identifier, "method": method, "params": params})
        while not self._arrived:
            self._fill()
        response = self._arrived.popleft()
        if response.rejected:
            raise _Failure(QuotaReadOutcome.REJECTED, response.error_code)
        return response.result

    def send(self, message: Mapping[str, object]) -> None:
        data = memoryview(_encode(message))
        if "id" in message:
            # A response already in the pipe cannot answer the request we are about to send.
            while self._buffer or self._selector.select(0):
                self._fill()
            self._outstanding.add(message["id"])
        try:
            while data:  # a message is a few hundred bytes, far under a pipe's capacity, so this does not wait on the child
                data = data[os.write(self._input, data):]
        except OSError:
            raise _Failure(QuotaReadOutcome.CHILD_EXITED) from None

    def _fill(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0 or not self._selector.select(remaining):
            raise _Failure(QuotaReadOutcome.TIMEOUT)
        if not self._read_chunk():
            raise _Failure(QuotaReadOutcome.CHILD_EXITED)

    def _read_chunk(self) -> bool:
        chunk = os.read(self._output, 65536)
        if not chunk:
            return False
        self._total += len(chunk)
        self._buffer += chunk
        *lines, rest = bytes(self._buffer).split(b"\n")
        if self._total > MAX_OUTPUT_BYTES or len(rest) > MAX_LINE_BYTES or any(len(line) > MAX_LINE_BYTES for line in lines):
            raise _Failure(QuotaReadOutcome.OVERSIZE)
        self._buffer = bytearray(rest)
        for line in lines:
            response = self._decode(line)
            if response is not None:
                self._arrived.append(response)
        return True

    def finish(self, process: subprocess.Popen) -> None:
        """Check through shutdown, including a second reply split across reads. Notifications remain harmless."""
        with contextlib.suppress(OSError):
            process.stdin.close()
        until = time.monotonic() + EXIT_GRACE_SECONDS
        while (remaining := until - time.monotonic()) > 0 and self._selector.select(remaining):
            if not self._read_chunk():
                with contextlib.suppress(subprocess.TimeoutExpired):
                    wait_for_exit(process, timeout_seconds=max(0, until - time.monotonic()))
                break
        if self._buffer:
            raise _Failure(QuotaReadOutcome.PROTOCOL)

    def _decode(self, line: bytes) -> _Response | None:
        try:
            message = json.loads(line.decode("utf-8"), parse_constant=_refuse_constant)
        except (ValueError, RecursionError):
            raise _Failure(QuotaReadOutcome.PROTOCOL) from None
        if type(message) is not dict:
            raise _Failure(QuotaReadOutcome.PROTOCOL)
        if "method" in message:
            if "id" in message:
                raise _Failure(QuotaReadOutcome.PROTOCOL)
            return None
        identifier = message.get("id")
        if type(identifier) is not int or identifier not in self._outstanding or ("result" in message) == ("error" in message):
            raise _Failure(QuotaReadOutcome.PROTOCOL)
        self._outstanding.discard(identifier)
        if "error" in message:
            error = message["error"]
            code = error.get("code") if type(error) is dict else None
            return _Response(None, code if type(code) is int else None, True)
        return _Response(message["result"], None, False)


def _kept(raw: object, names: tuple[str, ...]) -> object:
    return {name: raw[name] for name in names if name in raw} if isinstance(raw, dict) else raw


def _snapshot(raw: object) -> object:
    if not isinstance(raw, dict):
        return raw
    return {**_kept(raw, SNAPSHOT_FIELDS), **{name: _kept(raw[name], WINDOW_FIELDS) for name in WINDOW_NAMES if name in raw}}


def admitted_fields(result: object) -> object:
    """``result`` reduced to the fields the decoder reads. Values are copied unchanged and none is defaulted, so a missing or null
    permission stays missing or null; whether a shape is acceptable is the decoder's to say."""
    if not isinstance(result, dict):
        return result
    kept = _kept(result, RESPONSE_FIELDS)
    if "rateLimits" in result:
        kept["rateLimits"] = _snapshot(result["rateLimits"])
    if "rateLimitsByLimitId" in result:
        by_id = result["rateLimitsByLimitId"]
        kept["rateLimitsByLimitId"] = {name: _snapshot(snapshot) for name, snapshot in by_id.items()} if isinstance(by_id, dict) else by_id
    return kept


def _initialize_params() -> dict[str, object]:
    """``InitializeParams`` of Codex 0.162.0 (``app-server-protocol/src/protocol/v1.rs``). Explicit gateway sign-in keeps the server from
    opening a browser; no experimental methods and no attestation requests are asked for."""
    return {"clientInfo": {"name": CLIENT_NAME, "title": None, "version": READER_REVISION},
            "capabilities": {"explicitGatewayOauth": True, "experimentalApi": False, "requestAttestation": False}}


def _same_home(reported: object, expected: Path) -> bool:
    return isinstance(reported, str) and os.path.isabs(reported) and os.path.realpath(reported) == os.path.realpath(expected)


def _converse(link: _Link, route: QuotaRoute, codex_home: Path, clock: Callable[[], float]) -> QuotaObservation:
    greeting = link.call(INITIALIZE_ID, "initialize", _initialize_params())
    if not isinstance(greeting, dict):
        raise _Failure(QuotaReadOutcome.PROTOCOL)
    if not _same_home(greeting.get("codexHome"), codex_home):
        raise _Failure(QuotaReadOutcome.HOME_MISMATCH)
    link.send({"method": "initialized"})
    requested_at = clock()  # taken before the request leaves, so the answer is no older than this
    result = link.call(READ_ID, RATE_LIMITS_METHOD, dict(RATE_LIMITS_PARAMS))
    received_at = clock()
    if received_at < requested_at:
        raise _Failure(QuotaReadOutcome.CLOCK)
    try:
        return parse_rate_limits_response(admitted_fields(result), route_id=route.route_id, requested_at=requested_at,
                                          received_at=received_at)
    except QuotaParseError:
        raise _Failure(QuotaReadOutcome.UNDECODABLE) from None


def read_quota(route: QuotaRoute, *, codex: str, codex_home: Path, environment: Mapping[str, str], clock: Callable[[], float] = time.time,
               timeout_seconds: float = READ_TIMEOUT_SECONDS) -> QuotaRead:
    """Read the ordinary-usage permission and rate-limit windows once, for ``route``, from the Codex at ``codex``."""
    deadline = time.monotonic() + timeout_seconds
    try:
        process = subprocess.Popen([codex, *APP_SERVER_ARGUMENTS], cwd=os.sep, env=dict(environment), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError):
        return QuotaRead(QuotaReadOutcome.START_FAILED)
    try:
        with _Link(process, deadline) as link:
            observation = _converse(link, route, codex_home, clock)
            link.finish(process)
        return QuotaRead(QuotaReadOutcome.OBSERVED, observation)
    except _Failure as failure:
        return QuotaRead(failure.outcome, error_code=failure.error_code)
    finally:
        stop_and_reap(process, PhaseTimings())


class PassiveQuotaReader:
    """``Ports.quota`` for a real launch: ``reader(route)`` is the observation or None. Each call starts its own child and nothing
    persists between calls; there is no retry and no reconnect. ``last`` holds the latest read's outcome for the caller's record."""

    def __init__(self, *, codex: str, codex_home: Path, source_environment: Mapping[str, str] | None = None,
                 clock: Callable[[], float] = time.time, timeout_seconds: float = READ_TIMEOUT_SECONDS) -> None:
        if not os.path.isabs(codex) or not os.path.isabs(codex_home):
            raise ValueError("the Codex executable and home are absolute paths")
        if not 0 < timeout_seconds <= READ_TIMEOUT_SECONDS:
            raise ValueError(f"the read is bounded by {READ_TIMEOUT_SECONDS} seconds")
        self._codex, self._home, self._source = codex, Path(codex_home), source_environment
        self._clock, self._timeout = clock, timeout_seconds
        self.last: QuotaRead | None = None

    @classmethod
    def for_binding(cls, binding: Binding, **options: object) -> PassiveQuotaReader:
        """A reader for the Codex executable and home a controller binding names."""
        return cls(codex=binding.codex, codex_home=binding.codex_home, **options)

    def _environment(self) -> dict[str, str]:
        source = os.environ if self._source is None else self._source
        return {**{name: source[name] for name in CHILD_ENVIRONMENT if name in source}, "PATH": "/usr/bin:/bin",
                "CODEX_HOME": str(self._home), REMOTE_CONTROL_OFF: "1"}

    def read_report(self) -> dict[str, object] | None:
        """Why the latest read observed nothing, or None when it observed something or no read was made."""
        if self.last is None or self.last.observation is not None:
            return None
        return {"outcome": self.last.outcome.value, "error_code": self.last.error_code}

    def __call__(self, route: QuotaRoute) -> QuotaObservation | None:
        self.last = read_quota(route, codex=self._codex, codex_home=self._home, environment=self._environment(), clock=self._clock,
                               timeout_seconds=self._timeout)
        return self.last.observation
