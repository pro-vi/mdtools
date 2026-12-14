"""Durable run records and the stop path.

A run's directory holds write-once records: the admission claim, a chain of outcomes and a stop latch. This module holds
those records, the store that keeps them and everything a stop needs. It imports neither ``bench.harness`` nor
``bench.research``, so a fault in the launch controller (``control.py``) cannot take the stop path with it:
``python records.py stop`` latches a stop, ends the run's owned processes by identity and records the run as stopped.

Limits marked "chosen" are this module's own bounds, not measurements and not constants of another module.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal
from enum import Enum
import fcntl
import hashlib
from importlib import import_module
import math
import os
from pathlib import Path
import signal
import stat
import struct
import subprocess
import sys
import time
from typing import Callable, ContextManager, Iterable, Iterator, Mapping, Protocol, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import usage
from bench.claude_shell import (ContainmentError, OWNED_PROCESS_STOP_TIMEOUT_SECONDS, ProcessIdentity, ProcessState,
                                _session_members, _signal_identity, process_state)
from bench.manifest import canonical_json, sha256_file, sha256_text
from bench.process_lifecycle import _descendants
from bench.stats import LABELS, ROUTES
from bench.trial_records import SCHEMA, RecordIntegrityError, decode_record_json, require_digest

STUDY_SLOTS = 10  # proposal slots per study
MAX_DETAIL_IDENTIFIERS = 100  # chosen: a refusal names at most this many safe identifiers
# Why a run was stopped. An agent may name any of the first four; the controller writes the others.
STOP_REASONS = ("suspected_evaluator_defect", "brief_contract_conflict", "scope_insufficient", "agent_stop")
CONTROLLER_STOP_REASONS = ("identity_changed", "preparation_failed", "preparation_interrupted", "supervisor_restart",
                           "advance_interrupted", "advance_unreadable", "receipt_invalid")
HOLD_PREFIX = "hold:"  # a stop caused by a hold of the research controller is ``hold:<code>``
OWNERSHIP = ("unchecked", "clean", "fault")
FORECASTS = ("inside", "outside", "unknown")
FALSIFIER_RESULTS = ("true", "false", "unknown")
# Process status values of macOS 26.7.1 ``proc_pidinfo`` (sys/proc.h SSTOP, SZOMB). ``bench/claude_shell.py`` compares the
# same two values as bare numbers.
SSTOP = 4
SZOMB = 5
POLL_SECONDS = 0.05  # chosen: how often a wait looks again
Record = Mapping[str, object]  # a decoded JSON object
# Everything a check against the outside world may raise when it cannot be completed: the answer is then "unavailable".
UNAVAILABLE = (RecordIntegrityError, OSError, ValueError, KeyError, TypeError, ContainmentError, subprocess.SubprocessError)


def jsonable(value: object) -> object:
    """``value`` as plain JSON data: dataclasses by field, paths and decimals as text."""
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: jsonable(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Mapping):
        return {key: jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [jsonable(item) for item in value]
    if isinstance(value, Enum):
        return value.value
    return str(value) if isinstance(value, (Path, Decimal)) else value


def digest(value: object) -> str:
    return sha256_text(canonical_json(jsonable(value)))


def bytes_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value: object) -> bytes:
    return (canonical_json(jsonable(value)) + "\n").encode()


def make(cls: type, raw: object, what: str, **decoders: Callable[[object], object]) -> object:
    """``cls`` built from a record whose keys are exactly its fields. ``decoders`` map a field's JSON form to its value
    (lists to tuples, nested records, enums). A fault in any of them is a ``RecordIntegrityError``."""
    names = [item.name for item in fields(cls)]
    if type(raw) is not dict or set(raw) != set(names):
        raise RecordIntegrityError(f"{what}: missing or unknown fields")
    try:
        return cls(**{name: decoders[name](raw[name]) if name in decoders else raw[name] for name in names})
    except RecordIntegrityError:
        raise
    except (ValueError, TypeError, ArithmeticError, ContainmentError) as error:
        raise RecordIntegrityError(f"{what}: invalid value") from error


def sequence(item: Callable[[object], object] | None = None) -> Callable[[object], tuple[object, ...]]:
    """A decoder for a JSON list, as a tuple whose elements ``item`` decodes."""
    def decode(raw: object) -> tuple[object, ...]:
        if type(raw) is not list:
            raise RecordIntegrityError("a list was expected")
        return tuple(raw if item is None else map(item, raw))
    return decode


def nested(cls: type, what: str) -> Callable[[object], object]:
    """A decoder for a field holding one ``cls`` record."""
    def decode(raw: object) -> object:
        return make(cls, raw, what)
    return decode


def optional(item: Callable[[object], object]) -> Callable[[object], object]:
    def decode(raw: object) -> object:
        return None if raw is None else item(raw)
    return decode


def text(value: object, what: str, *, limit: int = 512, empty: bool = False) -> str:
    if (type(value) is not str or (not value and not empty) or len(value) > limit or "\0" in value or
            any(ord(character) < 32 and character not in "\n\t" for character in value)):
        raise RecordIntegrityError(f"{what}: expected bounded text")
    return value


def integer(value: object, what: str, *, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise RecordIntegrityError(f"{what}: expected an integer in range")
    return value


def stamp(value: object, what: str) -> float:
    """A time in seconds since the epoch."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise RecordIntegrityError(f"{what}: expected a finite, nonnegative time")
    return float(value)


def choice(value: object, choices: Sequence[str], what: str) -> str:
    if type(value) is not str or value not in choices:
        raise RecordIntegrityError(f"{what}: outside the frozen vocabulary")
    return value


def hex_digest(value: object, what: str) -> str:
    require_digest(value, what)
    return value


def fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def assert_no_symlinks(path: Path) -> None:
    if any(component.is_symlink() for component in (*reversed(path.parents), path)):
        raise RecordIntegrityError("symlink component in a record path")


def private_directory(directory: Path) -> None:
    """Create ``directory`` and its missing ancestors, each readable by this user only. ``mkdir(parents=True)`` would
    give the ancestors the umask's permissions; this creates each component with the mode, as ``harness._write_private``."""
    for component in (*reversed(directory.parents), directory):
        if not component.exists():
            component.mkdir(mode=0o700, exist_ok=True)


@dataclass(frozen=True)
class Written:
    created: bool  # False: identical content was already there
    sha256: str


def _temporary_beside(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")


def _write_temporary(temporary: Path, chunks: Iterable[bytes], mode: int) -> str:
    """Write ``chunks`` to the new file ``temporary`` and flush them to disk; returns the SHA-256 of what was written."""
    hasher = hashlib.sha256()
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as handle:
        for chunk in chunks:
            hasher.update(chunk)
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    return hasher.hexdigest()


def write_once(path: Path, content: bytes | Iterable[bytes], *, mode: int = 0o600) -> Written:
    """Create ``path`` whole, atomically and durably; identical content already there is a success and different content a
    refusal. ``content`` may be a stream of chunks, so a large file is never held in memory."""
    chunks = (content,) if isinstance(content, bytes) else content
    private_directory(path.parent)
    temporary = _temporary_beside(path)
    try:
        written = _write_temporary(temporary, chunks, mode)
        try:
            os.link(temporary, path)
        except FileExistsError:
            if sha256_file(path) != written:
                raise RecordIntegrityError("conflicting immutable record") from None
            return Written(False, written)
    finally:
        temporary.unlink(missing_ok=True)
    fsync_directory(path.parent)
    return Written(True, written)


def replace_file(path: Path, data: bytes, *, mode: int = 0o644) -> None:
    """Put ``data`` at ``path`` whole and durably, replacing what is there: a reader holds the old file or the new one."""
    temporary = _temporary_beside(path)
    try:
        _write_temporary(temporary, (data,), mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    fsync_directory(path.parent)


class NotRegularFile(OSError):
    """``open_regular`` opened something that is not a regular file."""


def open_regular(path: str | Path, *, dir_fd: int | None = None) -> tuple[int, os.stat_result]:
    """Open ``path`` (or the name ``path`` in the directory ``dir_fd``) for reading, without following a link, without blocking on a
    pipe and without leaving the descriptor to a child process; returns the descriptor and its status. A pipe, socket, directory
    or device is refused with ``NotRegularFile`` (the descriptor is closed); a link, or a path that cannot be opened, with the
    ``OSError`` of ``open``. The caller closes the descriptor."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        raise NotRegularFile(f"{path}: not a regular file")
    return descriptor, info


def read_checked(path: Path) -> bytes:
    assert_no_symlinks(path)
    if not path.is_file():
        raise RecordIntegrityError("missing record")
    return path.read_bytes()


def load(path: Path) -> object:
    return decode_record_json(read_checked(path))


@contextmanager
def try_flock(path: Path, *, create: bool = True) -> Iterator[bool]:
    """Take an exclusive, non-blocking lock on ``path`` for the duration; yield whether it was taken. A path that does not
    exist and is not to be created has nothing to contend for, so it counts as taken."""
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT if create else os.O_RDONLY, 0o600)
    except FileNotFoundError:
        yield True
        return
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            taken = True
        except BlockingIOError:
            taken = False
        yield taken
    finally:
        os.close(descriptor)


@contextmanager
def lock(path: Path, reason: Refusal) -> Iterator[None]:
    """A lock whose second holder is refused, never queued."""
    private_directory(path.parent)
    with try_flock(path) as taken:
        if not taken:
            raise Refused(reason)
        yield


@contextmanager
def lock_or_none(path: Path) -> Iterator[bool]:
    private_directory(path.parent)
    with try_flock(path) as taken:
        yield taken


def lock_held(path: Path) -> bool:
    """Whether another process holds ``path``'s lock, read without creating the file."""
    with try_flock(path, create=False) as taken:
        return not taken


class Outcome(str, Enum):
    """The closed set of launch outcomes. A consumer decodes this type, not a copy of the words."""

    REFUSED_BEFORE_START = "refused_before_start"
    AWAITING_GOAL = "awaiting_goal"
    AWAITING_PREFLIGHT = "awaiting_preflight"
    ACTIVE = "active"
    STOPPED = "stopped"
    CLOSED = "closed"


# The outcomes of a run that has been admitted and is not over: its session may still act.
OPEN_OUTCOMES = (Outcome.AWAITING_GOAL, Outcome.AWAITING_PREFLIGHT, Outcome.ACTIVE)

TRANSITIONS: Mapping[Outcome | None, set[Outcome]] = {
    None: {Outcome.AWAITING_GOAL, Outcome.STOPPED},
    Outcome.AWAITING_GOAL: {Outcome.AWAITING_PREFLIGHT, Outcome.STOPPED},
    Outcome.AWAITING_PREFLIGHT: {Outcome.ACTIVE, Outcome.STOPPED},
    Outcome.ACTIVE: {Outcome.ACTIVE, Outcome.STOPPED, Outcome.CLOSED},
    Outcome.STOPPED: {Outcome.CLOSED},
    Outcome.CLOSED: set(),
}


class Refusal(str, Enum):
    REQUEST_INVALID = "request_invalid"
    BINDING_MISMATCH = "binding_mismatch"
    STUDY_MISMATCH = "study_mismatch"
    SLOT_CONSUMED = "slot_consumed"
    AUTHORITY_INVALID = "authority_invalid"
    AUTHORITY_USED = "authority_used"
    AUTHORITY_EXPIRED = "authority_expired"
    IDENTITY_CHANGED = "identity_changed"
    SOURCE_MISMATCH = "source_mismatch"
    CONTROLLER_SOURCE_MISMATCH = "controller_source_mismatch"
    TEXT_TARGET_MISMATCH = "text_target_mismatch"
    REPEAT_UNLABELLED = "repeat_unlabelled"
    REPEAT_LABEL_UNMATCHED = "repeat_label_unmatched"
    PRIOR_RESULTS_MISMATCH = "prior_results_mismatch"
    ROOT_NOT_FRESH = "root_not_fresh"
    ROOT_OUTSIDE_RUNS = "root_outside_runs"
    BUILD_JOBS_UNBOUNDED = "build_jobs_unbounded"
    ACCOUNTING_UNRESOLVED = "accounting_unresolved"
    ACCOUNTING_STALE = "accounting_stale"
    SETTLEMENT_UNACCEPTED = "settlement_unaccepted"
    ALLOCATION_MISMATCH = "allocation_mismatch"
    QUOTA_UNAVAILABLE = "quota_unavailable"
    INVENTORY_UNAVAILABLE = "inventory_unavailable"
    SANDBOX_UNQUALIFIED = "sandbox_unqualified"
    OBJECTIVE_UNSAFE = "objective_unsafe"
    CONCURRENT_RUN = "concurrent_run"
    PRIOR_NOT_CLOSED = "prior_not_closed"
    LIVE_SURVIVOR = "live_survivor"
    OWNERSHIP_AMBIGUOUS = "ownership_ambiguous"
    ADMISSION_BUSY = "admission_busy"
    RUN_BUSY = "run_busy"
    STOPPED_BEFORE_ADMISSION = "stopped_before_admission"
    UNKNOWN_RUN = "unknown_run"
    NOT_IN_STATE = "not_in_state"
    SEQUENCE_CONFLICT = "sequence_conflict"
    GOAL_READING_INVALID = "goal_reading_invalid"
    SCOPE_ESCAPE = "scope_escape"
    TEXT_DRIFT = "text_drift"
    SUBMISSION_INVALID = "submission_invalid"
    SUBMISSION_EXISTS = "submission_exists"
    SUBMISSION_REQUIRED = "submission_required"
    RECORDS_ALTERED = "records_altered"
    STOP_CONFLICT = "stop_conflict"
    RUN_STOPPED = "run_stopped"
    CLOSE_INCOMPLETE = "close_incomplete"
    ARCHIVE_ALTERED = "archive_altered"
    PREFLIGHT_REFUSED = "preflight_refused"
    CHECK_UNAVAILABLE = "check_unavailable"


class Refused(Exception):
    """A bounded refusal. ``detail`` holds safe identifiers only, never payloads or fragments."""

    def __init__(self, reason: Refusal, detail: Sequence[str] = ()) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.detail = tuple(sorted(set(detail)))[:MAX_DETAIL_IDENTIFIERS]


@dataclass(frozen=True)
class Response:
    """The answer to one typed request. ``replayed`` says the request had already taken effect and this one changed nothing."""

    accepted: bool
    run_id: str | None
    sequence: int | None
    verb: str | None
    outcome: Outcome | None
    reason: Refusal | None
    replayed: bool
    detail: Record


def decline(reason: Refusal, run: Run | None, detail: Sequence[str] = (), *, verb: str | None = None,
            sequence: int | None = None, chain: Chain | None = None) -> Response:
    latest = (chain or run.outcomes()).last if run is not None else None
    return Response(False, run.id if run is not None else None, sequence, verb, latest.outcome if latest else None, reason,
                    False, {"detail": list(detail)} if detail else {})


def _hold_codes() -> frozenset[str]:
    """Research's hold vocabulary. It is imported only when a receipt names a hold, so the stop path alone never loads the
    research controller. Where that cannot be loaded no hold code is known, and a hold receipt is not valid."""
    try:
        return import_module("bench.research").HOLD_CODES
    except Exception:  # any fault in the research controller's own import: the receipt is then simply not valid
        return frozenset()


@dataclass(frozen=True)
class Operational:
    """What the run was doing. ``phase`` is the work that just ended, over ``[started_at, ended_at]``, stamped by the
    controller; a usage reader rebuilds its phase intervals from these."""

    phase: usage.Phase
    started_at: float
    ended_at: float
    reason: str | None
    ownership: str

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "phase", usage.Phase(self.phase))
        except ValueError:
            raise RecordIntegrityError("phase: outside the usage vocabulary") from None
        if stamp(self.started_at, "phase start") > stamp(self.ended_at, "phase end"):
            raise RecordIntegrityError("a phase ends no earlier than it starts")
        if self.reason is not None:
            text(self.reason, "outcome reason", limit=200)
        choice(self.ownership, OWNERSHIP, "ownership")


@dataclass(frozen=True)
class Scientific:
    """The scientific result. Unmeasured stays unknown; a run without a verdict has no label (None). The label is one of
    the research rule's (``stats.LABELS``) and the route is the one the run was judged by (``stats.ROUTES``); a record
    that predates a close has neither."""

    label: str | None = None
    forecast: str = "unknown"
    falsifier: str = "unknown"
    route: str | None = None

    def __post_init__(self) -> None:
        if self.label is not None:
            choice(self.label, LABELS, "scientific label")
        choice(self.forecast, FORECASTS, "forecast outcome")
        choice(self.falsifier, FALSIFIER_RESULTS, "falsifier result")
        if self.route is not None:
            choice(self.route, ROUTES, "scientific route")


@dataclass(frozen=True)
class Accounting:
    snapshot_sha256: str | None = None
    usage_known: bool | None = None

    def __post_init__(self) -> None:
        if self.snapshot_sha256 is not None:
            hex_digest(self.snapshot_sha256, "accounting snapshot")
        if self.usage_known is not None and type(self.usage_known) is not bool:
            raise RecordIntegrityError("usage_known: expected a boolean or null")


@dataclass(frozen=True)
class Continuation:
    preflight_sha256: str | None = None
    native_proof_sha256: str | None = None

    def __post_init__(self) -> None:
        for name in ("preflight_sha256", "native_proof_sha256"):
            if getattr(self, name) is not None:
                hex_digest(getattr(self, name), name)


@dataclass(frozen=True)
class OutcomeRecord:
    """One outcome bound to its request, run and evidence. Operational status, scientific label, accounting and
    continuation are separate blocks; none can stand in for another."""

    outcome: Outcome
    request_sha256: str
    run_id: str | None
    evidence_sha256: str
    sequence: int
    previous_sha256: str | None
    detail: tuple[str, ...]
    operational: Operational
    scientific: Scientific
    accounting: Accounting
    continuation: Continuation
    schema: str = SCHEMA
    record: str = "run_outcome"

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != "run_outcome":
            raise RecordIntegrityError("unknown outcome record")
        if not isinstance(self.outcome, Outcome):
            raise RecordIntegrityError("outcome: outside the closed vocabulary")
        hex_digest(self.request_sha256, "request digest")
        hex_digest(self.evidence_sha256, "evidence digest")
        if self.run_id is not None:
            hex_digest(self.run_id, "run id")
        if (self.run_id is None) != (self.outcome is Outcome.REFUSED_BEFORE_START):
            raise RecordIntegrityError("only a refusal has no run")
        integer(self.sequence, "sequence", minimum=1)
        if self.previous_sha256 is not None:
            hex_digest(self.previous_sha256, "previous digest")

    @classmethod
    def from_dict(cls, raw: object) -> OutcomeRecord:
        return make(cls, raw, "outcome", outcome=Outcome, detail=sequence(),
                    operational=nested(Operational, "operational block"), scientific=nested(Scientific, "scientific block"),
                    accounting=nested(Accounting, "accounting block"), continuation=nested(Continuation, "continuation block"))


def phase_in_progress(last: OutcomeRecord | None) -> usage.Phase:
    """The phase a run is in after its last outcome, which is the phase a stop interrupts."""
    if last is None:
        return usage.Phase.PREPARATION
    if last.outcome is Outcome.AWAITING_GOAL:
        return usage.Phase.GOAL
    if last.outcome is Outcome.AWAITING_PREFLIGHT:
        return usage.Phase.PREFLIGHT
    if last.outcome is Outcome.STOPPED:
        return usage.Phase.DIAGNOSIS
    # An active run implements until it asks for an advance, which the controller records as the end of implementation.
    return usage.Phase.EVALUATION if last.operational.phase is usage.Phase.IMPLEMENTATION else usage.Phase.IMPLEMENTATION


@dataclass(frozen=True)
class Claim:
    """The write-once admission claim. Its file is the slot: it exists, or the slot is free."""

    request_sha256: str
    study_id: str
    slot: int
    route: str
    brief_sha256: str
    registry_key: str
    repeat_of: tuple[int, ...]
    policy_sha256: str
    authority_sha256: str
    incumbent: str
    incumbent_tree: str
    identities_sha256: str
    evidence_sha256: str
    research_id: str
    grant_id: str
    admitted_at: int
    schema: str = SCHEMA
    record: str = "admission_claim"

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != "admission_claim":
            raise RecordIntegrityError("unknown claim record")
        integer(self.slot, "slot", minimum=1, maximum=STUDY_SLOTS)
        integer(self.admitted_at, "admission time")
        for name in ("request_sha256", "brief_sha256", "registry_key", "policy_sha256", "authority_sha256",
                     "identities_sha256", "evidence_sha256", "research_id", "grant_id"):
            hex_digest(getattr(self, name), name)

    @property
    def run_id(self) -> str:
        return digest(self)

    @classmethod
    def from_dict(cls, raw: object) -> Claim:
        return make(cls, raw, "claim", repeat_of=sequence())


@dataclass(frozen=True)
class StopReceipt:
    """The fixed content of a stop: who, in what order, and why. Nothing else is accepted."""

    run_id: str
    request_sha256: str
    sequence: int
    reason: str
    schema: str = SCHEMA
    record: str = "stop_receipt"

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != "stop_receipt":
            raise RecordIntegrityError("unknown stop receipt")
        hex_digest(self.run_id, "stop run")
        hex_digest(self.request_sha256, "stop request")
        integer(self.sequence, "stop sequence")
        known = self.reason in (*STOP_REASONS, *CONTROLLER_STOP_REASONS) or (
            type(self.reason) is str and self.reason.startswith(HOLD_PREFIX) and self.reason[len(HOLD_PREFIX):] in _hold_codes())
        if not known:
            raise RecordIntegrityError("stop reason is outside the vocabulary")

    @classmethod
    def from_dict(cls, raw: object) -> StopReceipt:
        return make(cls, raw, "stop receipt")


@dataclass(frozen=True)
class Submission:
    """The candidate a run submitted and the digest of each file it replaced."""

    candidate: str
    files: Record


@dataclass(frozen=True)
class OwnedRecord:
    """A process the controller started for a run. ``identity`` is None when it could not be read at the time."""

    label: str
    identity: ProcessIdentity | None


@dataclass
class Chain:
    """A run's verified outcome records, read once. ``tail`` is the digest of the last record's bytes: what the next names."""

    records: list[OutcomeRecord] = field(default_factory=list)
    tail: str | None = None

    @property
    def last(self) -> OutcomeRecord | None:
        return self.records[-1] if self.records else None


def absolute_root(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    assert_no_symlinks(path)
    return path


class Store:
    """The controller's durable state under one root; every record is write-once."""

    def __init__(self, root: Path) -> None:
        self.root = absolute_root(Path(root))

    def lock(self) -> ContextManager[None]:
        return lock(self.root / "admission.lock", Refusal.ADMISSION_BUSY)

    def study_path(self) -> Path:
        return self.root / "study.json"

    def claim_path(self, slot: int) -> Path:
        return self.root / "claims" / f"slot-{slot:02d}.json"

    def claims(self) -> list[Claim]:
        directory = self.root / "claims"
        found = []
        for path in sorted(directory.glob("slot-*.json")) if directory.is_dir() else []:
            claim = Claim.from_dict(load(path))
            if path != self.claim_path(claim.slot):
                raise RecordIntegrityError("claim file does not match its slot")
            found.append(claim)
        return found

    def claim_for_request(self, request_sha256: str) -> Claim | None:
        return next((claim for claim in self.claims() if claim.request_sha256 == request_sha256), None)

    def claim_for_run(self, run_id: str) -> Claim | None:
        return next((claim for claim in self.claims() if claim.run_id == run_id), None)

    def run(self, claim: Claim) -> Run:
        return Run(self, claim)

    def request_latch(self, request_sha256: str) -> Path:
        return self.root / "requests" / request_sha256 / "stop.json"

    @contextmanager
    def stop_lock(self, request_sha256: str) -> Iterator[None]:
        """Order a stop receipt against the claim and the final outcome for one request.

        Admission checks, replay, the evaluation child and stop cleanup never hold this lock.
        A stop can still be acknowledged while an advance holds the run lock.
        """
        path = self.request_latch(request_sha256).with_name("stop.lock")
        private_directory(path.parent)
        with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def evidence_path(self, evidence_sha256: str) -> Path:
        return self.root / "evidence" / f"{evidence_sha256}.json"

    def record_refusal(self, request_sha256: str, reason: Refusal, detail: Sequence[str], evidence: Record, *,
                       started_at: float, ended_at: float) -> OutcomeRecord:
        """An admission refusal, numbered after the earlier ones. A refusal is preparation work that came to nothing."""
        body = {"request_sha256": request_sha256, "reason": reason.value, "detail": sorted(detail), **evidence}
        number = 1
        while True:
            record = OutcomeRecord(
                Outcome.REFUSED_BEFORE_START, request_sha256, None, digest(body), number, None, tuple(sorted(detail)),
                Operational(usage.Phase.PREPARATION, started_at, max(started_at, ended_at), reason.value, "unchecked"),
                Scientific(), Accounting(), Continuation())
            try:
                write_once(self.root / "refusals" / f"{number:04d}.json", json_bytes(record))
                return record
            except RecordIntegrityError:
                number += 1  # another refusal took this number; the records are append-only


class Run:
    """One admitted run's directory. Nothing in it is rewritten once published."""

    def __init__(self, store: Store, claim: Claim) -> None:
        self.store, self.claim = store, claim
        self.id = claim.run_id
        self.dir = store.root / "runs" / self.id

    def lock(self) -> ContextManager[None]:
        return lock(self.dir / "run.lock", Refusal.RUN_BUSY)

    @property
    def latch(self) -> Path:
        return self.dir / "stop.latch"

    @property
    def request_latch(self) -> Path:
        return self.store.request_latch(self.claim.request_sha256)

    def stop_requested(self) -> bool:
        return self.latch.exists() or self.request_latch.exists()

    def publish(self, name: str, value: object) -> str:
        """Write ``value`` once under ``name`` and return the digest of its bytes."""
        return write_once(self.dir / name, value if isinstance(value, bytes) else json_bytes(value)).sha256

    def load(self, name: str) -> object:
        return load(self.dir / name)

    def exists(self, name: str) -> bool:
        return (self.dir / name).is_file()

    def outcomes(self) -> Chain:
        """The outcome chain, verified end to end: names, sequence, the digest each record names for the one before,
        the legal transitions and unbroken phase intervals."""
        chain = Chain()
        directory = self.dir / "outcomes"
        for number, path in enumerate(sorted(directory.glob("*.json")) if directory.is_dir() else [], 1):
            data = read_checked(path)
            record = OutcomeRecord.from_dict(decode_record_json(data))
            previous = chain.last
            started = previous.operational.ended_at if previous else float(self.claim.admitted_at)
            if (path.name != f"{number:04d}.json" or record.sequence != number or record.run_id != self.id or
                    record.request_sha256 != self.claim.request_sha256 or record.previous_sha256 != chain.tail or
                    record.operational.started_at != started):
                raise RecordIntegrityError("outcome chain is broken")
            if record.outcome not in TRANSITIONS[previous.outcome if previous else None]:
                raise RecordIntegrityError("outcome transition is not allowed")
            chain.records.append(record)
            chain.tail = bytes_digest(data)
        return chain

    def current(self) -> OutcomeRecord | None:
        return self.outcomes().last

    def append(self, chain: Chain, outcome: Outcome, *, evidence: str, phase: usage.Phase, at: float, reason: str | None = None,
               ownership: str | None = None, scientific: Scientific | None = None, accounting: Accounting | None = None,
               continuation: Continuation | None = None, detail: Sequence[str] = ()) -> OutcomeRecord:
        """Append one outcome to ``chain`` (and to the files). ``at`` ends the phase, which started where the last one
        ended; a clock that stepped back gives a phase of no length, never a negative one."""
        last = chain.last
        if outcome not in TRANSITIONS[last.outcome if last else None]:
            raise RecordIntegrityError("outcome transition is not allowed")
        started = last.operational.ended_at if last else float(self.claim.admitted_at)
        number = len(chain.records) + 1
        record = OutcomeRecord(
            outcome, self.claim.request_sha256, self.id, evidence, number, chain.tail, tuple(sorted(detail)),
            Operational(phase, started, max(started, at), reason, ownership or (last.operational.ownership if last else "unchecked")),
            scientific or (last.scientific if last else Scientific()), accounting or (last.accounting if last else Accounting()),
            continuation or (last.continuation if last else Continuation()))
        data = json_bytes(record)
        write_once(self.dir / "outcomes" / f"{number:04d}.json", data)
        chain.records.append(record)
        chain.tail = bytes_digest(data)
        return record

    def owned(self) -> list[ProcessIdentity]:
        directory = self.dir / "owned"
        identity = optional(nested(ProcessIdentity, "identity"))
        records = [make(OwnedRecord, load(path), "owned record", identity=identity)
                   for path in sorted(directory.glob("*.json")) if directory.is_dir()]
        return [record.identity for record in records if record.identity is not None]

    def submission(self) -> Submission | None:
        return make(Submission, self.load("submission.json"), "submission") if self.exists("submission.json") else None


def phase_intervals(run: Run, chain: Chain) -> list[usage.PhaseInterval]:
    """The run's controller-stamped phases as usage intervals. A phase of no length cannot contain a response."""
    return [usage.PhaseInterval(run.id, record.operational.phase, record.operational.started_at, record.operational.ended_at)
            for record in chain.records if record.operational.started_at < record.operational.ended_at]


class Ending(Protocol):
    """What ending a run needs from outside: how to end one owned process, and the time."""

    end_owned: Callable[[ProcessIdentity], str]
    clock: Callable[[], float]


def is_live(identity: ProcessIdentity, reader: Callable[[int], ProcessState | None] = process_state,
            holder: Callable[[int], ProcessIdentity | None] | None = None) -> bool:
    """True only for the exact recorded process. A reused PID, an exited process and a zombie are not it. A PID ``reader``
    cannot read, such as another user's process, raises ``ContainmentError``, unless ``holder`` shows the PID is held by a
    process that started at another time, or by none. The stop path passes no ``holder``: it never signals what it cannot read."""
    try:
        state = reader(identity.pid)
    except ContainmentError:
        if holder is None or _may_be_recorded(identity, holder):
            raise
        return False
    return state is not None and state.status != SZOMB and state.identity == identity


def _may_be_recorded(identity: ProcessIdentity, holder: Callable[[int], ProcessIdentity | None]) -> bool:
    """Whether the process holding the recorded PID may be the recorded one: it has the same identity, or it cannot be read."""
    try:
        return holder(identity.pid) == identity
    except ContainmentError:
        return True


# As of macOS 26.7.1 (Darwin 25.6.0): ``proc_pidinfo`` refuses another user's process with EPERM, while sysctl
# {CTL_KERN, KERN_PROC, KERN_PROC_PID, pid} returns any process's ``struct kinfo_proc`` (648 bytes on arm64), or nothing
# when no process holds the PID. Its first member, ``extern_proc``, opens with the start time as a ``struct timeval`` and
# holds ``p_pid`` at byte 40 (sys/proc.h); the start time is the one ``proc_pidinfo`` reports for the same process.
_KERN_PROC_PID = (1, 14, 1)
_KINFO_PROC_BYTES = 648


def process_holder(pid: int) -> ProcessIdentity | None:
    """The identity of the process that holds ``pid`` now, of any user, or None when none does. Raises ``ContainmentError``
    when the process table cannot be read or its record is not the expected one."""
    name = (ctypes.c_int * 4)(*_KERN_PROC_PID, pid)
    record = ctypes.create_string_buffer(_KINFO_PROC_BYTES)
    size = ctypes.c_size_t(_KINFO_PROC_BYTES)
    if ctypes.CDLL(None).sysctl(name, len(name), record, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        raise ContainmentError("cannot read the process table")
    if size.value == 0:
        return None
    seconds, microseconds, found = struct.unpack_from("=qi28xi", record)
    if size.value != _KINFO_PROC_BYTES or found != pid:
        raise ContainmentError("unexpected process record")
    return ProcessIdentity(pid, seconds, microseconds)


def stop_owned(identity: ProcessIdentity, *, interrupt_seconds: float = OWNED_PROCESS_STOP_TIMEOUT_SECONDS,
               kill_seconds: float = OWNED_PROCESS_STOP_TIMEOUT_SECONDS) -> str:
    """End the process recorded as ``identity`` and what it started, never a process that is not it.

    The child runs in a session of its own, so its session id is its pid and what it forks stays in that session; a
    child that opens another session is still found through the parent links (``process_lifecycle._descendants``).
    Identities seen are kept across scans, so a parent's exit cannot hide a child already seen. The root is interrupted
    first, so the research controller can stop what it owns. After ``interrupt_seconds`` what remains is stopped, rescanned
    until every member is stopped (a stopped process cannot fork), killed, and scanned again until none is left: the
    method of ``claude_shell.OwnedShells.stop``. Returns ``absent``, ``interrupted`` or ``killed``; a process whose
    identity is not the recorded one is never signalled and ``ContainmentError`` is raised.
    """
    root = process_state(identity.pid)
    if root is not None and root.identity != identity:
        raise ContainmentError("process identity changed; refusing signal")
    observed = {identity}

    def family() -> list[ProcessIdentity]:
        observed.update(state.identity for state in _session_members({identity.pid}))
        observed.update(_descendants(identity.pid))
        return sorted((member for member in observed if is_live(member)), key=lambda member: member.pid)

    if not family():
        return "absent"
    if root is not None and root.status != SZOMB:
        _signal_identity(identity, signal.SIGINT)
    deadline = time.monotonic() + interrupt_seconds
    while family():
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECONDS)
    else:
        return "interrupted"
    deadline = time.monotonic() + kill_seconds
    while True:
        members = family()
        if not members:
            return "killed"
        for member in members:
            _signal_identity(member, signal.SIGSTOP)
        if time.monotonic() >= deadline:
            raise ContainmentError("owned processes remain; preserve workspace")
        extra = set(family()) - set(members)
        stopped = [process_state(member.pid) for member in members]
        if not extra and all(state is None or state.status in (SSTOP, SZOMB) for state in stopped):
            for member in members:
                _signal_identity(member, signal.SIGKILL)
        time.sleep(0.01)


def end_owned_work(run: Run, ending: Ending) -> str:
    """End every process this run recorded, by identity only. Returns ``clean`` or ``fault``; records that cannot be read are a
    fault, and the stop goes on without them."""
    try:
        identities = run.owned()
    except UNAVAILABLE:
        return "fault"
    state = "clean"
    for identity in identities:
        try:
            ending.end_owned(identity)
        except UNAVAILABLE:
            state = "fault"  # the recorded process is not what is running now, or could not be stopped; it was left alone
    return state


def write_latch(path: Path, receipt: StopReceipt) -> bool:
    """Create the latch whole and return whether this call made it. A latch that exists is never rewritten."""
    return write_once(path, json_bytes(receipt)).created


def standing(run: Run) -> StopReceipt:
    """The receipt in the latch. A latch that is not a valid receipt for this run still stops it."""
    try:
        receipt = StopReceipt.from_dict(load(run.latch))
        if receipt.run_id == run.id and receipt.request_sha256 == run.claim.request_sha256:
            return receipt
    except RecordIntegrityError:
        pass
    return StopReceipt(run.id, run.claim.request_sha256, 0, "receipt_invalid")


def _transfer_request_stop(run: Run) -> None:
    """Keep an acknowledged cancellation even if admission died while the claim was being published."""
    if run.latch.exists() or not run.request_latch.exists():
        return
    try:
        pending = StopReceipt.from_dict(load(run.request_latch))
        if pending.run_id != "0" * 64 or pending.request_sha256 != run.claim.request_sha256:
            raise RecordIntegrityError("stop receipt belongs to a different request")
        transferred = StopReceipt(run.id, pending.request_sha256, pending.sequence, pending.reason)
    except (RecordIntegrityError, ValueError, KeyError, TypeError):
        transferred = StopReceipt(run.id, run.claim.request_sha256, 0, "receipt_invalid")
    write_latch(run.latch, transferred)


def settle(run: Run, ending: Ending, chain: Chain | None = None) -> OutcomeRecord | None:
    """Turn a latched stop into the stopped outcome, ending the run's owned work once. The caller holds the run lock (or
    owns the run). Does nothing when there is no latch, and nothing more when the run is already stopped or closed."""
    if not run.stop_requested():
        return None
    chain = run.outcomes() if chain is None else chain
    last = chain.last
    if last is not None and last.outcome in (Outcome.STOPPED, Outcome.CLOSED):
        return last
    _transfer_request_stop(run)
    receipt = standing(run)
    ownership = end_owned_work(run, ending)
    return run.append(chain, Outcome.STOPPED, evidence=sha256_file(run.latch), phase=phase_in_progress(last), at=ending.clock(),
                      reason=receipt.reason, ownership=ownership)


def finish_stop(run: Run, ending: Ending, *, reason: str, sequence: int, chain: Chain | None = None) -> OutcomeRecord:
    """Latch the stop if nothing has, then settle it."""
    if not run.stop_requested():
        write_latch(run.latch, StopReceipt(run.id, run.claim.request_sha256, sequence, reason))
    return settle(run, ending, chain)


def _readable_current(run: Run) -> OutcomeRecord | None:
    """The run's latest outcome, or None where the chain cannot be read: a damaged chain must not keep a stop from being latched."""
    try:
        return run.current()
    except RecordIntegrityError:
        return None


def request_stop(run: Run, *, reason: str, sequence: int, ending: Ending) -> Response:
    """Latch a stop. The latch is durable before anything else happens and needs no run lock, so a stop acknowledges
    while an advance holds the lock; that holder sees the latch and ends owned work itself. When the lock is free the
    stop is settled here: owned work is ended by identity and the outcome recorded."""
    with run.store.stop_lock(run.claim.request_sha256):
        latest = _readable_current(run)
        if latest is not None and latest.outcome is Outcome.CLOSED:
            return Response(True, run.id, sequence, "stop", latest.outcome, None, True, {"already_closed": True})
        _transfer_request_stop(run)
        try:
            created = write_latch(run.latch, StopReceipt(run.id, run.claim.request_sha256, sequence, reason))
        except RecordIntegrityError:
            raise Refused(Refusal.STOP_CONFLICT, [f"sequence:{standing(run).sequence}"]) from None
    settled, ownership = None, "pending"
    with lock_or_none(run.dir / "run.lock") as free:
        if free:
            try:
                settled = settle(run, ending)
                ownership = settled.operational.ownership
            except RecordIntegrityError:
                ownership = end_owned_work(run, ending)  # a damaged chain takes no outcome, but the owned work is still ended
    latest = settled or _readable_current(run)
    return Response(True, run.id, sequence, "stop", latest.outcome if latest else None, None, not created,
                    {"settled": settled is not None, "ownership": ownership})


def request_stop_before_admission(store: Store, request_sha256: str, *, reason: str, sequence: int, ending: Ending) -> Response:
    """Close an unadmitted request without a run or a slot; if it was claimed meanwhile, stop that run too."""
    receipt = StopReceipt("0" * 64, request_sha256, sequence, reason)
    with store.stop_lock(request_sha256):
        claim = store.claim_for_request(request_sha256)
        if claim is None:
            try:
                created = write_once(store.request_latch(request_sha256), json_bytes(receipt)).created
            except RecordIntegrityError:
                raise Refused(Refusal.STOP_CONFLICT) from None
            claim = store.claim_for_request(request_sha256)
    if claim is not None:
        return request_stop(store.run(claim), reason=reason, sequence=sequence, ending=ending)
    if created:
        now = ending.clock()
        store.record_refusal(request_sha256, Refusal.STOPPED_BEFORE_ADMISSION, [], {"stop_reason": reason},
                             started_at=now, ended_at=now)
    return Response(True, None, sequence, "stop", Outcome.REFUSED_BEFORE_START, None, not created, {})


def stop(store: Store, *, run_id: str | None, request_sha256: str | None, reason: str, sequence: int, ending: Ending) -> Response:
    """Stop one run by its id, or one request by its digest, with a reason an agent may give."""
    choice(reason, STOP_REASONS, "stop reason")
    try:
        if request_sha256 is not None:
            return request_stop_before_admission(store, request_sha256, reason=reason, sequence=sequence, ending=ending)
        claim = store.claim_for_run(run_id)
        if claim is None:
            return decline(Refusal.UNKNOWN_RUN, None, verb="stop", sequence=sequence)
        return request_stop(store.run(claim), reason=reason, sequence=sequence, ending=ending)
    except Refused as error:
        return decline(error.reason, None, error.detail, verb="stop", sequence=sequence)


@dataclass(frozen=True)
class DefaultEnding:
    end_owned: Callable[[ProcessIdentity], str] = stop_owned
    clock: Callable[[], float] = time.time


def main(argv: Sequence[str] | None = None) -> int:
    """``records.py stop``: the supervisor's stop, which needs only the state root."""
    parser = argparse.ArgumentParser(description="Stop a research run, or an unadmitted request, without the launch controller.")
    commands = parser.add_subparsers(dest="action", required=True)
    command = commands.add_parser("stop")
    command.add_argument("--state-root", type=Path, required=True)
    target = command.add_mutually_exclusive_group(required=True)
    target.add_argument("--run")
    target.add_argument("--request")
    command.add_argument("--reason", choices=STOP_REASONS, required=True)
    command.add_argument("--sequence", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        response = stop(Store(args.state_root), run_id=args.run, request_sha256=args.request, reason=args.reason,
                        sequence=args.sequence, ending=DefaultEnding())
    except (RecordIntegrityError, OSError, ValueError, KeyError, TypeError) as error:
        print(canonical_json({"invalid": True, "error": type(error).__name__}))
        return 2
    print(canonical_json(jsonable(response)))
    return 0 if response.accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
