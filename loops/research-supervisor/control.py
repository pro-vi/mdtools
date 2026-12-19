"""Launch, supervise and close one research run.

One admission claim consumes one study slot before any implementation work. The run agent talks to a typed endpoint (submit
candidate bytes, request an advance, stop) and never supplies argv, an environment, a destination or authority. The stop latch
is a separate file, so a stop acknowledges while an advance holds the run lock. The durable records and the stop path live in
``records.py``, which does not import this module. Closing a run archives its rollout and exact diff, records the forecast
and falsifier once, and verifies the incumbent is untouched.

Paths and identities come from a binding file; nothing private is compiled in. Nothing here creates a Goal, starts a model
session or calls a provider: the Goal objective is text for the run agent, and trial spawning stays inside ``bench/research.py``.

Limits marked "chosen" are this controller's own bounds, not measurements and not constants of another module.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
import math
import operator
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable, IO, Iterator, Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import containment
import launch
import usage
from bench import harness, research, stats
from bench.candidate_sandbox import SandboxRefused, discard
from bench.claude_shell import ContainmentError, ProcessIdentity, ProcessState, process_state
from bench.manifest import CORPUS_PATHS, canonical_json, sha256_file, sha256_text
from bench.process_lifecycle import PROCESS_REAP_TIMEOUT_SECONDS, PhaseTimings, capture_command, stop_and_reap, wait_for_exit
from bench.trial_records import SCHEMA, RecordIntegrityError, decode_record_json, require_text
from inventory import (Inventory, InventoryFact, InventoryKind, InventoryRefused, compare_inventories, configuration_inventory,
                       run_session_entries)
from quota import CLOCK_SKEW_SECONDS, QuotaDecision, QuotaObservation, QuotaReason, QuotaRoute, quota_admission
from records import (
    Accounting, Chain, Claim, Continuation, MAX_DETAIL_IDENTIFIERS, OPEN_OUTCOMES, Operational, Outcome, OwnedRecord, Record, Refusal, Refused,
    OutcomeRecord, Response, Run, Scientific, STOP_REASONS, STUDY_SLOTS, Store, Submission, UNAVAILABLE, bytes_digest, choice,
    decline, digest, end_owned_work, finish_stop, hex_digest, integer, is_live, json_bytes, jsonable, load, lock_held, lock_or_none,
    make, nested, optional, private_directory, process_holder, read_checked, request_stop, sequence, settle, stop as stop_request, stop_owned, text, write_once)

VERBS = ("submit", "register", "advance", "stop")

# The vocabulary is frozen: a brief outside it is refused, never matched by synonym. Measurements are named by research. The
# four classes and the four surfaces cover the hypotheses studied so far, listed in matching order but keyed as independent
# axes. A value is added only for a distinct hypothesis that none of them describes: a file's place in the source does not
# make its surface.
MECHANISM_CLASSES = ("guidance_text", "flag_surface", "error_recovery", "output_shape")
PRODUCT_SURFACES = ("agent_reference", "cli_flags", "cli_errors", "cli_output")
DIRECTIONS = ("increase", "decrease")
FALSIFIER_OPERATORS = {"lt": operator.lt, "le": operator.le, "gt": operator.gt, "ge": operator.ge}
VOCABULARY_SHA256 = sha256_text(canonical_json({
    "classes": MECHANISM_CLASSES, "surfaces": PRODUCT_SURFACES, "directions": DIRECTIONS, "routes": stats.ROUTES,
    "measurements": list(research.MEASUREMENT_KEYS), "operators": sorted(FALSIFIER_OPERATORS)}))

LEDGER_MAX_AGE_SECONDS = 900  # chosen: the age bound the quota read uses (quota.QUOTA_MAX_AGE_SECONDS)
ENVELOPE_TIMEOUT_SECONDS = 86400  # chosen: a day, for a replay that re-derives every receipt
ENVELOPE_OUTPUT_LIMIT_BYTES = 8 * 1024 * 1024  # chosen: over two hundred times the largest replay saved so far (37 KB)
MAX_SUBMISSION_FILES = 32  # chosen
MAX_SUBMISSION_BYTES = 4 * 1024 * 1024  # chosen
MAX_TEXT_CHARACTERS = 64 * 1024  # chosen: a longer anchor or replacement is not a text edit
MAX_GOAL_READING_CHARACTERS = 65536  # chosen
MAX_OBJECTIVE_CHARACTERS = 4000  # Codex 0.162.0 MAX_THREAD_GOAL_OBJECTIVE_CHARS, codex-rs/protocol/src/protocol.rs
ROLLOUT_BLOCK_BYTES = 1 << 20  # chosen: the block a rollout is copied in
MIN_FRAGMENT_CHARACTERS = 24  # chosen: a shorter line is ordinary syntax, not a fragment of a task
MIN_FRAGMENT_SYMBOLS = 8  # chosen: a line of fewer distinct characters is padding, not wording
SCAN_LIMITATIONS = ("encoded, split or paraphrased content is not detected",
                    "a clean scan does not show that the change avoids task-specific logic")
PROTECTED_PRODUCT_PATHS = (*research.PRODUCT_PATHS, *CORPUS_PATHS)
# The names a child may inherit. HOME, USER, XDG_CONFIG_HOME and CLAUDE_CONFIG_DIR are what ``bench/command_policy.py``
# (NativeBoundary.parent_environment) reads from the environment for the evaluation route; PATH, CARGO_HOME,
# RUSTUP_HOME and LANG are for the toolchain. No credential is on the list: an API key or token in the controller's own
# environment never reaches a child, and the usage-log path never does either.
CHILD_ENVIRONMENT = ("PATH", "HOME", "USER", "LANG", "CARGO_HOME", "RUSTUP_HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")
_SAFE_PATH = re.compile(r"[A-Za-z0-9_.\-/]+")
SAFE_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,100}")
_SAFE_TEST = re.compile(r"[A-Za-z0-9_.:/\-]{1,200}")
_GIT_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": os.devnull}


# The programs that carry out a launch: the controller and every module it imports, the relay and its client, and the qualification
# commands that start them. A run is judged by the bytes of all of them, so a change to any one after admission ends the run.
COMPONENTS = ("control.py", "records.py", "containment.py", "inventory.py", "launch.py", "quota.py", "quota_reader.py", "usage.py",
              "relay.py", "relay_client.py", "qualify.py")
ABSENT = "absent"


def file_digest(path: Path) -> str:
    """The delayed launch script requires a regular file at the bound path."""
    return sha256_file(path) if not path.is_symlink() and path.is_file() else ABSENT


def component_digests() -> dict[str, str]:
    """The SHA-256 of each launch component beside this file, or ``ABSENT`` for one that is not a file."""
    here = Path(__file__).resolve().parent
    return {name: file_digest(here / name) for name in COMPONENTS}


def child_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The whole environment of a child process: the allowlisted names present in ``source`` and one cargo job."""
    source = os.environ if source is None else source
    return {**{name: source[name] for name in CHILD_ENVIRONMENT if name in source}, "CARGO_BUILD_JOBS": "1"}


def _number(value: object, what: str) -> Decimal:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise RecordIntegrityError(f"{what}: expected a finite number")
    return Decimal(str(value))


def amount(value: object) -> Decimal:
    return Decimal(text(value, "amount", limit=64))


def _product_path(path: object) -> str:
    """A repository-relative file the run may change: inside the product allowlist, never the corpus."""
    if type(path) is not str or not _SAFE_PATH.fullmatch(path):
        raise RecordIntegrityError("allowed file: unsafe path")
    try:
        containment.check_product_path(path)
    except SandboxRefused:
        raise RecordIntegrityError("allowed file: outside the product allowlist") from None
    if any(path == root or path.startswith(root + "/") for root in CORPUS_PATHS):
        raise RecordIntegrityError("allowed file: inside the task corpus")
    return path


def _scoped_path(path: object) -> str:
    """A product file research itself lets a candidate change. A brief naming any other file would spend its slot on a
    submission that research refuses."""
    _product_path(path)
    if not research.path_in_scope(path):
        raise RecordIntegrityError("allowed file: outside the scope research allows a candidate")
    return path


def _git(repo: Path, *argv: str, input: bytes | None = None, env: Mapping[str, str] | None = None) -> bytes:
    done = capture_command(["git", *argv], cwd=repo, env={**_GIT_ENV, **(env or {})}, input=input,
                           timeout_seconds=harness.SOURCE_GIT_TIMEOUT_SECONDS)
    if done.returncode != 0:
        raise RecordIntegrityError("a git identity check failed")
    return done.stdout


def _blob(repo: Path, commit: str, path: str) -> bytes | None:
    try:
        return _git(repo, "cat-file", "blob", f"{commit}:{path}")
    except RecordIntegrityError:
        return None


def _checkout_tree(repo: Path) -> str:
    """The tree HEAD stands on, read from git now."""
    return _git(repo, "rev-parse", "--verify", "HEAD^{tree}").decode().strip()


def _measurement(metric: object, units: object, what: str) -> None:
    if type(metric) is not str or type(units) is not str or f"{metric}:{units}" not in research.MEASUREMENT_KEYS:
        raise RecordIntegrityError(f"{what}: not a measurement research reports")


@dataclass(frozen=True)
class Forecast:
    metric: str
    units: str
    low: float
    high: float

    def __post_init__(self) -> None:
        _measurement(self.metric, self.units, "forecast")
        if _number(self.low, "forecast low") > _number(self.high, "forecast high"):
            raise RecordIntegrityError("forecast range is reversed")


@dataclass(frozen=True)
class Falsifier:
    """True when the measured quantity satisfies ``measured <op> threshold``: the hypothesis is refuted."""

    metric: str
    units: str
    op: str
    threshold: float

    def __post_init__(self) -> None:
        _measurement(self.metric, self.units, "falsifier")
        choice(self.op, tuple(FALSIFIER_OPERATORS), "falsifier operator")
        _number(self.threshold, "falsifier threshold")


@dataclass(frozen=True)
class TextEdit:
    """Replace the one occurrence of ``anchor`` in ``path``; the run applies ``replacement`` verbatim."""

    path: str
    file_sha256: str
    anchor: str
    replacement: str
    replacement_sha256: str

    def __post_init__(self) -> None:
        _product_path(self.path)
        hex_digest(self.file_sha256, "text edit file digest")
        text(self.anchor, "text edit anchor", limit=MAX_TEXT_CHARACTERS)
        text(self.replacement, "text edit replacement", limit=MAX_TEXT_CHARACTERS, empty=True)
        if bytes_digest(self.replacement.encode()) != hex_digest(self.replacement_sha256, "text edit replacement digest"):
            raise RecordIntegrityError("text edit replacement does not match its digest")

    def apply(self, content: bytes) -> bytes:
        if bytes_digest(content) != self.file_sha256:
            raise Refused(Refusal.TEXT_TARGET_MISMATCH, [self.path])
        try:
            original = content.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused(Refusal.TEXT_TARGET_MISMATCH, [self.path]) from None
        if original.count(self.anchor) != 1:
            raise Refused(Refusal.TEXT_TARGET_MISMATCH, [self.path])
        return original.replace(self.anchor, self.replacement, 1).encode()


@dataclass(frozen=True)
class PriorResult:
    """An earlier run in the study, bound to what its close record says: the scientific label, the forecast outcome and the
    falsifier result. A brief that names a result its earlier run did not record is refused."""

    slot: int
    scientific: Scientific

    def __post_init__(self) -> None:
        integer(self.slot, "prior result slot", minimum=1, maximum=STUDY_SLOTS)
        if not isinstance(self.scientific, Scientific):
            raise RecordIntegrityError("prior result: expected a scientific block")


def registry_key(mechanism_class: str, product_surface: str, direction: str, allowed_files: Sequence[str]) -> str:
    """The deterministic key of a brief's coarse classification: frozen words, the direction and the sorted files.

    It is a repeat-review trigger, not the identity of a mechanism. The same recipe can avoid it by naming one more test file,
    and different mechanisms can share it, so a match is not proof of equivalence and a miss is not proof of novelty. Admission
    uses it only to demand an explicit repeat label for earlier claims that share it; nothing here stops a relabelled idea."""
    return sha256_text(canonical_json([mechanism_class, product_surface, direction, sorted(allowed_files)]))


@dataclass(frozen=True)
class Brief:
    mechanism_class: str
    product_surface: str
    direction: str
    mechanism: str
    route: str
    forecast: Forecast
    falsifier: Falsifier
    allowed_files: tuple[str, ...]
    acceptance_tests: tuple[str, ...]
    prior_results: tuple[PriorResult, ...]
    repeat_of: tuple[int, ...]
    text_only: tuple[TextEdit, ...] | None
    schema: str = SCHEMA
    record: str = "research_brief"

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != "research_brief":
            raise RecordIntegrityError("unknown brief record")
        choice(self.mechanism_class, MECHANISM_CLASSES, "mechanism class")
        choice(self.product_surface, PRODUCT_SURFACES, "product surface")
        choice(self.direction, DIRECTIONS, "direction")
        text(self.mechanism, "mechanism", limit=2000)  # chosen
        choice(self.route, stats.ROUTES, "route")
        if not self.allowed_files or list(self.allowed_files) != sorted(set(self.allowed_files)):
            raise RecordIntegrityError("allowed files must be nonempty, sorted and unique")
        for path in self.allowed_files:
            _scoped_path(path)
        if not self.acceptance_tests or len(self.acceptance_tests) > 50 or any(  # chosen
                type(name) is not str or not _SAFE_TEST.fullmatch(name) for name in self.acceptance_tests):
            raise RecordIntegrityError("acceptance tests must be a bounded list of test names")
        slots = [item.slot for item in self.prior_results]
        if slots != sorted(set(slots)):
            raise RecordIntegrityError("prior results must be sorted by slot and unique")
        if list(self.repeat_of) != sorted(set(self.repeat_of)) or not set(self.repeat_of) <= set(slots):
            raise RecordIntegrityError("a repeat label must name prior results")
        if self.text_only is not None:
            paths = [edit.path for edit in self.text_only]
            if not paths or sorted(paths) != list(self.allowed_files):
                raise RecordIntegrityError("a text-only brief edits exactly its allowed files, once each")

    @property
    def identity(self) -> str:
        return digest(self)

    @property
    def registry_key(self) -> str:
        return registry_key(self.mechanism_class, self.product_surface, self.direction, self.allowed_files)

    @classmethod
    def from_dict(cls, raw: object) -> Brief:
        return make(cls, raw, "brief", forecast=nested(Forecast, "forecast"), falsifier=nested(Falsifier, "falsifier"),
                    allowed_files=sequence(), acceptance_tests=sequence(), repeat_of=sequence(),
                    prior_results=sequence(_prior_result), text_only=optional(sequence(nested(TextEdit, "text edit"))))


def _prior_result(raw: object) -> PriorResult:
    return make(PriorResult, raw, "prior result", scientific=nested(Scientific, "scientific block"))


def evaluate_forecast(brief: Brief, measurements: Mapping[str, Decimal | None]) -> tuple[str, str]:
    """(forecast outcome, falsifier result) from measured receipts; unmeasured stays unknown."""
    measured = measurements.get(f"{brief.forecast.metric}:{brief.forecast.units}")
    forecast = ("unknown" if measured is None else
                "inside" if Decimal(str(brief.forecast.low)) <= measured <= Decimal(str(brief.forecast.high)) else "outside")
    observed = measurements.get(f"{brief.falsifier.metric}:{brief.falsifier.units}")
    falsifier = ("unknown" if observed is None else
                 "true" if FALSIFIER_OPERATORS[brief.falsifier.op](observed, Decimal(str(brief.falsifier.threshold))) else "false")
    return forecast, falsifier


@dataclass(frozen=True)
class PinnedFile:
    path: str
    sha256: str

    def __post_init__(self) -> None:
        if type(self.path) is not str or not os.path.isabs(self.path):
            raise RecordIntegrityError("pinned file path must be absolute")
        hex_digest(self.sha256, "pinned file digest")


@dataclass(frozen=True)
class RoleBinding:
    role: usage.Role
    model: str
    effort: str

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "role", usage.Role(self.role))
        except ValueError:
            raise RecordIntegrityError("role: outside the usage vocabulary") from None
        if self.role is not usage.Role.RUN:
            raise RecordIntegrityError("this controller binds only the run role")
        text(self.model, "model", limit=100)
        text(self.effort, "effort", limit=50)


def pins(raw: object) -> dict[str, PinnedFile]:
    if type(raw) is not dict:
        raise RecordIntegrityError("pinned files must be a mapping")
    return {name: make(PinnedFile, pin, "pinned file") for name, pin in raw.items()}


@dataclass(frozen=True)
class Binding:
    """Everything the controller needs from outside: paths, expected digests and fixed limits.

    ``policy_sha256`` names the approved policy; ``slots`` and ``vocabulary_sha256`` tie it to what this code enforces, so a
    change to the slot count or the frozen vocabulary needs a binding that names it. The quota route and the Codex
    executable are hashed with the rest, so a change to any of them fails the next identity check.
    """

    repository: Path
    state_root: Path
    work_root: Path
    runs_root: Path
    study_id: str
    envelope_id: str
    policy_sha256: str
    slots: int
    vocabulary_sha256: str
    minimum_remaining_usd: Decimal
    per_run_max_usd: Decimal
    accepted_settlements_sha256: str | None
    pinned_files: Mapping[str, PinnedFile]
    role: RoleBinding
    route_identity: str
    account_id: str
    window_minutes: int
    codex_home: Path
    codex: str
    runtime_roots: tuple[Path, ...]
    protected_paths: tuple[Path, ...]
    qualification_probe: Path
    agent_environment: Mapping[str, str]
    envelope_command: tuple[str, ...]
    interpreter: str

    def __post_init__(self) -> None:
        for path in (self.repository, self.state_root, self.work_root, self.runs_root, self.qualification_probe, self.codex_home,
                     *self.runtime_roots, *self.protected_paths):
            if not Path(path).is_absolute():
                raise RecordIntegrityError("binding paths must be absolute")
        if type(self.study_id) is not str or not SAFE_NAME.fullmatch(self.study_id):
            raise RecordIntegrityError("study id must be a plain name")
        text(self.envelope_id, "envelope id", limit=200)
        hex_digest(self.policy_sha256, "policy digest")
        hex_digest(self.vocabulary_sha256, "vocabulary digest")
        if self.slots != STUDY_SLOTS or self.vocabulary_sha256 != VOCABULARY_SHA256:
            raise RecordIntegrityError("the binding approves another slot count or vocabulary than this controller enforces")
        if self.accepted_settlements_sha256 is not None:
            hex_digest(self.accepted_settlements_sha256, "accepted settlements digest")
        if (not self.envelope_command or not os.path.isabs(self.interpreter) or not os.path.isabs(self.codex) or
                self.minimum_remaining_usd < 0 or self.per_run_max_usd <= 0):
            raise RecordIntegrityError("binding limits are invalid")
        if any(type(key) is not str or type(value) is not str for key, value in self.agent_environment.items()):
            raise RecordIntegrityError("the agent environment must map names to text")
        try:
            self.quota_route
        except ValueError as error:
            raise RecordIntegrityError("the quota route is invalid") from error

    @property
    def quota_route(self) -> QuotaRoute:
        return QuotaRoute(self.route_identity, self.account_id, self.window_minutes)

    @property
    def identity(self) -> str:
        return digest(self)

    @classmethod
    def from_dict(cls, raw: object) -> Binding:
        return make(cls, raw, "binding", repository=Path, state_root=Path, work_root=Path, runs_root=Path,
                    minimum_remaining_usd=amount, per_run_max_usd=amount, pinned_files=pins, role=nested(RoleBinding, "role"),
                    codex_home=Path, runtime_roots=sequence(Path), protected_paths=sequence(Path), qualification_probe=Path,
                    agent_environment=dict, envelope_command=sequence())


def load_binding(path: Path) -> Binding:
    return Binding.from_dict(load(Path(path)))


@dataclass(frozen=True)
class StartAuthority:
    """The supervisor's start instruction. ``recurring`` names a finite study, envelope and expiry."""

    kind: str
    quote: str
    study_id: str
    envelope_id: str
    expires_at: int | None

    def __post_init__(self) -> None:
        choice(self.kind, ("explicit", "recurring"), "authority kind")
        text(self.quote, "authority quote", limit=2000)  # chosen
        text(self.study_id, "authority study", limit=100)
        text(self.envelope_id, "authority envelope", limit=200)
        if (self.kind == "recurring") != (self.expires_at is not None):
            raise RecordIntegrityError("only recurring authority carries an expiry")
        if self.expires_at is not None:
            integer(self.expires_at, "authority expiry")

    @property
    def identity(self) -> str:
        return digest(self)


@dataclass(frozen=True)
class AdmissionRequest:
    study_id: str
    slot: int
    route: str
    brief_sha256: str
    policy_sha256: str
    authority: StartAuthority
    incumbent: str
    role: RoleBinding
    spec: Record
    grant: Record
    schema: str = SCHEMA
    record: str = "admission_request"

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != "admission_request":
            raise RecordIntegrityError("unknown admission request")
        text(self.study_id, "study id", limit=100)
        integer(self.slot, "slot", minimum=1, maximum=STUDY_SLOTS)
        choice(self.route, stats.ROUTES, "route")
        hex_digest(self.brief_sha256, "brief digest")
        hex_digest(self.policy_sha256, "policy digest")
        if type(self.incumbent) is not str or not re.fullmatch(r"[0-9a-f]{40}", self.incumbent):
            raise RecordIntegrityError("incumbent must be a full commit id")
        if type(self.spec) is not dict or type(self.grant) is not dict:
            raise RecordIntegrityError("spec and grant must be records")

    @property
    def identity(self) -> str:
        return digest(self)

    @classmethod
    def from_dict(cls, raw: object) -> AdmissionRequest:
        return make(cls, raw, "admission request", authority=nested(StartAuthority, "authority"), role=nested(RoleBinding, "role"))


@dataclass(frozen=True)
class EnvelopeLedger:
    """What the accounting replay says. ``research_ids`` lists every run the replay saw."""

    envelope_id: str
    state: str
    budget_accounted: bool
    usage_known: bool
    faults: tuple[str, ...]
    remaining_usd: Decimal | None
    next_run_max_usd: Decimal | None
    unresolved_reservation_usd: Decimal
    research_ids: frozenset[str]
    settlements_sha256: str | None
    ledger_sha256: str
    observed_at: float
    requested_checkpoint: str | None = None


def _amount(value: object) -> Decimal | None:
    if value is None:
        return None
    if type(value) is not str:
        raise RecordIntegrityError("replay amount must be a decimal string")
    return Decimal(value)


def ledger_from_replay(raw: object) -> EnvelopeLedger:
    """Decode the accounting replay's JSON; any missing or mistyped field is a refusal upstream."""
    try:
        ids = frozenset(entry["report"].get("research_id") or entry["report"]["confirmation_id"] for entry in raw["runs"])
        settlements = raw["administrative_settlements"]
        return EnvelopeLedger(
            envelope_id=text(raw["envelope_id"], "envelope id", limit=200), state=text(raw["state"], "ledger state"),
            budget_accounted=raw["budget_accounted"] is True, usage_known=raw["usage_known"] is True,
            faults=tuple(sorted(str(item["reason"]) for item in raw["faults"])),
            remaining_usd=_amount(raw["remaining_api_equivalent_usd"]), next_run_max_usd=_amount(raw["next_run_max_api_equivalent_usd"]),
            unresolved_reservation_usd=_amount(raw["unresolved_reservation_api_equivalent_usd"]) or Decimal(0), research_ids=ids,
            settlements_sha256=sha256_text(canonical_json(settlements)) if settlements else None,
            ledger_sha256=sha256_text(canonical_json(raw)), observed_at=datetime.fromisoformat(raw["replayed_at"]).timestamp(),
            requested_checkpoint=optional(lambda value: hex_digest(value, "checkpoint run"))(raw.get("requested_checkpoint")))
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as error:
        raise RecordIntegrityError("replay fields are missing or malformed") from error


def command_envelope(command: Sequence[str], cwd: Path, environment: Mapping[str, str] | None = None) -> Callable[[], EnvelopeLedger]:
    """The accounting replay as a subprocess. It runs under ``ENVELOPE_TIMEOUT_SECONDS`` with the allowlisted environment and at
    most ``ENVELOPE_OUTPUT_LIMIT_BYTES`` of output, through ``capture_command``, which reaps what it started. It prints its ledger
    even when it holds, so a nonzero exit is decoded, not trusted. No alarm wraps it."""

    def read() -> EnvelopeLedger:
        try:
            done = capture_command(list(command), cwd=cwd, env=child_environment() if environment is None else environment,
                                   timeout_seconds=ENVELOPE_TIMEOUT_SECONDS, output_limit=ENVELOPE_OUTPUT_LIMIT_BYTES)
        except (OSError, ValueError, ContainmentError, subprocess.SubprocessError):
            raise Refused(Refusal.ACCOUNTING_UNRESOLVED) from None
        try:
            return ledger_from_replay(decode_record_json(done.stdout))
        except RecordIntegrityError:
            raise Refused(Refusal.ACCOUNTING_UNRESOLVED) from None

    return read


@dataclass(frozen=True)
class RunRecords:
    """The research spec and grant as decoded by the research controller."""

    research_id: str
    grant_id: str
    route: str
    output_root: Path
    product_root: Path
    baseline: str
    controller_source_commit: str
    corpus_commit: str
    max_usd: Decimal
    max_attempts: int
    expected: Mapping[str, str]
    live: bool
    spec: object
    grant: object


QUALIFICATION_RECEIPT = "qualification"  # the name the relay gives the qualification answer under ``detail``
# Every receipt a response can carry under ``detail``. Each is shown once, by the call that earned it, and no repeat shows one.
RECEIPT_NAMES = (research.REGISTRATION, research.TERMINAL, QUALIFICATION_RECEIPT)


def _running_sessions(payload: Record) -> Iterator[int]:
    """The session ids that the output of an ``exec`` call shows for a process still running: a text block that is a unified-exec
    result naming a ``session_id`` and no ``exit_code`` (as of Codex 0.162.0, ``ExecCommandToolOutput``, ``code_mode_result``), where
    the id is one a poll program can name (``launch.poll_program``). The proof's output parser (``_native_execution_outputs``) takes
    finished results only, which is the one fact this reads that it drops."""
    blocks = payload.get("output")
    for block in blocks if type(blocks) is list else ():
        if type(block) is not dict or block.get("type") != "input_text" or type(block.get("text")) is not str:
            continue
        try:
            captured = decode_record_json(block["text"])
        except ValueError:
            continue
        session = captured.get("session_id") if type(captured) is dict and "exit_code" not in captured else None
        if type(session) is int and 0 <= session <= launch.MAX_SESSION_NUMBER:
            yield session


class BenchResearch:
    """The research controller of this checkout, ``bench/research.py``."""

    def decode(self, spec: Record, grant: Record) -> RunRecords:
        parsed = research.ResearchSpec.from_dict(spec)
        allowance = research.ResearchGrant.from_dict(grant)
        allowance.assert_scope(parsed)
        return RunRecords(
            research_id=parsed.identity, grant_id=allowance.identity, route=parsed.route, output_root=Path(parsed.config.output_root),
            product_root=Path(parsed.product_root), baseline=parsed.initial_baseline,
            controller_source_commit=parsed.controller_source_commit, corpus_commit=parsed.preparation_consent.source_commit,
            max_usd=Decimal(str(allowance.max_usd)), max_attempts=allowance.max_attempts,
            expected=research.frozen_identities(parsed), live=parsed.live, spec=parsed, grant=allowance)

    def current(self, records: RunRecords) -> Mapping[str, str]:
        return research.current_identities(records.spec)

    def check(self, records: RunRecords) -> None:
        """The read-only checks of a definition, which a refusal must precede the claim of a slot: a controller commit that
        does not hold the running sources is its own refusal."""
        try:
            research.check_research(records.spec, records.grant)
        except research.ControllerSourceError as error:
            raise Refused(Refusal.CONTROLLER_SOURCE_MISMATCH, [error.fault]) from None

    def prefetch(self, records: RunRecords) -> None:
        research.prefetch_dependencies(records.spec)

    def initialize(self, records: RunRecords) -> None:
        research.initialize_research(records.spec, records.grant)

    def preflight_start_record(self, records: RunRecords) -> Record | None:
        return self._saved(records, "preflight-start.json")

    def preflight_record(self, records: RunRecords) -> Record | None:
        return self._saved(records, "preflight.json")

    @staticmethod
    def _saved(records: RunRecords, name: str) -> Record | None:
        return research.read_record(records.output_root, name) if (records.output_root / name).is_file() else None

    def begin_preflight(self, records: RunRecords, *, trace: Path, goal_reading: Record) -> Record:
        return research.begin_preflight(records.output_root, trace=trace, goal_reading=goal_reading, grant=records.grant)

    def complete_preflight(self, records: RunRecords, *, goal_reading: Record) -> Record:
        return research.complete_preflight(records.output_root, goal_reading=goal_reading, grant=records.grant)

    def register(self, records: RunRecords, proposal: Record, *, goal_reading: Record) -> Record:
        """Register the proposal and return research's registration receipt, ``created`` included."""
        return research.registration_receipt(*research.register_proposal(
            records.output_root, dict(proposal), grant=records.grant, goal_reading=goal_reading))

    def scope_fault(self, records: RunRecords, candidate: str) -> str | None:
        return research.scope_fault(records.spec, candidate)

    def advance_argv(self, records: RunRecords, *, interpreter: str, grant: Path, goal_reading: Path) -> list[str]:
        # One attempt per call, so the controller can recheck identities before every spawn.
        return [interpreter, "-I", str(research.__file__), "advance", str(records.output_root), "--grant", str(grant),
                "--goal-reading", str(goal_reading), "--stop-after", "1"]

    def native_turn(self, records: RunRecords, start: Record) -> tuple[str, bool] | None:
        """The turn the run's rollout is in now and whether it is an active automatic Goal turn, read from the saved preflight-start
        boundary with the observer the continuation proof uses (``verify_continuation``), so forbidden input, an aborted turn or a
        changed Goal raise ``RecordIntegrityError`` exactly where the proof would. None when the rollout shows no turn after the
        boundary."""
        last = None
        for _, _, turn, active in self._turn_records(records, start):
            last = (turn, active)
        return last

    @staticmethod
    def _turn_records(records: RunRecords, start: Record) -> Iterator[tuple[Record, object, str, bool]]:
        """The proof's own walk over the rollout from the saved preflight-start boundary (``_native_continuation_records``): each
        record with the turn it is in and whether that turn is an active automatic Goal turn."""
        context = start["context"]
        return research._native_continuation_records(context, records.research_id, research.complete_trace_size(Path(context["trace_path"])))

    @classmethod
    def _exec_outputs(cls, records: RunRecords, start: Record) -> Iterator[tuple[str, str, Record]]:
        """Each output of an ``exec`` call that began in an active automatic Goal turn and was recorded in the same turn, in the
        order of the rollout, as the call's id, its source and the output record. The window and the observer are the proof's own
        (``_native_continuation_records``); the call and its output are paired as ``verify_continuation`` pairs them."""
        calls: dict[str, tuple[str, str]] = {}
        for record, _, turn, automatic in cls._turn_records(records, start):
            if record.get("type") != "response_item":
                continue
            payload = record["payload"]
            kind = payload.get("type")
            if kind == "custom_tool_call" and payload.get("name") == "exec":
                call_id = payload.get("call_id")
                require_text(call_id, "native execution call")
                if call_id in calls:
                    raise RecordIntegrityError("duplicate native execution call")
                source = payload.get("input")
                calls[call_id] = (turn if automatic else "", source if type(source) is str else "")
            elif kind == "custom_tool_call_output" and automatic and calls.get(payload.get("call_id"), ("", ""))[0] == turn:
                yield payload["call_id"], calls[payload["call_id"]][1], payload

    def receipt_shown(self, records: RunRecords, start: Record, name: str, receipt: Record) -> bool:
        """Whether the run agent was shown ``receipt`` under ``name`` in the form ``verify_continuation`` reads it: in the output of an
        ``exec`` call that began in an active automatic Goal turn and finished in the same turn, as one JSON object whose ``detail``
        holds it. The window, the observer and the output parser are the proof's own (``_native_continuation_records``,
        ``_native_execution_outputs``, ``_shown_receipts``); only the walk over them is repeated here, for a receipt that the proof
        reads at close and the controller must be sure of before it spends. A bare ``wait`` output is not an ``exec`` call's."""
        wanted = canonical_json(receipt)
        return any(self._payload_shows(payload, name, wanted) for _, _, payload in self._exec_outputs(records, start))

    @staticmethod
    def _payload_shows(payload: Record, name: str, wanted: str) -> bool:
        """Whether an output of the ``exec`` call recorded as ``payload`` shows the receipt ``name`` whose canonical text is
        ``wanted``, as the proof reads it (``_native_execution_outputs``, ``_shown_receipts``)."""
        return any(canonical_json(research._shown_receipts(output).get(name)) == wanted
                   for output in research._native_execution_outputs(payload))

    def qualification_collected(self, records: RunRecords, start: Record, receipt: Record, client: str) -> bool:
        """Whether the rollout shows the qualification answer ``receipt`` collected the way a long request must be, from the client at
        ``client``: an ``exec`` call whose whole source is the qualification start program for that client returned while the client was
        still running (its output names a ``session_id`` and no ``exit_code``), and a later ``exec`` call whose whole source is the poll
        program for that session printed the finished result, which holds ``receipt`` in the form ``receipt_shown`` reads. The programs
        are ``launch.qualification_start_program`` and ``launch.poll_program``, the ones the run agent was told to write. A source is
        compared whole because a part of it does not say what the call did: a poll named in a comment or a string, a session given as
        ``17 + 1``, or a result changed before it is printed. The answer is held for longer than the first call waits, so an answer the
        first call itself printed was not a yielded process's, and one collected by a bare ``wait`` is not read at all. As of Codex
        0.162.0 a finished unified-exec result carries no session id (``ExecCommandToolOutput``, ``code_mode_result``), so the recorded
        source of the collecting call is what names the process. A running process that another call showed is not the client's, and a
        poll that found the client still running adds nothing. What stays trusted is the host's record of each call's source and
        output, and that the host's tools return the process's own output to the program that prints it; the marker in the answer,
        printed by the one client execution the relay answered, says that process was the client."""
        wanted = canonical_json(receipt)
        started = launch.qualification_start_program(client)
        running: set[int] = set()
        for _, source, payload in self._exec_outputs(records, start):
            if launch.is_recorded_program(source, started):
                running.update(_running_sessions(payload))
            elif any(launch.is_recorded_program(source, launch.poll_program(number)) for number in running):
                if self._payload_shows(payload, QUALIFICATION_RECEIPT, wanted):
                    return True
        return False

    def report(self, records: RunRecords) -> Record:
        return research.report_research(records.output_root)

    def terminal_receipt(self, records: RunRecords) -> Record:
        """Research's compact terminal receipt for the report as replayed now: the digest of that report, nothing of it."""
        return research.terminal_receipt(research.report_research(records.output_root))

    def verify_continuation(self, records: RunRecords, evidence: Record) -> Record:
        return research.verify_continuation(records.output_root, evidence)

    def measurements(self, report: Record) -> dict[str, Decimal | None]:
        """The report's measurements, keyed as ``research.MEASUREMENT_KEYS``. Research reports them for a completed assessment;
        a run rejected before any trial carries none, which gives an empty mapping, and the forecast and falsifier stay
        unknown."""
        raw = report.get("measurements", {})
        if type(raw) is not dict or not set(raw) <= set(research.MEASUREMENT_KEYS):
            raise RecordIntegrityError("measurements must be an object keyed by research's measurement names")
        return {key: None if value is None else Decimal(value) for key, value in raw.items()}


@dataclass(frozen=True)
class Needle:
    identifier: str
    text: str
    token: bool


@dataclass(frozen=True)
class ScanCorpus:
    needles: tuple[Needle, ...]


@dataclass(frozen=True)
class ScanResult:
    """``flagged`` holds the run for review; a clean scan is not a finding that the change is free of special-casing."""

    flagged: bool
    match_ids: tuple[str, ...]
    limitations: tuple[str, ...] = SCAN_LIMITATIONS


def _squash(line: str) -> str:
    return " ".join(line.split())


def _distinctive_lines(content: bytes) -> Iterator[tuple[int, str]]:
    try:
        lines = content.decode().splitlines()
    except UnicodeDecodeError:
        return
    for ordinal, line in enumerate(lines, 1):
        squashed = _squash(line)
        if len(squashed) >= MIN_FRAGMENT_CHARACTERS and len(set(squashed)) >= MIN_FRAGMENT_SYMBOLS:
            yield ordinal, squashed


def listed_files(repository: Path, commit: str, reference: str) -> list[str]:
    """The files ``reference`` names in ``commit``: itself when it is a file, everything under it when it is a directory."""
    listed = _git(repository, "ls-tree", "-r", "--name-only", "-z", commit, "--", reference).decode().split("\0")
    return sorted(filter(None, listed))


def load_scan_corpus(repository: Path, commit: str) -> ScanCorpus:
    """Needles from the task list, its fixtures and its gold, read from the blobs of ``commit``, so the corpus is what that
    commit holds and never what the work tree holds now. Gold is read here, on the trusted side, and only its line ordinals ever
    leave: an identifier names a task and a line number, never content. The reads do not go through the harness's consented
    reader, which takes a consent object this port does not have and reads the work tree to compare it with the blob."""
    tasks = decode_record_json(_git(repository, "cat-file", "blob", f"{commit}:bench/tasks/tasks.json"))
    needles = []
    for task in tasks:
        task_id = task["id"]
        needles.append(Needle("task:" + task_id, task_id, True))
        references = [("fixture", reference) for reference in (*task.get("input_files", []), *(task.get("support_files") or []))]
        if task.get("expected_output"):
            references.append(("gold", task["expected_output"]))
        for kind, reference in references:
            needles.append(Needle(f"{kind}_name:{task_id}", Path(reference).name, True))
            for path in listed_files(repository, commit, reference):
                content = _blob(repository, commit, path)
                needles.extend(Needle(f"{kind}:{task_id}#{ordinal}", line, False) for ordinal, line in _distinctive_lines(content or b""))
    return ScanCorpus(tuple(needles))


def scan_added(added: Sequence[str], corpus: ScanCorpus, *, common: str = "") -> ScanResult:
    """Match added lines against the corpus. A needle already present in ``common`` (the changed files before the change) is not
    novel and is skipped, so ordinary syntax and shared words do not flag a change."""
    lines = [_squash(line) for line in added]
    squashed_common = _squash(common)
    found = set()
    for needle in corpus.needles:
        if needle.token:
            pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(needle.text) + r"(?![A-Za-z0-9_])")
            present = any(pattern.search(line) for line in lines)
            familiar = bool(pattern.search(squashed_common))
        else:
            present = any(needle.text in line for line in lines)
            familiar = needle.text in squashed_common
        if present and not familiar:
            found.add(needle.identifier)
    ordered = tuple(sorted(found)[:MAX_DETAIL_IDENTIFIERS])
    return ScanResult(bool(ordered), ordered)


def default_interrupt() -> None:
    """Run in a freshly forked child. A non-interactive shell starts a background job with SIGINT ignored (checked with zsh 5.9
    and bash 3.2.57 on macOS 26.7.1), and the child must still be interruptible so it can unwind its own cleanup."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _popen(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], stdout: IO[bytes], stderr: IO[bytes]) -> subprocess.Popen:
    return subprocess.Popen(list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                            start_new_session=True, preexec_fn=default_interrupt)


@dataclass(frozen=True)
class Ports:
    """Everything the controller reaches outside itself through, injected so tests use doubles.

    ``quota`` returns one passive account observation (or None) for a route, as ``quota.py`` decodes it; ``inventory`` digests the
    run session's configuration, as ``inventory.py`` does: called with nothing it reads the files every session depends on, and
    called with the work directory of a prepared launch it reads what that launch consumes. ``prepare_launch`` builds and verifies
    that launch from the generated configuration, once, at admission. Without any of these admission refuses, and without the
    inventory a close holds for review. ``end_owned`` and ``clock`` are also what the stop path in ``records.py`` asks of its caller.
    """

    research: BenchResearch
    envelope: Callable[[], EnvelopeLedger]
    quota: Callable[[QuotaRoute], QuotaObservation | None] | None = None
    inventory: Callable[..., Inventory] | None = None
    prepare_launch: Callable[[Path, str, Path], launch.LaunchPlan] | None = None
    scan_corpus: Callable[[Path, str], ScanCorpus] = load_scan_corpus
    qualify: Callable[..., Record] = containment.qualify_run_agent_config
    process_state: Callable[[int], ProcessState | None] = process_state
    process_holder: Callable[[int], ProcessIdentity | None] = process_holder
    end_owned: Callable[[ProcessIdentity], str] = stop_owned
    popen: Callable[..., subprocess.Popen] = _popen
    clock: Callable[[], float] = time.time


def session_inventory(binding: Binding, launcher: launch.Launcher | None = None) -> Callable[..., Inventory]:
    """The inventory of the run session's nonsecret configuration, for the Codex executable that is qualified. Given the work
    directory of a prepared launch it reads what that launch consumes (``launch.Launcher.inventory``)."""
    launcher = launcher or launch.Launcher(launch.Machine.system())

    def read(work: Path | None = None) -> Inventory:
        if work is None:
            return configuration_inventory(run_session_entries(codex_home=binding.codex_home, codex=Path(binding.codex)))
        return launcher.inventory(codex=Path(binding.codex), home=binding.codex_home, work=work)

    return read


def session_launch(binding: Binding, launcher: launch.Launcher | None = None) -> Callable[[Path, str, Path], launch.LaunchPlan]:
    """Builds the launch plan for the generated configuration under the binding's executable, home, model and effort."""
    launcher = launcher or launch.Launcher(launch.Machine.system())

    def prepare(work: Path, config: str, export: Path) -> launch.LaunchPlan:
        return launcher.prepare(codex=binding.codex, home=binding.codex_home, work=work, export=export, model=binding.role.model,
                                effort=binding.role.effort, config=config)

    return prepare


def default_ports(binding: Binding, *, quota: Callable[[QuotaRoute], QuotaObservation | None] | None = None) -> Ports:
    """The ports of a real launch. A quota reader is injected by the caller that holds the authority to make the Codex call it
    needs; without one, admission refuses."""
    launcher = launch.Launcher(launch.Machine.system())
    return Ports(research=BenchResearch(), envelope=command_envelope(binding.envelope_command, binding.repository), quota=quota,
                 inventory=session_inventory(binding, launcher), prepare_launch=session_launch(binding, launcher))


@dataclass(frozen=True)
class Observation:
    identities: Mapping[str, str]
    inventory: Inventory


def observe_identities(binding: Binding, records: RunRecords, ports: Ports, work: Path | None = None) -> Observation:
    """Digests of everything a run must not change under: pinned files, research sources, the configuration inventory, the
    checkout's tree and the binding itself, the route the run is judged by, and each launch component (``COMPONENTS``: the
    controller, the modules it imports, the relay and its client, and the qualification commands). Computed fresh each time, never
    taken from a caller; the route is the one the run's saved definition names. With ``work`` the inventory is the one of the launch
    prepared there."""
    if ports.inventory is None:
        raise Refused(Refusal.INVENTORY_UNAVAILABLE)
    try:
        configuration = ports.inventory() if work is None else ports.inventory(work)
    except InventoryRefused as error:
        raise Refused(Refusal.INVENTORY_UNAVAILABLE, [error.reason_code]) from None
    identities = {"binding": binding.identity, "policy": binding.policy_sha256, "inventory": configuration.digest,
                  "incumbent_tree": _checkout_tree(binding.repository), "route": records.route}
    if CHECKPOINT_CLOSE in binding.pinned_files:
        identities["controller_tree"] = identities["incumbent_tree"]
        identities["incumbent_tree"] = _git(binding.repository, "rev-parse", "--verify", records.baseline + "^{tree}").decode().strip()
    for name, pin in sorted(binding.pinned_files.items()):
        identities["file." + name] = file_digest(Path(pin.path))
    identities.update({"research." + name: value for name, value in ports.research.current(records).items()})
    identities.update({"component." + name: value for name, value in component_digests().items()})
    return Observation(identities, configuration)


def changed_identities(frozen: Mapping[str, str], fresh: Mapping[str, str]) -> list[str]:
    return sorted(name for name in {*frozen, *fresh} if frozen.get(name) != fresh.get(name))


def source_faults(binding: Binding, incumbent: str, *, controller: str | None = None) -> list[str]:
    """Recovery can use a later controller commit only with the original product and corpus."""
    faults = []
    expected = incumbent
    if CHECKPOINT_CLOSE in binding.pinned_files and controller is not None:
        expected = controller
        if _git(binding.repository, "diff", "--name-only", "-z", incumbent, controller, "--", *PROTECTED_PRODUCT_PATHS):
            faults.append("checkpoint_product")
    if _git(binding.repository, "rev-parse", "--verify", "HEAD^{commit}").decode().strip() != expected:
        faults.append("head")
    if _git(binding.repository, "diff", "--name-only", "-z", "HEAD", "--", *PROTECTED_PRODUCT_PATHS):
        faults.append("tracked_changes")
    if _git(binding.repository, "ls-files", "--others", "--exclude-standard", "-z", "--", *PROTECTED_PRODUCT_PATHS):
        faults.append("untracked_files")
    return faults


def _research_roots(binding: Binding) -> Iterator[Path]:
    """Every research root under ``runs_root``. A symlink is never followed. The lock scan and the survivor scan both use this,
    so they cannot see different sets of runs."""
    if binding.runs_root.is_dir():
        for root in sorted(binding.runs_root.iterdir()):
            if root.is_dir() and not root.is_symlink():
                yield root


def _registry_identities(root: Path) -> set[ProcessIdentity]:
    identities = set()
    for registry in sorted(root.glob("iterations/*/*/campaign/attempts/*/workspace/control/registry")):
        closed = registry / "closed"
        if closed.is_file():
            identities.add(ProcessIdentity(**decode_record_json(closed.read_bytes())["owner"]))
        for path in sorted(registry.glob("shell-*.json")):
            raw = decode_record_json(path.read_bytes())
            identities.update((ProcessIdentity(**raw["identity"]), ProcessIdentity(**raw["parent"])))
    return identities


def recorded_identities(store: Store, binding: Binding) -> set[ProcessIdentity]:
    """Every process identity any earlier run recorded: the controller's own children and the trial registries. Metadata that
    cannot be read is ambiguous ownership, and ambiguity refuses."""
    identities: set[ProcessIdentity] = set()
    try:
        for claim in store.claims():
            identities.update(store.run(claim).owned())
        for root in _research_roots(binding):
            identities |= _registry_identities(root)
    except UNAVAILABLE:
        raise Refused(Refusal.OWNERSHIP_AMBIGUOUS) from None
    return identities


def live_survivors(identities: Sequence[ProcessIdentity], ports: Ports) -> list[ProcessIdentity]:
    """Recorded processes still running as that exact process. No signal is ever sent from here, and a PID that now belongs to
    something else is not a survivor. A PID ``process_state`` cannot read, such as another user's process, is asked of
    ``process_holder``: a holder that started at another time, or none, is not the recorded process; the recorded process itself,
    or a holder that cannot be read either, is ambiguous ownership and refuses."""
    survivors = []
    for identity in sorted(identities, key=lambda item: (item.pid, item.seconds, item.microseconds)):
        try:
            if is_live(identity, ports.process_state, ports.process_holder):
                survivors.append(identity)
        except ContainmentError:
            raise Refused(Refusal.OWNERSHIP_AMBIGUOUS, [f"pid:{identity.pid}"]) from None
    return survivors


def _check_ledger(binding: Binding, ledger: EnvelopeLedger, store: Store, now: float) -> None:
    """Every replay needs the same envelope, settlement authority and coverage, including at close."""
    if (ledger.envelope_id != binding.envelope_id or ledger.state != "accounted" or not ledger.budget_accounted or
            ledger.faults or ledger.unresolved_reservation_usd != 0):
        raise Refused(Refusal.ACCOUNTING_UNRESOLVED, ledger.faults)
    pin = binding.pinned_files.get(CHECKPOINT_CLOSE)
    if ledger.requested_checkpoint is not None or pin is not None:
        source = store.claim_for_run(ledger.requested_checkpoint) if ledger.requested_checkpoint else None
        if (source is None or pin is None or pin.path != str(store.run(source).dir / "close.json") or
                file_digest(Path(pin.path)) != pin.sha256):
            raise Refused(Refusal.ACCOUNTING_UNRESOLVED, ["checkpoint_scope"])
    if not ledger.usage_known and (ledger.settlements_sha256 is None or
                                   ledger.settlements_sha256 != binding.accepted_settlements_sha256):
        raise Refused(Refusal.SETTLEMENT_UNACCEPTED)
    # Both times are this host's clock, so the skew allowance is the quota read's.
    if ledger.observed_at < now - LEDGER_MAX_AGE_SECONDS or ledger.observed_at > now + CLOCK_SKEW_SECONDS:
        raise Refused(Refusal.ACCOUNTING_STALE, ["age"])
    initialized = [claim.research_id for claim in store.claims() if store.run(claim).exists("initialized.json")]
    if any(identity not in ledger.research_ids for identity in initialized):
        raise Refused(Refusal.ACCOUNTING_STALE, ["prior_run_missing"])


def check_accounting(binding: Binding, ledger: EnvelopeLedger, records: RunRecords, store: Store, now: float) -> None:
    _check_ledger(binding, ledger, store, now)
    if ledger.remaining_usd is None or ledger.next_run_max_usd is None or ledger.remaining_usd < binding.minimum_remaining_usd:
        raise Refused(Refusal.ALLOCATION_MISMATCH, ["remaining"])
    if not (min(binding.per_run_max_usd, ledger.remaining_usd) == records.max_usd == ledger.next_run_max_usd):
        raise Refused(Refusal.ALLOCATION_MISMATCH, ["allocation"])


def check_quota(binding: Binding, ports: Ports, evidence: dict[str, object]) -> QuotaDecision:
    """Admit only on ``quota.quota_admission``'s decision for this route, from a read taken now. Whatever was observed is kept in
    ``evidence``, even when the decision refuses."""
    if ports.quota is None:
        raise Refused(Refusal.QUOTA_UNAVAILABLE, [QuotaReason.NO_OBSERVATION.value])
    observation = ports.quota(binding.quota_route)
    now = ports.clock()
    if isinstance(observation, QuotaObservation):
        evidence["quota"] = observation.projection(now=now)
    decision = quota_admission(observation, now=now, route=binding.quota_route)
    if not decision.admits:
        raise Refused(Refusal.QUOTA_UNAVAILABLE, [decision.reason.value])
    return decision


def check_authority(authority: StartAuthority, binding: Binding, store: Store, now: float) -> None:
    if authority.study_id != binding.study_id or authority.envelope_id != binding.envelope_id:
        raise Refused(Refusal.AUTHORITY_INVALID)
    if authority.expires_at is not None and authority.expires_at <= now:
        raise Refused(Refusal.AUTHORITY_EXPIRED)
    if authority.kind == "explicit" and any(claim.authority_sha256 == authority.identity for claim in store.claims()):
        raise Refused(Refusal.AUTHORITY_USED)


def check_registry(brief: Brief, store: Store) -> None:
    """A brief whose registry key matches earlier claims must carry exactly that repeat label, and every prior result it names
    must be what that run's close record says."""
    claims = store.claims()
    matches = tuple(sorted(claim.slot for claim in claims if claim.registry_key == brief.registry_key))
    if set(matches) - set(brief.repeat_of):
        raise Refused(Refusal.REPEAT_UNLABELLED, [f"slot:{slot}" for slot in matches])
    if set(brief.repeat_of) - set(matches):
        raise Refused(Refusal.REPEAT_LABEL_UNMATCHED, [f"slot:{slot}" for slot in brief.repeat_of])
    by_slot = {claim.slot: claim for claim in claims}
    for prior in brief.prior_results:
        claim = by_slot.get(prior.slot)
        latest = store.run(claim).current() if claim else None
        if latest is None or latest.outcome is not Outcome.CLOSED or latest.scientific != prior.scientific:
            raise Refused(Refusal.PRIOR_RESULTS_MISMATCH, [f"slot:{prior.slot}"])


CHECKPOINT_CLOSE = "checkpoint_close"


def closed_checkpoint(run: Run, root: Path, report: Record) -> research.ResearchCheckpoint:
    """Bind the replayed comparison to one closed, stopped study claim and its ordered controller advances."""
    chain = verify_run(run)
    claim = run.claim
    closing = CloseRecord.from_dict(run.load("close.json"))
    submitted = run.submission()
    if (chain.last is None or chain.last.outcome is not Outcome.CLOSED or closing.terminal != "stopped" or
            closing.review_hold or closing.owned_survivors or closing.operational.ownership != "clean" or
            not closing.incumbent.kept or closing.incumbent.commit != claim.incumbent or
            closing.incumbent.tree != claim.incumbent_tree or closing.inventory.get("ok") is not True or
            closing.scope.within_allowed is not True or closing.scope.text_exact is False or
            closing.rollout is None or closing.diff is None or closing.continuation.preflight_sha256 is None or
            submitted is None or submitted.candidate != closing.scope.candidate or not registered(run) or not preflighted(run)):
        raise RecordIntegrityError("checkpoint source is not a clean stopped comparison")
    spec = research.load_research(root)
    if (spec.identity != claim.research_id or spec.initial_baseline != claim.incumbent or spec.route != claim.route or
            spec.policy_sha256 != claim.policy_sha256 or research._audit_grant(root).identity != claim.grant_id or
            report.get("research_id") != claim.research_id or report.get("candidate") != submitted.candidate or
            report.get("baseline") != claim.incumbent or report.get("decisions") != [] or report.get("iterations") != 1 or
            report.get("state") != "held" or report.get("usage_known", True) is not True or
            report.get("cleanup_fault") is not None or report.get("error") is not None or
            report.get("consecutive_warmup_faults") != 0 or Decimal(report["reserved_api_equivalent_usd"]) != 0):
        raise RecordIntegrityError("checkpoint source report disagrees with its claim")
    if (file_digest(run.dir / PREFLIGHT_FILE) != closing.continuation.preflight_sha256 or
            run.load(PREFLIGHT_FILE) != research.read_record(root, PREFLIGHT_FILE) or
            run.load(PREFLIGHT_START_FILE) != research.read_record(root, PREFLIGHT_START_FILE)):
        raise RecordIntegrityError("checkpoint preflight evidence changed")
    mark = research.inspect_checkpoint(root)
    refused = mark.refused_until is not None
    count = mark.count + int(refused)
    reason = closing.operational.reason
    if (mark.candidate != submitted.candidate or mark.research_id != claim.research_id or
            run.load(REGISTERED_FILE) != {"candidate": mark.candidate} or
            research._iterations(root, spec)[0].hypothesis != brief_of(run).mechanism or
            report["started_attempts"] != count or report["completed_attempts"] != count or
            Decimal(report["spent_api_equivalent_usd"]) != Decimal(mark.spent_usd) or
            (refused and (reason != "hold:receipt_integrity" or report["hold"] != "receipt_integrity")) or
            (not refused and (reason not in ("supervisor_restart", "advance_interrupted") or report["hold"] != "operator_stop"))):
        raise RecordIntegrityError("checkpoint stop has an unresolved cause")
    prior_count = spec.checkpoint.count if spec.checkpoint else 0
    stamps = [entry.evidence_sha256 for entry in chain.records
              if entry.outcome is Outcome.ACTIVE and entry.operational.phase is usage.Phase.EVALUATION]
    begun, ended = advance_steps(run)
    if (len(stamps) != len(ended) or len(ended) != mark.count - prior_count or
            not ended <= begun or len(begun - ended) != int(refused) or
            (refused and begun - ended != {max(begun)})):
        raise RecordIntegrityError("checkpoint has an uncertain controller advance")
    for offset, key in enumerate(sorted(ended)):
        path = run.dir / "advance" / f"{key}-result.json"
        stored = run.load(f"advance/{key}-result.json")
        expected = prior_count + offset + 1
        if run.load(f"advance/{key}-started.json") != {"sequence": int(key)}:
            raise RecordIntegrityError("checkpoint advance start changed")
        if (file_digest(path) != stamps[offset] or stored.get("hold") != "operator_stop" or
                stored.get("started_attempts") != expected or stored.get("completed_attempts") != expected):
            raise RecordIntegrityError("checkpoint advance evidence changed")
    if refused:
        # A held child prints its report before the supervisor records the stop. It has no ordinary result publication.
        last_output = run.dir / "advance" / f"{max(begun)}.out"
        if (last_output.is_symlink() or run.load(f"advance/{max(begun)}-started.json") != {"sequence": int(max(begun))}):
            raise RecordIntegrityError("checkpoint refusal advance changed")
        raw = _read_advance(last_output)
        if raw is None or any(raw.get(k) != report.get(k) for k in
                             ("state", "hold", "iterations", "started_attempts", "completed_attempts", "spent_api_equivalent_usd")):
            raise RecordIntegrityError("checkpoint refusal has no matching terminal advance")
    return mark


def checkpoint_for(binding: Binding, brief: Brief, spec: research.ResearchSpec, now: float) -> research.ResearchCheckpoint | None:
    """Resolve a pinned close from this study. Only its last unconsumed prefix can continue."""
    pin = binding.pinned_files.get(CHECKPOINT_CLOSE)
    if pin is None:
        return None
    from bench.research_replay import replay_research
    store = Store(binding.state_root)
    claims = store.claims()
    matches = [claim for claim in claims if str(store.run(claim).dir / "close.json") == pin.path]
    if len(matches) != 1:
        raise RecordIntegrityError("no unique checkpoint source")
    source = store.run(matches[0])
    # A slot number identifies a claim but does not order admissions. Even a stopped successor consumes this prefix.
    if any(source.claim.slot in claim.repeat_of for claim in claims):
        raise RecordIntegrityError("checkpoint already superseded by a later claim")
    close = source.dir / "close.json"
    if (file_digest(close) != pin.sha256 or source.claim.study_id != binding.study_id or
            source.claim.incumbent != spec.initial_baseline or source.claim.slot not in brief.repeat_of):
        raise RecordIntegrityError("checkpoint does not name the latest matching claim")
    original = brief_of(source)
    if (replace(brief, prior_results=original.prior_results, repeat_of=original.repeat_of) != original or
            not set(original.prior_results) <= set(brief.prior_results)):
        raise RecordIntegrityError("checkpoint brief changed")
    check_registry(brief, store)
    prior = research.ResearchSpec.from_dict(source.load("spec.json"))
    root = Path(prior.config.output_root)
    if root.parent != binding.runs_root or prior.product_root != str(binding.repository):
        raise RecordIntegrityError("checkpoint source is outside the study")
    mark = closed_checkpoint(source, root, replay_research(root))
    research._check_source(replace(spec, checkpoint=mark), prior)
    if mark.refused_until is not None and now < mark.refused_until:
        raise Refused(Refusal.QUOTA_UNAVAILABLE, ["checkpoint_reset"])
    if Decimal(mark.spent_usd) + Decimal(str(spec.config.attempt_usd)) > Decimal(str(spec.config.campaign_usd)):
        raise Refused(Refusal.ALLOCATION_MISMATCH, ["checkpoint_budget"])
    return mark


def check_prior_runs(store: Store) -> None:
    for claim in store.claims():
        run = store.run(claim)
        latest = run.current()
        if latest is None or latest.outcome in OPEN_OUTCOMES:
            raise Refused(Refusal.CONCURRENT_RUN, [f"slot:{claim.slot}"])
        if latest.outcome is not Outcome.CLOSED or not run.exists("close.json"):
            raise Refused(Refusal.PRIOR_NOT_CLOSED, [f"slot:{claim.slot}"])
        verify_run(run)


def check_ownership(binding: Binding, store: Store, ports: Ports) -> None:
    """No other controller holds a research root, and no recorded process is still running."""
    for root in _research_roots(binding):
        if lock_held(root / ".research.lock"):
            raise Refused(Refusal.CONCURRENT_RUN, ["research_lock"])
    if live_survivors(sorted(recorded_identities(store, binding), key=lambda item: item.pid), ports):
        raise Refused(Refusal.LIVE_SURVIVOR)


OBJECTIVE_TEMPLATE = (
    "Mdtools research run {run_id} (research {research_id}, slot {slot}). Apply only the frozen brief {brief_sha256}, "
    "readable at {brief_view}, to the product export at {export}. Send candidate bytes, advance requests and stop "
    "requests to the trusted controller endpoint only. Stop with a reason when the brief cannot be applied exactly.")


def objective_for(run_id: str, research_id: str, slot: int, brief_sha256: str, brief_view: Path, export: Path) -> str:
    """The identity-bound text of the one native Goal. The run agent creates the Goal; this only supplies text. Codex 0.162.0
    writes the objective into its automatic continuation with ``&``, ``<`` and ``>`` escaped (codex-rs/ext/goal/src/steering.rs,
    escape_xml_text), so the text the native proof reads back would differ from the Goal's; such an objective is refused. So is one
    that holds a token Codex reads as a skill mention (``containment.mention_token``): the objective names paths, and a path can."""
    objective = OBJECTIVE_TEMPLATE.format(run_id=run_id, research_id=research_id, slot=slot, brief_sha256=brief_sha256,
                                          brief_view=brief_view, export=export)
    if (any(character in objective for character in "&<>") or not objective.isprintable() or len(objective) > MAX_OBJECTIVE_CHARACTERS or
            containment.mention_token(objective)):
        raise Refused(Refusal.OBJECTIVE_UNSAFE)
    return objective


def work_directory(binding: Binding, request_sha256: str) -> Path:
    return binding.work_root / request_sha256[:16]


RELAY_CLIENT = "relay_client.py"


@dataclass(frozen=True)
class AgentPaths:
    """Where the run agent works: the supervisor starts Codex in ``export`` with ``config`` as its configuration. ``inbox`` is the
    directory the agent writes relay requests to (inside its scratch); ``replies`` and ``client`` are read-only to it, and the
    client is the one script that sends a request and prints its reply."""

    export: str
    scratch: str
    brief_view: str
    config: str
    inbox: str
    replies: str
    client: str


def agent_paths(work: Path) -> AgentPaths:
    return AgentPaths(str(work / "export"), str(work / "scratch"), str(work / "view/brief.json"), str(work / "config.toml"),
                      str(work / "scratch/relay-inbox"), str(work / "relay/replies"), str(work / "relay/client" / RELAY_CLIENT))


def build_run_agent(binding: Binding, brief: Brief, incumbent: str, work: Path,
                    profile: str) -> tuple[Path, Path, Path, dict[str, str], str]:
    """The run agent's product export, scratch directory and Codex profile, built by the containment module in a fresh ``work``.
    ``profile`` names the permission profile; admission derives it from the request identity."""
    private_directory(work.parent)
    work.mkdir(mode=0o700)
    archive = _git(binding.repository, *containment.product_archive_argv(incumbent)[1:])
    paths = agent_paths(work)
    export, scratch, view = Path(paths.export), Path(paths.scratch), Path(paths.brief_view).parent
    manifest = containment.export_product(archive, export)
    scratch.mkdir(mode=0o700)
    view.mkdir(mode=0o700)
    Path(paths.brief_view).write_bytes(json_bytes(brief))
    # The relay's directory is read-only to the agent: the replies the relay writes and an immutable copy of the client script.
    # The inbox is the one place the agent writes a request, inside the scratch it may already write.
    relay = Path(paths.replies).parent
    Path(paths.inbox).mkdir(mode=0o700)
    relay.mkdir(mode=0o700)
    Path(paths.replies).mkdir(mode=0o700)
    Path(paths.client).parent.mkdir(mode=0o700)
    write_once(Path(paths.client), Path(__file__).with_name(RELAY_CLIENT).read_bytes(), mode=0o444)
    config = containment.run_agent_config(export=export, scratch=scratch, runtime=[*binding.runtime_roots, view, relay],
                                          protected=binding.protected_paths, environment=binding.agent_environment, profile=profile)
    Path(paths.config).write_text(config)
    return export, scratch, view, manifest, config


@dataclass(frozen=True)
class Admission:
    outcome: Outcome | None
    request_sha256: str
    run_id: str | None
    evidence_sha256: str | None
    reason: str | None
    detail: tuple[str, ...]
    replayed: bool
    slot: int | None
    objective: str | None
    agent: AgentPaths | None


def _refused(store: Store, request_sha256: str, error: Refused, evidence: Record, began: float, now: float) -> Admission:
    try:
        evidence_sha256 = store.record_refusal(request_sha256, error.reason, error.detail, evidence, started_at=began,
                                               ended_at=now).evidence_sha256
    except OSError:
        evidence_sha256 = None
    return Admission(Outcome.REFUSED_BEFORE_START, request_sha256, None, evidence_sha256, error.reason.value, error.detail, False,
                     None, None, None)


def verified_objective(run: Run, where: AgentPaths) -> str:
    """A replay can only repeat the objective determined by this claim and its bound export."""
    claim = run.claim
    expected = objective_for(run.id, claim.research_id, claim.slot, claim.brief_sha256, Path(where.brief_view), Path(where.export))
    if read_checked(run.dir / "objective.txt") != expected.encode():
        raise RecordIntegrityError("objective.txt")
    return expected


def _admission_of(run: Run, replayed: bool, binding: Binding) -> Admission:
    latest = run.current()
    claim = run.claim
    stopping = run.stop_requested()
    if latest is None or (latest.outcome in OPEN_OUTCOMES and stopping):
        reason = Refusal.RUN_STOPPED if stopping else Refusal.RUN_BUSY
        return Admission(None, claim.request_sha256, run.id, claim.evidence_sha256, reason.value, (), replayed, claim.slot, None, None)
    objective, agent = None, None
    if latest.outcome is Outcome.AWAITING_GOAL:
        agent = agent_paths(work_directory(binding, claim.request_sha256))
        try:
            verify_run(run)
            objective = verified_objective(run, agent)
        except (Refused, OSError, RecordIntegrityError):
            return Admission(None, claim.request_sha256, run.id, latest.evidence_sha256, Refusal.RECORDS_ALTERED.value,
                             (), replayed, claim.slot, None, None)
    return Admission(latest.outcome, claim.request_sha256, run.id, latest.evidence_sha256, latest.operational.reason,
                     latest.detail, replayed, claim.slot, objective, agent)


def admit(request: AdmissionRequest, brief: Brief, *, binding: Binding, ports: Ports) -> Admission:
    """Check the request, stage its records, then spend the slot before initializing the run.

    A request that fails a check creates no claim and consumes no slot. A request that was claimed is never claimed again:
    repeating it returns the same run, finishing an interrupted preparation as stopped.
    """
    store = Store(binding.state_root)
    request_sha256 = request.identity
    evidence: dict[str, object] = {}
    began = ports.clock()
    work = work_directory(binding, request_sha256)
    try:
        with store.lock():
            existing = store.claim_for_request(request_sha256)
            if existing is not None:
                return _replay(store.run(existing), ports, binding)
            discard(work)  # an earlier attempt that never claimed left an export no run has used
            try:
                claim, records, observation, manifest = _precheck(request, brief, binding, ports, store, evidence)
                run = _claim_and_prepare(store, claim, request, brief, records, observation, manifest, evidence, binding,
                                         ports, work)
            except (Refused, *UNAVAILABLE) as error:
                # A post-link failure is a recovery problem for an existing slot.
                existing = store.claim_for_request(request_sha256)
                if existing is not None:
                    return _replay(store.run(existing), ports, binding)
                discard(work)
                if isinstance(error, Refused):
                    raise
                raise Refused(Refusal.CHECK_UNAVAILABLE) from None
            return _admission_of(run, False, binding)
    except Refused as error:
        return _refused(store, request_sha256, error, evidence, began, ports.clock())


def _replay(run: Run, ports: Ports, binding: Binding) -> Admission:
    """A repeated admission returns the stored claim; an interrupted preparation is finished as stopped."""
    with lock_or_none(run.dir / "run.lock") as free:
        if free:
            if run.current() is None:
                finish_stop(run, ports, reason="preparation_interrupted", sequence=0)
            else:
                settle(run, ports)
    return _admission_of(run, True, binding)


def _precheck(request: AdmissionRequest, brief: Brief, binding: Binding, ports: Ports, store: Store,
              evidence: dict[str, object]) -> tuple[Claim, RunRecords, Observation, dict[str, str]]:
    """Every admission check, in order; the first failure refuses and creates no claim. The cheap request checks come first, then
    the decoded records and the identities, then the research definition's own checks and the dependency fetch, then ownership,
    accounting and quota, and last the run agent's export, its launch and its sandbox. The launch is built and verified before the
    inventory that the claim freezes is taken, so that inventory covers what the session will consume, and the checkout is
    checked once more after it. Returns the claim and what preparing the run needs."""
    now = ports.clock()
    if store.request_latch(request.identity).exists():
        raise Refused(Refusal.STOPPED_BEFORE_ADMISSION)
    if (request.study_id != binding.study_id or request.policy_sha256 != binding.policy_sha256 or
            request.brief_sha256 != brief.identity or request.route != brief.route or request.role != binding.role):
        raise Refused(Refusal.BINDING_MISMATCH)
    if binding.agent_environment.get("CARGO_BUILD_JOBS") != "1":
        raise Refused(Refusal.BUILD_JOBS_UNBOUNDED)
    if store.study_path().exists() and load(store.study_path()) != _study_record(binding):
        raise Refused(Refusal.STUDY_MISMATCH)
    if store.claim_path(request.slot).exists():
        raise Refused(Refusal.SLOT_CONSUMED, [f"slot:{request.slot}"])
    check_authority(request.authority, binding, store, now)
    check_registry(brief, store)
    check_prior_runs(store)
    try:
        records = ports.research.decode(request.spec, request.grant)
    except (RecordIntegrityError, KeyError, TypeError, ValueError, AttributeError):
        raise Refused(Refusal.REQUEST_INVALID) from None
    if records.route != request.route:
        raise Refused(Refusal.BINDING_MISMATCH, ["spec_route"])
    if records.expected.get("policy") != binding.policy_sha256:  # the policy the run decides with is the one approved
        raise Refused(Refusal.BINDING_MISMATCH, ["spec_policy"])
    if records.product_root != binding.repository or records.baseline != request.incumbent:
        raise Refused(Refusal.SOURCE_MISMATCH, ["spec_source"])
    mark = getattr(records.spec, "checkpoint", None)
    if mark is not None or CHECKPOINT_CLOSE in binding.pinned_files:
        try:
            if mark is None or mark != checkpoint_for(binding, brief, records.spec, now) or request.authority.kind != "explicit":
                raise RecordIntegrityError("unbound checkpoint")
        except (*UNAVAILABLE, AttributeError, ArithmeticError):
            raise Refused(Refusal.BINDING_MISMATCH, ["checkpoint"]) from None
    if records.output_root.parent != binding.runs_root:
        raise Refused(Refusal.ROOT_OUTSIDE_RUNS)  # the lock and survivor scans of later admissions would not see it
    used = any(claim.research_id == records.research_id or claim.grant_id == records.grant_id for claim in store.claims())
    if records.output_root.exists() or used:
        raise Refused(Refusal.ROOT_NOT_FRESH)
    observation = observe_identities(binding, records, ports)
    frozen = observation.identities
    wrong = [name for name, pin in binding.pinned_files.items() if frozen["file." + name] != pin.sha256]
    wrong += ["research." + name for name, expected in records.expected.items() if frozen.get("research." + name) != expected]
    wrong += [name for name, value in frozen.items() if name.startswith("component.") and value == ABSENT]
    if wrong:
        raise Refused(Refusal.IDENTITY_CHANGED, wrong)
    faults = source_faults(binding, request.incumbent, controller=records.controller_source_commit)
    if faults:
        raise Refused(Refusal.SOURCE_MISMATCH, faults)
    if brief.text_only is not None:
        for edit in brief.text_only:
            content = _blob(binding.repository, request.incumbent, edit.path)
            if content is None:
                raise Refused(Refusal.TEXT_TARGET_MISMATCH, [edit.path])
            edit.apply(content)
    # What would make the research definition fail after the claim is found now, while a refusal still costs no slot: the
    # definition's own checks (the controller commit among them) and the dependency fetch.
    ports.research.check(records)
    ports.research.prefetch(records)
    check_ownership(binding, store, ports)
    ledger = ports.envelope()
    check_accounting(binding, ledger, records, store, ports.clock())
    decision = check_quota(binding, ports, evidence)
    if ports.prepare_launch is None:
        raise Refused(Refusal.INVENTORY_UNAVAILABLE, ["launch_unavailable"])
    # The objective is checked with a placeholder run id before the slot is spent on an unsafe text.
    work = work_directory(binding, request.identity)
    where = agent_paths(work)
    objective_for("0" * 64, records.research_id, request.slot, brief.identity, Path(where.brief_view), Path(where.export))
    try:
        export, scratch, _, manifest, config = build_run_agent(binding, brief, mark.candidate if mark else request.incumbent, work,
                                                               profile=containment.run_profile_name(request.identity))
        plan = ports.prepare_launch(work, config, export)
        # The probe runs against the bound Codex home with the override vector the session will use, so it sees the layers and the
        # managed requirements the session sees; a probe of a throwaway home would say nothing of this machine.
        observed = ports.qualify(config, export=export, scratch=scratch, protected_probe=binding.qualification_probe,
                                 codex=binding.codex, home=binding.codex_home, overrides=plan.assignments)
    except launch.LaunchRefused as error:
        raise Refused(Refusal.SANDBOX_UNQUALIFIED, [error.reason_code, *error.detail]) from None
    except InventoryRefused as error:
        raise Refused(Refusal.INVENTORY_UNAVAILABLE, [error.reason_code]) from None
    except SandboxRefused as error:
        raise Refused(Refusal.SANDBOX_UNQUALIFIED, [error.reason_code]) from None
    if not all(observed.values()):
        raise Refused(Refusal.SANDBOX_UNQUALIFIED, [name for name, ok in observed.items() if not ok])
    # Recapture what the session will consume now that it is fixed, and look at the checkout again: the claim freezes this
    # inventory, and nothing but the inventory may differ from the identities of the early check.
    observation = observe_identities(binding, records, ports, work)
    moved = [name for name in changed_identities(frozen, observation.identities) if name != "inventory"]
    if moved:
        raise Refused(Refusal.IDENTITY_CHANGED, moved)
    faults = source_faults(binding, request.incumbent, controller=records.controller_source_commit)
    if faults:
        raise Refused(Refusal.SOURCE_MISMATCH, faults)
    frozen = observation.identities
    identities_sha256 = digest(frozen)
    evidence.update({
        "ledger_sha256": ledger.ledger_sha256, "settlements_sha256": ledger.settlements_sha256, "quota_decision": decision.projection(),
        "inventory_sha256": observation.inventory.digest, "export_manifest_sha256": digest(manifest),
        "config_sha256": sha256_text(config), "qualification_sha256": digest(dict(sorted(observed.items()))),
        "qualification": {"scope": "bound_home", "launch_sha256": plan.digest, "passed": True},
        "launch_sha256": plan.digest, "relay_client_sha256": sha256_file(Path(where.client)),
        "effective_sha256": next((fact.digest for fact in observation.inventory.facts if fact.label == launch.EFFECTIVE_LABEL), None),
        "identities_sha256": identities_sha256, "incumbent_tree": frozen["incumbent_tree"]})
    claim = Claim(
        request_sha256=request.identity, study_id=request.study_id, slot=request.slot, route=request.route,
        brief_sha256=brief.identity, registry_key=brief.registry_key, repeat_of=tuple(brief.repeat_of),
        policy_sha256=request.policy_sha256, authority_sha256=request.authority.identity, incumbent=request.incumbent,
        incumbent_tree=frozen["incumbent_tree"], identities_sha256=identities_sha256, evidence_sha256=digest(evidence),
        research_id=records.research_id, grant_id=records.grant_id, admitted_at=int(now))
    return claim, records, observation, manifest


def _study_record(binding: Binding) -> dict[str, object]:
    return {"schema": SCHEMA, "record": "study", "study_id": binding.study_id, "slots": binding.slots,
            "envelope_id": binding.envelope_id, "policy_sha256": binding.policy_sha256,
            "vocabulary_sha256": binding.vocabulary_sha256}


def _claim_and_prepare(store: Store, claim: Claim, request: AdmissionRequest, brief: Brief, records: RunRecords,
                       observation: Observation, manifest: Record, evidence: dict[str, object], binding: Binding, ports: Ports,
                       work: Path) -> Run:
    if store.request_latch(claim.request_sha256).exists():
        raise Refused(Refusal.STOPPED_BEFORE_ADMISSION)
    # Stage immutable inputs first so every visible claim can be closed.
    run = store.run(claim)
    with run.lock():
        run.publish("request.json", request)
        run.publish("brief.json", brief)
        run.publish("identities.json", observation.identities)
        run.publish("inventory.json", observation.inventory.projection())
        run.publish("spec.json", request.spec)
        run.publish("grant.json", request.grant)
        run.publish("export-manifest.json", manifest)
        where = agent_paths(work)
        objective = objective_for(run.id, records.research_id, claim.slot, brief.identity, Path(where.brief_view), Path(where.export))
        run.publish("objective.txt", objective.encode())
        write_once(store.study_path(), json_bytes(_study_record(binding)))
        write_once(store.evidence_path(claim.evidence_sha256), json_bytes(evidence))
        try:
            with store.stop_lock(claim.request_sha256):
                if run.stop_requested():
                    raise Refused(Refusal.STOPPED_BEFORE_ADMISSION)
                write_once(store.claim_path(claim.slot), json_bytes(claim))
        except RecordIntegrityError:
            raise Refused(Refusal.SLOT_CONSUMED, [f"slot:{claim.slot}"]) from None
        except OSError:
            # A failed directory flush can leave an already linked claim.
            if store.claim_for_request(claim.request_sha256) != claim:
                raise
            finish_stop(run, ports, reason="preparation_failed", sequence=0)
            return run
        # Normally initialization records zero attempts. Recovery can also close
        # an interrupted preparation that never reached initialization.
        try:
            pin_reference(binding.repository, slot_reference(claim, "-controller"), records.controller_source_commit, Refusal.SOURCE_MISMATCH)
            ports.research.initialize(records)
            run.publish("initialized.json", {"research_id": records.research_id})
            run.append(Chain(), Outcome.AWAITING_GOAL, evidence=claim.evidence_sha256, phase=usage.Phase.PREPARATION, at=ports.clock())
        except (Refused, *UNAVAILABLE):
            finish_stop(run, ports, reason="preparation_failed", sequence=0)
        settle(run, ports)
        return run


def brief_of(run: Run) -> Brief:
    return Brief.from_dict(run.load("brief.json"))


def records_of(run: Run, ports: Ports) -> RunRecords:
    return ports.research.decode(run.load("spec.json"), run.load("grant.json"))


def stored_inventory(run: Run) -> Inventory:
    """The configuration inventory admission recorded, decoded from its projection."""
    raw = run.load("inventory.json")
    if type(raw) is not dict or set(raw) != {"digest", "entries"} or type(raw["entries"]) is not list:
        raise RecordIntegrityError("inventory record: missing or unknown fields")
    facts = tuple(make(InventoryFact, entry, "inventory entry", kind=InventoryKind, keys=sequence())
                  for entry in raw["entries"])
    return Inventory(facts, hex_digest(raw["digest"], "inventory digest"))


def session_binding_of(run: Run) -> usage.SessionBinding | None:
    """The session binding the controller saved at preflight, decoded, or None for a run that has not reached it."""
    if not run.exists(SESSION_BINDING_FILE):
        return None
    return make(usage.SessionBinding, run.load(SESSION_BINDING_FILE), "session binding", role=usage.Role)


def verify_run(run: Run, *, stop_on_drift: Ports | None = None) -> Chain:
    """Check the claim, its inputs, the outcome chain and any close. Only a caller holding the run lock during
    execution supplies stop_on_drift, to end an open run if its research definition or grant changed."""
    claim = run.claim
    try:
        if brief_of(run).identity != claim.brief_sha256:
            raise RecordIntegrityError("brief.json")
        request = AdmissionRequest.from_dict(run.load("request.json"))
        if request.identity != claim.request_sha256:
            raise RecordIntegrityError("request.json")
        frozen = run.load("identities.json")
        if digest(frozen) != claim.identities_sha256:
            raise RecordIntegrityError("identities.json")
        if stored_inventory(run).digest != frozen.get("inventory"):
            raise RecordIntegrityError("inventory.json")
        session = session_binding_of(run)
        if session is not None:
            admitted = request.role
            if (session.run, session.brief) != (run.id, claim.brief_sha256) or (
                    session.role, session.model, session.effort) != (admitted.role, admitted.model, admitted.effort):
                raise RecordIntegrityError(SESSION_BINDING_FILE)
        chain = run.outcomes()
        for name, expected in (("spec.json", request.spec), ("grant.json", request.grant)):
            observed = run.load(name)
            if digest(observed) != digest(expected):
                if stop_on_drift is not None and chain.last is not None and chain.last.outcome in OPEN_OUTCOMES:
                    changed = [name]
                    if isinstance(observed, dict) and observed.get("route") != expected.get("route"):
                        changed.append("route")
                    finish_stop(run, stop_on_drift, reason="identity_changed", sequence=0, chain=chain)
                    raise Refused(Refusal.IDENTITY_CHANGED, changed)
                raise RecordIntegrityError(name)
        _verify_close(run, chain)
        return chain
    except (RecordIntegrityError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Refused(Refusal.RECORDS_ALTERED, [str(error)[:40]]) from None


def check_goal_reading(reading: object, run: Run, binding: Binding) -> Record:
    """The reading must show the one active Goal for this research whose objective is exactly the text this run emitted. Its shape is
    Codex 0.162.0's ``thread/goal/get`` response (``ThreadGoalGetResponse``, codex-rs/app-server-protocol/src/protocol/v2/thread.rs),
    which ``research.native_goal`` checks field by field."""
    goal = reading.get("goal") if type(reading) is dict else None
    try:
        research.native_goal(goal, run.claim.research_id)
        objective = verified_objective(run, agent_paths(work_directory(binding, run.claim.request_sha256)))
    except (RecordIntegrityError, OSError):
        raise Refused(Refusal.GOAL_READING_INVALID) from None
    if goal["objective"] != objective:
        raise Refused(Refusal.GOAL_READING_INVALID)
    return reading


def _recheck(run: Run, binding: Binding, ports: Ports, chain: Chain) -> None:
    """Fresh identities against the frozen ones, and the checkout against the incumbent: any difference ends the run and nothing
    spawns. The checkout's tree is read from git now, and a changed inventory names the entries that changed."""
    records = records_of(run, ports)
    observation = observe_identities(binding, records, ports, work_directory(binding, run.claim.request_sha256))
    changed = changed_identities(run.load("identities.json"), observation.identities)
    if "inventory" in changed:
        change = compare_inventories(stored_inventory(run), observation.inventory)
        entries = [f"inventory:{label}" for label in (*change.changed, *change.appeared, *change.disappeared, *change.unmatched)]
        changed = sorted({*(name for name in changed if name != "inventory"), *(entries or ["inventory"])})
    changed += [f"source.{fault}" for fault in source_faults(binding, run.claim.incumbent, controller=records.controller_source_commit)]
    if changed:
        finish_stop(run, ports, reason="identity_changed", sequence=0, chain=chain)
        raise Refused(Refusal.IDENTITY_CHANGED, changed)


def preflight_start(run_id: str, *, goal_reading: object, trace: Path, binding: Binding, ports: Ports) -> Response:
    """Check the supplied Goal reading and publish the preflight-start boundary and the run session's binding. Creates no Goal."""
    return _preflight(run_id, binding, ports, goal_reading, trace=trace, finish=False)


def preflight_finish(run_id: str, *, goal_reading: object, binding: Binding, ports: Ports) -> Response:
    return _preflight(run_id, binding, ports, goal_reading, trace=None, finish=True)


def _session_binding(run: Run, binding: Binding, reading: Record) -> usage.SessionBinding:
    """The run session as the usage reader knows it: the launcher's role, the brief and the Goal's thread. The Goal's ``threadId``
    is the root thread of the session (Codex 0.162.0 ``ThreadGoal``, codex-rs/app-server-protocol/src/protocol/v2/thread.rs),
    which is the id a usage reader matches a rollout to."""
    return usage.SessionBinding(run=run.id, role=binding.role.role, model=binding.role.model, effort=binding.role.effort,
                                session_id=reading["goal"]["threadId"], brief=run.claim.brief_sha256)


def _preflight(run_id: str, binding: Binding, ports: Ports, goal_reading: object, *, trace: Path | None, finish: bool) -> Response:
    store = Store(binding.state_root)
    claim = store.claim_for_run(run_id)
    if claim is None:
        return decline(Refusal.UNKNOWN_RUN, None)
    run = store.run(claim)
    verb = "preflight-finish" if finish else "preflight-start"
    try:
        with run.lock():
            chain = verify_run(run, stop_on_drift=ports)
            latest = chain.last
            if run.stop_requested():
                settle(run, ports, chain)
                raise Refused(Refusal.RUN_STOPPED)
            wanted = Outcome.AWAITING_PREFLIGHT if finish else Outcome.AWAITING_GOAL
            if latest is None or latest.outcome is not wanted:
                if latest is not None and latest.outcome in ((Outcome.ACTIVE,) if finish else (Outcome.AWAITING_PREFLIGHT, Outcome.ACTIVE)):
                    return Response(True, run.id, None, verb, latest.outcome, None, True, {})
                raise Refused(Refusal.NOT_IN_STATE, [latest.outcome.value if latest else "none"])
            try:
                reading = check_goal_reading(goal_reading, run, binding)
                _recheck(run, binding, ports, chain)
                records = records_of(run, ports)
                if run.stop_requested():
                    raise Refused(Refusal.RUN_STOPPED)
                if finish:
                    receipt = ports.research.preflight_record(records) or ports.research.complete_preflight(records, goal_reading=reading)
                    saved = run.publish(PREFLIGHT_FILE, receipt)
                    run.append(chain, Outcome.ACTIVE, evidence=saved, phase=usage.Phase.PREFLIGHT, at=ports.clock(),
                               continuation=Continuation(saved, None))
                else:
                    start = ports.research.preflight_start_record(records) or ports.research.begin_preflight(
                        records, trace=Path(trace), goal_reading=reading)
                    saved = run.publish(PREFLIGHT_START_FILE, start)
                    run.publish(SESSION_BINDING_FILE, _session_binding(run, binding, reading))
                    run.append(chain, Outcome.AWAITING_PREFLIGHT, evidence=saved, phase=usage.Phase.GOAL, at=ports.clock())
            except UNAVAILABLE:
                raise Refused(Refusal.PREFLIGHT_REFUSED) from None
            finally:
                settle(run, ports, chain)
            if chain.last.outcome is Outcome.STOPPED:
                raise Refused(Refusal.RUN_STOPPED)
            return Response(True, run.id, None, verb, chain.last.outcome, None, False, {})
    except Refused as error:
        return decline(error.reason, run, error.detail, verb=verb)


@dataclass(frozen=True)
class EndpointRequest:
    """What the run agent may send: a run identity, a sequence, a verb and that verb's closed payload."""

    run_id: str
    sequence: int
    verb: str
    payload: Record

    @property
    def identity(self) -> str:
        return digest(self)


@dataclass(frozen=True)
class EndpointRecord:
    """A handled request and the response it got, kept so that a repeat is answered, not repeated."""

    sequence: int
    request_sha256: str
    response: Response


def _response_of(raw: object) -> Response:
    return make(Response, raw, "response", outcome=optional(Outcome), reason=optional(Refusal))


def decode_request(raw: object) -> EndpointRequest:
    if type(raw) is not dict or set(raw) != {"run_id", "sequence", "verb", "payload"}:
        raise RecordIntegrityError("request: missing or unknown fields")
    verb = choice(raw["verb"], VERBS, "verb")
    payload = raw["payload"]
    if verb == "submit":
        files = _fields(payload, {"files"}, "submit payload")["files"]
        if type(files) is not list or not files or len(files) > MAX_SUBMISSION_FILES:
            raise RecordIntegrityError("submit needs a bounded list of files")
        decoded: dict[str, bytes] = {}
        for item in files:
            entry = _fields(item, {"path", "content_b64"}, "submitted file")
            path = _product_path(entry["path"])
            try:
                content = base64.b64decode(text(entry["content_b64"], "content", limit=MAX_SUBMISSION_BYTES * 2), validate=True)
            except ValueError:
                raise RecordIntegrityError("submitted content is not base64") from None
            if path in decoded:
                raise RecordIntegrityError("a file is submitted twice")
            decoded[path] = content
        if sum(map(len, decoded.values())) > MAX_SUBMISSION_BYTES:
            raise RecordIntegrityError("submission is too large")
        payload = {"files": [{"path": path, "content_b64": base64.b64encode(content).decode()}
                             for path, content in sorted(decoded.items())]}
    elif verb in ("register", "advance"):
        payload = _fields(payload, {"goal_reading"}, f"{verb} payload")
        if type(payload["goal_reading"]) is not dict or len(canonical_json(payload["goal_reading"])) > MAX_GOAL_READING_CHARACTERS:
            raise RecordIntegrityError(f"{verb} needs a bounded Goal reading")
    else:
        payload = _fields(payload, {"reason"}, "stop payload")
        choice(payload["reason"], STOP_REASONS, "stop reason")
    return EndpointRequest(hex_digest(raw["run_id"], "run id"), integer(raw["sequence"], "sequence", minimum=1), verb, payload)


def _fields(raw: object, names: set[str], what: str) -> dict[str, object]:
    if type(raw) is not dict or set(raw) != names:
        raise RecordIntegrityError(f"{what}: missing or unknown fields")
    return raw


def without_receipts(response: Response) -> Response:
    """A response as a repeat of its request shows it. A receipt is shown once, by the call that earned it. A repeat could be sent
    from another turn, so it carries none: the native proof must not take a receipt from a call that did not make the registration."""
    detail = {key: value for key, value in response.detail.items() if key not in RECEIPT_NAMES}
    return replace(response, replayed=True, detail=detail)


# One hypothesis's whole schedule of attempts: each role's canary and every task's repetitions, as many times as the policy allows an
# iteration, which is also the most a grant may allow (``research.ResearchGrant``).
SCHEDULED_STARTS = (len(research.DEVELOPMENT_CONDITIONS) * (1 + len(research.TASKS) * research.POLICY["repetitions"]) *
                    research.POLICY["maximum_iterations"])


# The run's records of its launch, which the relay reads through the predicates below and not by name.
REGISTERED_FILE = "registered.json"
PREFLIGHT_FILE = "preflight.json"
PREFLIGHT_START_FILE = "preflight-start.json"
SESSION_BINDING_FILE = "session-binding.json"


def registered(run: Run) -> bool:
    """Whether the controller saved a registration for the run's proposal."""
    return run.exists(REGISTERED_FILE)


def preflighted(run: Run) -> bool:
    """Whether the run's preflight has finished."""
    return run.exists(PREFLIGHT_FILE)


def preflight_started(run: Run) -> bool:
    """Whether the run's preflight has begun, which is when the boundary in the rollout was saved."""
    return run.exists(PREFLIGHT_START_FILE)


def preflight_start_of(run: Run) -> Record:
    """The boundary saved when the run's preflight began."""
    return run.load(PREFLIGHT_START_FILE)


def admission_evidence(store: Store, claim: Claim) -> Record:
    """The evidence record admission saved for ``claim``. Whether it is the record the claim names (its digest) is for the caller to
    check where it must: a report of a closed run states what the record says whatever its digest."""
    return load(store.evidence_path(claim.evidence_sha256))


def advance_steps(run: Run) -> tuple[set[str], set[str]]:
    """The numbers of the run's advance steps that began and of those that left a result."""
    directory = run.dir / "advance"
    if not directory.is_dir():
        return set(), set()
    return ({path.name.split("-")[0] for path in directory.glob("*-started.json")},
            {path.name.split("-")[0] for path in directory.glob("*-result.json")})


def last_advance(run: Run) -> Mapping[str, object] | None:
    """The saved result of the run's latest advance, or None before the first."""
    directory = run.dir / "advance"
    results = sorted(directory.glob("*-result.json")) if directory.is_dir() else []
    return run.load(f"advance/{results[-1].name}") if results else None


def handled_requests(run: Run) -> int:
    """How many endpoint requests the run has answered: the next one is numbered one more."""
    directory = run.dir / "endpoint"
    return len(list(directory.glob("*.json"))) if directory.is_dir() else 0


def handle_request(raw: object, *, binding: Binding, ports: Ports) -> Response:
    """The run agent's only way to act. Anything outside the closed request shape changes nothing."""
    try:
        request = decode_request(raw)
    except RecordIntegrityError:
        return decline(Refusal.REQUEST_INVALID, None)
    store = Store(binding.state_root)
    claim = store.claim_for_run(request.run_id)
    if claim is None:
        return decline(Refusal.UNKNOWN_RUN, None, verb=request.verb, sequence=request.sequence)
    run = store.run(claim)
    if request.verb == "stop":
        try:
            return request_stop(run, reason=request.payload["reason"], sequence=request.sequence, ending=ports)
        except Refused as error:
            return decline(error.reason, run, error.detail, verb="stop", sequence=request.sequence)
    try:
        with run.lock():
            chain = verify_run(run, stop_on_drift=ports)
            ledger = run.dir / "endpoint" / f"{request.sequence:04d}.json"
            if ledger.exists():
                saved = make(EndpointRecord, load(ledger), "endpoint record", response=_response_of)
                if saved.request_sha256 != request.identity:
                    raise Refused(Refusal.SEQUENCE_CONFLICT)
                return without_receipts(saved.response)
            handled = handled_requests(run)
            if request.sequence != handled + 1:
                raise Refused(Refusal.SEQUENCE_CONFLICT, [f"expected:{handled + 1}"])
            try:
                if run.stop_requested():
                    raise Refused(Refusal.RUN_STOPPED)
                response = (_submit if request.verb == "submit" else _advance)(run, request, binding, ports, chain)
            except Refused as error:
                response = decline(error.reason, run, error.detail, verb=request.verb, sequence=request.sequence, chain=chain)
            except UNAVAILABLE:
                response = decline(Refusal.CHECK_UNAVAILABLE, run, verb=request.verb, sequence=request.sequence, chain=chain)
            settle(run, ports, chain)
            response = replace(response, outcome=chain.last.outcome if chain.last else None)
            write_once(ledger, json_bytes(EndpointRecord(request.sequence, request.identity, response)))
            return response
    except Refused as error:
        return decline(error.reason, run, error.detail, verb=request.verb, sequence=request.sequence)


def _ok(run: Run, request: EndpointRequest, **detail: object) -> Response:
    return Response(True, run.id, request.sequence, request.verb, None, None, False, detail)


def _submit(run: Run, request: EndpointRequest, binding: Binding, ports: Ports, chain: Chain) -> Response:
    latest = chain.last
    if latest is None or latest.outcome is not Outcome.ACTIVE:
        raise Refused(Refusal.NOT_IN_STATE, [latest.outcome.value if latest else "none"])
    brief = brief_of(run)
    files = {entry["path"]: base64.b64decode(entry["content_b64"]) for entry in request.payload["files"]}
    outside = sorted(set(files) - set(brief.allowed_files))
    if outside:
        raise Refused(Refusal.SCOPE_ESCAPE, outside)
    for path, content in files.items():
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused(Refusal.SUBMISSION_INVALID, [path]) from None
    if brief.text_only is not None:
        for edit in brief.text_only:
            original = _blob(binding.repository, run.claim.incumbent, edit.path)
            if edit.path not in files or original is None or files[edit.path] != edit.apply(original):
                raise Refused(Refusal.TEXT_DRIFT, [edit.path])
    digests = {path: bytes_digest(content) for path, content in sorted(files.items())}
    saved = run.submission()
    if saved is not None:
        if saved.files == digests:
            return _ok(run, request, candidate=saved.candidate, replayed=True)
        raise Refused(Refusal.SUBMISSION_EXISTS)
    records = records_of(run, ports)
    mark = getattr(records.spec, "checkpoint", None)
    if mark:
        candidate = mark.candidate
        changed = _diff_facts(binding.repository, run.claim.incumbent, candidate)[1]
        if (not changed or set(changed) != set(files) or
                any(_blob(binding.repository, candidate, path) != files[path] for path in changed) or
                ports.research.scope_fault(records, candidate) is not None):
            raise Refused(Refusal.SUBMISSION_INVALID, ["checkpoint"])
        pin_reference(binding.repository, slot_reference(run.claim), candidate, Refusal.SUBMISSION_EXISTS)
    else:
        candidate = import_candidate(binding.repository, run.claim.incumbent, files, when=run.claim.admitted_at,
                                     reference=slot_reference(run.claim), check=lambda commit: ports.research.scope_fault(records, commit))
    run.publish("submission.json", Submission(candidate, digests))
    return _ok(run, request, candidate=candidate, paths=sorted(files))


def import_candidate(repository: Path, incumbent: str, files: Mapping[str, bytes], *, when: int, reference: str,
                     check: Callable[[str], str | None]) -> str:
    """Commit the checked bytes on top of the incumbent without touching HEAD, the index or the work tree.

    The commit is deterministic for its inputs, so importing the same bytes again yields the same commit.
    """
    # A raw "@epoch +0000" date keeps the commit identical for identical inputs (git 2.50.1).
    stamped = {"GIT_AUTHOR_NAME": "research controller", "GIT_AUTHOR_EMAIL": "controller@localhost.invalid",
               "GIT_COMMITTER_NAME": "research controller", "GIT_COMMITTER_EMAIL": "controller@localhost.invalid",
               "GIT_AUTHOR_DATE": f"@{when} +0000", "GIT_COMMITTER_DATE": f"@{when} +0000"}
    scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="mdtools-index-")))
    env = {**stamped, "GIT_INDEX_FILE": str(scratch / "index")}
    try:
        _git(repository, "read-tree", incumbent, env=env)
        for path, content in sorted(files.items()):
            listed = _git(repository, "ls-tree", incumbent, "--", path).decode().split()
            mode = "100644"
            if listed:
                mode = listed[0]
                if mode not in ("100644", "100755") or listed[1] != "blob":
                    raise Refused(Refusal.SUBMISSION_INVALID, [path])
            blob = _git(repository, "hash-object", "-w", "--stdin", input=content, env=env).decode().strip()
            _git(repository, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
        tree = _git(repository, "write-tree", env=env).decode().strip()
        commit = _git(repository, "commit-tree", tree, "-p", incumbent, "-m", "research candidate", env=env).decode().strip()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    fault = check(commit)
    if fault is not None:
        raise Refused(Refusal.SCOPE_ESCAPE, [fault])
    pin_reference(repository, reference, commit, Refusal.SUBMISSION_EXISTS)
    return commit


def slot_reference(claim: Claim, suffix: str = "") -> str:
    """The git reference a run's pinned commits live under, so nothing a run or its replay needs can be collected."""
    return f"refs/mdtools-research/{claim.study_id}/slot-{claim.slot:02d}{suffix}"


def pin_reference(repository: Path, reference: str, commit: str, conflict: Refusal) -> None:
    """Point ``reference`` at ``commit``: created if absent, kept if already there, ``conflict`` if it names another commit."""
    try:
        standing_commit = _git(repository, "rev-parse", "--verify", "--quiet", reference).decode().strip()
    except RecordIntegrityError:
        standing_commit = None
    if standing_commit is None:
        # An all-zero old value makes update-ref create the reference only if it is absent (git 2.50.1).
        _git(repository, "update-ref", reference, commit, "0" * 40)
    elif standing_commit != commit:
        raise Refused(conflict)


def _hold_reason(hold: object) -> str:
    """``hold:<code>`` for a hold of the research controller; a code outside its vocabulary is never copied into a record."""
    return "hold:" + (hold if type(hold) is str and hold in research.HOLD_CODES else "controller_fault")


def _advance(run: Run, request: EndpointRequest, binding: Binding, ports: Ports, chain: Chain) -> Response:
    """One controlled step: at most one attempt spawn, and no spawn without a fresh identity check.

    Registration returns before the product checks. For a live run the relay must collect the receipt in the same automatic
    turn and confirm it before forwarding an advance. An advance covers at most one trial and rechecks identities before
    starting its child. The controller watches for a latched stop until that child returns.

    The response shows the run agent the two receipts the native proof reads, each once and verbatim: research's registration
    receipt in the call that registered the proposal, and a compact terminal receipt (a digest of the replayed report and
    nothing else) in the call that finished the run. The agent is never shown the label or a per-task result.
    """
    latest = chain.last
    if latest is None or latest.outcome is not Outcome.ACTIVE:
        raise Refused(Refusal.NOT_IN_STATE, [latest.outcome.value if latest else "none"])
    submission = run.submission()
    if submission is None:
        raise Refused(Refusal.SUBMISSION_REQUIRED)
    reading = check_goal_reading(request.payload["goal_reading"], run, binding)
    if request.verb == "register":
        if registered(run):
            raise Refused(Refusal.NOT_IN_STATE, ["already_registered"])
        _recheck(run, binding, ports, chain)
        if run.stop_requested():
            raise Refused(Refusal.RUN_STOPPED)
        run.publish(f"goal-readings/{request.sequence:04d}.json", reading)
        receipt = _register_submission(run, ports, records_of(run, ports), submission, reading)
        if receipt.get("created") is not True or run.stop_requested():
            finish_stop(run, ports, reason="receipt_invalid", sequence=0, chain=chain)
            raise Refused(Refusal.RUN_STOPPED)
        return _ok(run, request, finished=False, **{research.REGISTRATION: receipt})
    implementation = run.append(chain, Outcome.ACTIVE, evidence=bytes_digest((run.dir / "submission.json").read_bytes()),
                                phase=usage.Phase.IMPLEMENTATION, at=ports.clock())
    try:
        evidence, result, receipts = _evaluate(run, request, binding, ports, chain, submission, reading)
    except (Refused, *UNAVAILABLE) as error:
        stopped = isinstance(error, Refused) and error.reason is Refusal.RUN_STOPPED
        if chain.last is implementation and not stopped:  # the step came to nothing; a stop is settled by its own record
            run.append(chain, Outcome.ACTIVE, evidence=request.identity, phase=usage.Phase.EVALUATION, at=ports.clock())
        raise
    run.append(chain, Outcome.ACTIVE, evidence=evidence, phase=usage.Phase.EVALUATION, at=ports.clock())
    return _ok(run, request, finished=result.get("state") == "finished", started_attempts=result.get("started_attempts"),
               completed_attempts=result.get("completed_attempts"), **receipts)


def _register_submission(run: Run, ports: Ports, records: RunRecords, submission: Submission, reading: Record) -> Record:
    receipt = ports.research.register(
        records, {"baseline": run.claim.incumbent, "candidate": submission.candidate, "hypothesis": brief_of(run).mechanism},
        goal_reading=reading)
    run.publish(REGISTERED_FILE, {"candidate": submission.candidate})
    return receipt


def _evaluate(run: Run, request: EndpointRequest, binding: Binding, ports: Ports, chain: Chain, submission: Submission,
              reading: Record) -> tuple[str, dict[str, object], dict[str, Record]]:
    """The evaluation step of an advance: returns the digest of the saved result, the result and the receipts to show."""
    sequence_number = request.sequence
    records = records_of(run, ports)
    run.publish(f"goal-readings/{sequence_number:04d}.json", reading)
    receipts: dict[str, Record] = {}
    if not registered(run):
        # An offline campaign can register and execute together. A paid trial needs the earlier round trip.
        if records.live:
            raise Refused(Refusal.NOT_IN_STATE, ["register_first"])
        receipts[research.REGISTRATION] = _register_submission(run, ports, records, submission, reading)
    # Check again just before starting the child, after argument construction and file creation.
    if run.stop_requested():
        raise Refused(Refusal.RUN_STOPPED)
    _recheck(run, binding, ports, chain)
    argv = ports.research.advance_argv(records, interpreter=binding.interpreter, grant=run.dir / "grant.json",
                                       goal_reading=run.dir / "goal-readings" / f"{sequence_number:04d}.json")
    run.publish(f"advance/{sequence_number:04d}-started.json", {"sequence": sequence_number})
    output, errors = run.dir / "advance" / f"{sequence_number:04d}.out", run.dir / "advance" / f"{sequence_number:04d}.err"
    with open(output, "xb") as stdout, open(errors, "xb") as stderr:
        if run.stop_requested():
            raise Refused(Refusal.RUN_STOPPED)
        process = ports.popen(argv, cwd=binding.repository, env=child_environment(), stdout=stdout, stderr=stderr)
        try:
            state = ports.process_state(process.pid)
            label = f"advance-{sequence_number:04d}"
            run.publish(f"owned/{label}.json", OwnedRecord(label, None if state is None else state.identity))
            while True:
                if run.stop_requested():
                    if end_owned_work(run, ports) != "fault":
                        try:
                            wait_for_exit(process, timeout_seconds=PROCESS_REAP_TIMEOUT_SECONDS)
                        except subprocess.TimeoutExpired:
                            raise Refused(Refusal.RUN_STOPPED) from None
                    raise Refused(Refusal.RUN_STOPPED)
                try:
                    wait_for_exit(process, timeout_seconds=0.05)  # chosen: how often the latch is looked at
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            stop_and_reap(process, PhaseTimings())
    result = _read_advance(output)
    if run.stop_requested():
        raise Refused(Refusal.RUN_STOPPED)
    hold = None if result is None else result.get("hold")
    if result is None or result.get("state") == "invalid" or hold not in (None, "operator_stop"):
        reason = "advance_unreadable" if result is None else _hold_reason(hold)
        finish_stop(run, ports, reason=reason, sequence=0, chain=chain)
        raise Refused(Refusal.RUN_STOPPED, [reason])
    if result.get("state") == "finished":
        receipts[research.TERMINAL] = ports.research.terminal_receipt(records)
    return run.publish(f"advance/{sequence_number:04d}-result.json", result), result, receipts


def _read_advance(path: Path) -> dict[str, object] | None:
    """The research controller's one JSON line, reduced to fixed fields; anything else is unreadable."""
    try:
        lines = [line for line in path.read_text().splitlines() if line.strip()]
        raw = decode_record_json(lines[-1])
    except (OSError, ValueError, IndexError, UnicodeError):
        return None
    if type(raw) is not dict or type(raw.get("state")) is not str:
        return None
    keep = ("state", "hold", "started_attempts", "completed_attempts", "spent_api_equivalent_usd", "iterations")
    return {key: raw[key] for key in keep if key in raw}


def _diff_facts(repository: Path, incumbent: str, candidate: str) -> tuple[bytes, list[str], list[str]]:
    """The exact diff, its changed paths and its added lines, from the candidate commit."""
    patch = _git(repository, "diff", "--no-renames", "--binary", "--no-color", incumbent, candidate)
    paths = [path for path in _git(repository, "diff", "--no-renames", "--name-only", "-z", incumbent, candidate)
             .decode().split("\0") if path]
    added, inside = [], False
    for line in _git(repository, "diff", "--no-renames", "-U0", "--no-color", incumbent, candidate).decode(errors="replace").splitlines():
        if line.startswith("diff --git "):
            inside = False
        elif line.startswith("@@ "):
            inside = True
        elif inside and line.startswith("+"):
            added.append(line[1:])
    return patch, paths, added


@dataclass(frozen=True)
class Archive:
    """An immutable copy in the run directory, bound by name, digest and size (and, for the rollout, the byte range)."""

    name: str
    sha256: str
    bytes: int
    range: tuple[int, int] | None


def _archive_bytes(run: Run, name: str, data: bytes) -> Archive:
    return Archive(name, write_once(run.dir / "archive" / name, data, mode=0o400).sha256, len(data), None)


def _archive_rollout(run: Run, trace: Path, stop: int, *, name: str = "rollout.jsonl", proof: Record | None = None) -> Archive:
    """Check the copied bytes against the verified trace before publishing the immutable archive."""
    ranges = [(stop, None)]
    if proof is not None:
        start = preflight_start_of(run)
        prefix = integer(start["context"]["prefix_bytes"], "trace prefix", maximum=stop)
        if proof.get("start_sha256") != sha256_text(canonical_json(start)):
            raise RecordIntegrityError("continuation start changed")
        ranges = [(prefix, hex_digest(proof.get("trace_prefix_sha256"), "trace prefix digest")),
                  (stop - prefix, hex_digest(proof.get("trace_suffix_sha256"), "trace suffix digest"))]

    def blocks() -> Iterator[bytes]:
        with open(trace, "rb") as source:
            for remaining, expected in ranges:
                observed = hashlib.sha256()
                while remaining:
                    block = source.read(min(ROLLOUT_BLOCK_BYTES, remaining))
                    if not block:
                        raise RecordIntegrityError("rollout is shorter than its terminal boundary")
                    if expected is not None:
                        observed.update(block)
                    remaining -= len(block)
                    yield block
                if expected is not None and observed.hexdigest() != expected:
                    raise RecordIntegrityError("rollout changed after verification")

    return Archive(name, write_once(run.dir / "archive" / name, blocks(), mode=0o400).sha256, stop, (0, stop))


@dataclass(frozen=True)
class Scope:
    candidate: str | None
    paths: tuple[str, ...]
    within_allowed: bool | None
    text_exact: bool | None


@dataclass(frozen=True)
class IncumbentCheck:
    commit: str
    tree: str
    kept: bool


@dataclass(frozen=True)
class CloseRecord:
    """The close of a run, written once. Its four blocks are the closed outcome's blocks, so the outcome copies them."""

    run_id: str
    request_sha256: str
    terminal: str
    operational: Operational
    scientific: Scientific
    accounting: Accounting
    continuation: Continuation
    rollout: Archive | None
    diff: Archive | None
    scan: ScanResult | None
    scope: Scope
    incumbent: IncumbentCheck
    inventory: Record
    review_hold: bool
    owned_survivors: int
    schema: str = SCHEMA
    record: str = "run_close"

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != "run_close":
            raise RecordIntegrityError("unknown close record")
        choice(self.terminal, ("completed", "stopped"), "terminal")

    @classmethod
    def from_dict(cls, raw: object) -> CloseRecord:
        return make(cls, raw, "close record", operational=nested(Operational, "operational block"),
                    scientific=nested(Scientific, "scientific block"), accounting=nested(Accounting, "accounting block"),
                    continuation=nested(Continuation, "continuation block"), rollout=optional(_archive_of), diff=optional(_archive_of),
                    scan=optional(_scan_of), scope=_scope_of, incumbent=nested(IncumbentCheck, "incumbent"))


def _archive_of(raw: object) -> Archive:
    return make(Archive, raw, "archive", range=optional(sequence()))


def _scan_of(raw: object) -> ScanResult:
    return make(ScanResult, raw, "scan", match_ids=sequence(), limitations=sequence())


def _scope_of(raw: object) -> Scope:
    return make(Scope, raw, "scope", paths=sequence())


def _prepared_close(predecessor: str) -> str:
    """A stop changes the chain tail even if the clock did not advance."""
    return f"closing/{predecessor}.json"


def _bound_close(evidence: str) -> str:
    """The outcome binds the bytes from the successful replay, including its fresh accounting snapshot."""
    return f"closing/verified/{evidence}.json"


def _verify_close(run: Run, chain: Chain) -> bytes | None:
    """Verify the final record or its immutable preparation after an interrupted publication."""
    latest = chain.last
    closed = latest is not None and latest.outcome is Outcome.CLOSED
    if run.exists("close.json"):
        name = "close.json"
    elif closed:
        name = _bound_close(latest.evidence_sha256)
    else:
        return None
    data = read_checked(run.dir / name)
    record = CloseRecord.from_dict(decode_record_json(data))
    _check_close_identity(run, chain.records[-2] if closed else latest, record)
    if closed:
        blocks = (latest.operational, latest.scientific, latest.accounting, latest.continuation)
        if latest.evidence_sha256 != bytes_digest(data) or blocks != (
                record.operational, record.scientific, record.accounting, record.continuation):
            raise RecordIntegrityError("close record is not the one the closed outcome binds")
    return data


def _check_close_identity(run: Run, prior: OutcomeRecord | None, record: CloseRecord) -> None:
    if (record.run_id != run.id or record.request_sha256 != run.claim.request_sha256 or
            prior is None or prior.outcome not in (Outcome.ACTIVE, Outcome.STOPPED) or
            record.operational.started_at != prior.operational.ended_at or
            (record.terminal == "stopped") != (prior.outcome is Outcome.STOPPED) or
            (record.terminal == "stopped" and record.scientific.label is not None)):
        raise RecordIntegrityError("close record does not match the preceding outcome")
    for kind, archive in (("rollout", record.rollout), ("diff", record.diff)):
        if archive is None:
            continue
        integer(archive.bytes, "archive length")
        if kind == "rollout":
            valid = archive.name == "rollout.jsonl" or (record.terminal == "stopped" and archive.name == f"stopped-{archive.bytes}.jsonl")
            valid = valid and archive.range == (0, archive.bytes)
        else:
            valid = archive.name == "diff.patch" and archive.range is None
        if not valid:
            raise RecordIntegrityError("archive binding")
        path = run.dir / "archive" / archive.name
        if not path.is_file() or path.is_symlink() or path.stat().st_size != archive.bytes or sha256_file(path) != archive.sha256:
            raise Refused(Refusal.ARCHIVE_ALTERED, [kind])


def _finish_close_publication(run: Run, chain: Chain) -> None:
    if not run.exists("close.json"):
        data = _verify_close(run, chain)
        if data is None:
            raise RecordIntegrityError("no committed close")
        run.publish("close.json", data)


def close_run(run_id: str, *, binding: Binding, ports: Ports) -> Response:
    """Write the close record and the closed outcome.

    A run closes only on its own receipts: replayed terminal evidence, the native proof, an accounting replay that includes it,
    no surviving owned process and the incumbent intact. A stopped run closes with whatever evidence exists and a scientific
    label of none. ``state=finished``, prose and screens close nothing.
    """
    store = Store(binding.state_root)
    claim = store.claim_for_run(run_id)
    if claim is None:
        return decline(Refusal.UNKNOWN_RUN, None, verb="close")
    run = store.run(claim)
    try:
        with run.lock():
            chain = verify_run(run)
            latest = chain.last
            if latest is not None and latest.outcome is Outcome.CLOSED:
                _finish_close_publication(run, chain)
                return Response(True, run.id, None, "close", latest.outcome, None, True, {})
            while True:
                settle(run, ports, chain)
                latest = chain.last
                if latest is None or latest.outcome not in (Outcome.ACTIVE, Outcome.STOPPED):
                    raise Refused(Refusal.NOT_IN_STATE, [latest.outcome.value if latest else "none"])
                draft = _prepared_close(chain.tail)
                existing = "close.json" if run.exists("close.json") else draft
                prepared = CloseRecord.from_dict(run.load(existing)) if run.exists(existing) else None
                if prepared is not None:
                    _check_close_identity(run, latest, prepared)
                try:
                    record = _close_record(run, chain, binding, ports, prepared=prepared)
                except (Refused, *UNAVAILABLE):
                    settle(run, ports, chain)
                    raise
                if prepared is None:
                    run.publish(draft, record)
                elif json_bytes(record) != json_bytes(prepared):
                    # Replay timestamps change the ledger digest. A stopped run also records
                    # any drift since the first observation. Never reuse a stale verdict.
                    expected = replace(prepared, accounting=replace(prepared.accounting,
                                       snapshot_sha256=record.accounting.snapshot_sha256))
                    if latest.outcome is Outcome.STOPPED:
                        expected = replace(expected, incumbent=record.incumbent, inventory=record.inventory,
                                           review_hold=record.review_hold)
                    if existing == "close.json" or json_bytes(record) != json_bytes(expected):
                        raise RecordIntegrityError("unconfirmed close")
                    record = replace(record, operational=replace(record.operational,
                                     ended_at=max(record.operational.ended_at, ports.clock())))
                data = json_bytes(record)
                published = run.publish(_bound_close(bytes_digest(data)), data)
                with store.stop_lock(claim.request_sha256):
                    if latest.outcome is not Outcome.STOPPED and run.stop_requested():
                        continue
                    operational = record.operational
                    run.append(chain, Outcome.CLOSED, evidence=published, phase=operational.phase, at=operational.ended_at,
                               reason=operational.reason, ownership=operational.ownership, scientific=record.scientific,
                               accounting=record.accounting, continuation=record.continuation)
                    break
            run.publish("close.json", record)
            return Response(True, run.id, None, "close", Outcome.CLOSED, None, False,
                            {"terminal": record.terminal, "review_hold": record.review_hold})
    except RecordIntegrityError:
        return decline(Refusal.RECORDS_ALTERED, run, verb="close")
    except Refused as error:
        return decline(error.reason, run, error.detail, verb="close")


def _close_record(run: Run, chain: Chain, binding: Binding, ports: Ports, *, prepared: CloseRecord | None = None) -> CloseRecord:
    """Gather every fact a close rests on, then decide. Stages: source and ownership; the submitted diff, its scope and its scan;
    the replay of the report, the native proof and the accounting (a completed run only); the inventory; the forecast and
    falsifier; the rollout archive. A completed run that fails any check is refused; a stopped run keeps its faults as evidence."""
    latest = chain.last
    stopped = latest.outcome is Outcome.STOPPED
    brief, claim, records = brief_of(run), run.claim, records_of(run, ports)
    failed: list[str] = []
    unfit: list[str] = []  # blocks a completed close only; a stopped run keeps it as evidence
    # The incumbent and unrelated edits stay: nothing here writes the work tree, index or HEAD.
    faults = source_faults(binding, claim.incumbent, controller=records.controller_source_commit)
    head_tree = _git(binding.repository, "rev-parse", "--verify", claim.incumbent + "^{tree}").decode().strip()
    try:
        owned = {*run.owned(), *(_registry_identities(records.output_root) if records.output_root.is_dir() else ())}
    except UNAVAILABLE:
        raise Refused(Refusal.OWNERSHIP_AMBIGUOUS) from None  # metadata that cannot be read is not an empty set of survivors
    survivors = live_survivors(sorted(owned, key=lambda item: item.pid), ports)
    changes = _inventory_check(run, ports, work_directory(binding, claim.request_sha256))
    submission = run.submission()
    diff, scan, scope = None, None, Scope(None, (), None, None)
    if submission is not None:
        patch, paths, added = _diff_facts(binding.repository, claim.incumbent, submission.candidate)
        allowed = bool(paths) and set(paths) <= set(brief.allowed_files)
        exact = None
        if brief.text_only is not None:
            exact = all(_blob(binding.repository, submission.candidate, edit.path) ==
                        edit.apply(_blob(binding.repository, claim.incumbent, edit.path) or b"") for edit in brief.text_only)
        scope = Scope(submission.candidate, tuple(paths), allowed, exact)
        if not allowed:
            unfit.append("scope")
        if exact is False:
            unfit.append("text_exact")
        common = "\n".join((_blob(binding.repository, claim.incumbent, path) or b"").decode(errors="replace") for path in paths)
        scan = scan_added(added, ports.scan_corpus(binding.repository, records.corpus_commit), common=common)
        diff = _archive_bytes(run, "diff.patch", patch)
    report, proof, measurements, ledger = None, None, {}, None
    if not stopped:
        try:
            report = ports.research.report(records)
            proof = ports.research.verify_continuation(records, preflight_start_of(run)) if preflight_started(run) else None
            measurements = ports.research.measurements(report)
            ledger = ports.envelope()
        except (*UNAVAILABLE, Refused):
            failed.append("replay")
        failed += unfit + _valid_closure_faults(claim, records, report, proof, ledger, submission)
        if ledger is not None:
            if binding.identity != run.load("identities.json")["binding"]:
                failed.append("accounting")
            try:
                _check_ledger(binding, ledger, run.store, ports.clock())
            except Refused:
                failed.append("accounting")
        if faults:
            failed.append("incumbent")
    if survivors:  # a stopped run is not closed over a process that is still running
        failed.append("survivors")
    if failed:
        raise Refused(Refusal.CLOSE_INCOMPLETE, failed)
    forecast, falsifier = ("unknown", "unknown") if stopped else evaluate_forecast(brief, measurements)
    rollout = None
    trace = _trace_path(run)
    if trace is not None and trace.is_file():
        if stopped:
            # Before a draft exists the trace can grow across a retry. After one
            # exists, verify its original prefix against the live trace.
            prior = prepared.rollout if prepared else None
            boundary = prior.bytes if prior else research.complete_trace_size(trace)
            rollout = _archive_rollout(run, trace, boundary, name=prior.name if prior else f"stopped-{boundary}.jsonl")
        else:
            rollout = _archive_rollout(run, trace, proof["trace_verified_bytes"], proof=proof)
    elif not stopped:
        raise Refused(Refusal.CLOSE_INCOMPLETE, ["rollout"])
    review = bool(scan and scan.flagged) or not changes["ok"]
    label = report["decisions"][-1]["verdict"] if not stopped and not review else None
    if label == "nominated" and CHECKPOINT_CLOSE in binding.pinned_files:
        # The report keeps the measured result. No single native proof covers the whole comparison.
        label = None
    started = latest.operational.ended_at
    ended = prepared.operational.ended_at if prepared else max(started, ports.clock())
    return CloseRecord(
        run_id=run.id, request_sha256=claim.request_sha256, terminal="stopped" if stopped else "completed",
        operational=Operational(usage.Phase.DIAGNOSIS if stopped else usage.Phase.CLOSURE, started, ended,
                                latest.operational.reason if stopped else None, "clean"),
        scientific=Scientific(label, forecast, falsifier, claim.route),
        accounting=Accounting(ledger.ledger_sha256 if ledger else None, ledger.usage_known if ledger else None),
        continuation=Continuation(latest.continuation.preflight_sha256, digest(proof) if proof else None),
        rollout=rollout, diff=diff, scan=scan, scope=scope, incumbent=IncumbentCheck(claim.incumbent, head_tree, not faults),
        inventory=changes, review_hold=review, owned_survivors=len(survivors))


def _inventory_check(run: Run, ports: Ports, work: Path) -> dict[str, object]:
    """The configuration inventory now against the one admission recorded: which entries changed. A reader that is missing or
    refuses is a change that cannot be shown, which holds the close for review."""
    if ports.inventory is None:
        return {"ok": False, "unavailable": True}
    try:
        change = compare_inventories(stored_inventory(run), ports.inventory(work))
    except InventoryRefused as error:
        return {"ok": False, "unavailable": True, "reason": error.reason_code}
    return change.projection()


def _trace_path(run: Run) -> Path | None:
    if not preflight_started(run):
        return None
    start = preflight_start_of(run)
    context = start.get("context") if type(start) is dict else None
    trace = context.get("trace_path") if type(context) is dict else None
    return Path(trace) if type(trace) is str else None


def _valid_closure_faults(claim: Claim, records: RunRecords, report: Record | None, proof: Record | None,
                          ledger: EnvelopeLedger | None, submission: Submission | None) -> list[str]:
    """The conditions a completed run must meet, read from replayed receipts and never from prose."""
    if report is None or proof is None or ledger is None or submission is None:
        return ["evidence"]
    failed = []
    decisions = report.get("decisions")
    try:
        sound = (report.get("research_id") == claim.research_id and report.get("state") == "finished" and
                 report.get("hold") is None and report.get("started_attempts") == report.get("completed_attempts") and
                 type(report.get("started_attempts")) is int and report["started_attempts"] <= records.max_attempts and
                 Decimal(report["reserved_api_equivalent_usd"]) == 0 and report.get("usage_known", True) is True and
                 Decimal(report["spent_api_equivalent_usd"]) <= records.max_usd)
    except (KeyError, TypeError, ArithmeticError):
        sound = False
    if not sound:
        failed.append("report")
    if not decisions or decisions[-1].get("candidate") != submission.candidate or decisions[-1].get("baseline") != claim.incumbent:
        failed.append("decision")
    # A scored run says which route it was judged by; a run rejected before any trial was not scored and says nothing.
    assessment = report.get("assessment")
    if assessment is not None and (type(assessment) is not dict or assessment.get("route") != claim.route):
        failed.append("route")
    if proof.get("continuation_verified") is not True or proof.get("research_id") != claim.research_id:
        failed.append("continuation")
    mark = getattr(records.spec, "checkpoint", None)
    if mark and (not isinstance(report.get("checkpoint"), dict) or report["checkpoint"].get("uninterrupted") is not False
                 or report["checkpoint"].get("evidence_sha256") != mark.evidence_sha256 or
                 report.get("started_attempts") != SCHEDULED_STARTS or proof.get("uninterrupted") is not False or
                 proof.get("checkpoint_sha256") != mark.evidence_sha256 or mark.research_id not in ledger.research_ids):
        failed.append("checkpoint")
    if claim.research_id not in ledger.research_ids:
        failed.append("accounting")
    return failed


def reconcile(*, binding: Binding, ports: Ports, supervisor_restarted: bool = False) -> list[dict[str, str | None]]:
    """Bring every run in line with its durable records, never resuming one.

    A claim without an outcome was an interrupted preparation. A latched stop whose outcome was never written is finished. After
    a supervisor restart every run that is not stopped or closed is ended as stopped. A run whose advance died mid-step, with its
    lock free, is stopped.
    """
    store = Store(binding.state_root)
    dispositions = []
    for claim in store.claims():
        run = store.run(claim)
        with lock_or_none(run.dir / "run.lock") as free:
            if not free:
                dispositions.append({"run_id": run.id, "outcome": None, "action": "busy"})
                continue
            chain = run.outcomes()
            latest = chain.last
            action = "unchanged"
            if latest is None:
                finish_stop(run, ports, reason="preparation_interrupted", sequence=0, chain=chain)
                action = "preparation_interrupted"
            elif latest.outcome is Outcome.CLOSED and not run.exists("close.json"):
                _finish_close_publication(run, chain)
                action = "close_published"
            elif latest.outcome not in (Outcome.STOPPED, Outcome.CLOSED):
                if run.stop_requested():
                    settle(run, ports, chain)
                    action = "stop_finished"
                elif supervisor_restarted:
                    finish_stop(run, ports, reason="supervisor_restart", sequence=0, chain=chain)
                    action = "supervisor_restart"
                elif _advance_interrupted(run):
                    finish_stop(run, ports, reason="advance_interrupted", sequence=0, chain=chain)
                    action = "advance_interrupted"
            dispositions.append({"run_id": run.id, "outcome": chain.last.outcome.value if chain.last else None, "action": action})
    return dispositions


def _advance_interrupted(run: Run) -> bool:
    started, finished = advance_steps(run)
    return bool(started - finished)


def status(*, binding: Binding, ports: Ports) -> dict[str, object]:
    """The study at a glance, decoded from durable records only."""
    store = Store(binding.state_root)
    runs = []
    for claim in store.claims():
        run = store.run(claim)
        latest = run.current()
        runs.append({"slot": claim.slot, "run_id": run.id, "request_sha256": claim.request_sha256,
                     "outcome": latest.outcome.value if latest else None, "latched": run.stop_requested()})
    return {"study_id": binding.study_id, "slots": binding.slots, "slots_used": len(runs), "runs": runs}


def _do_admit(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    return admit(AdmissionRequest.from_dict(load(args.request)), Brief.from_dict(load(args.brief)), binding=binding, ports=ports)


def _do_preflight_start(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    return preflight_start(args.run, goal_reading=load(args.goal_reading), trace=args.trace, binding=binding, ports=ports)


def _do_preflight_finish(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    return preflight_finish(args.run, goal_reading=load(args.goal_reading), binding=binding, ports=ports)


def _do_request(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    return handle_request(load(args.source), binding=binding, ports=ports)


def _do_stop(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    if (args.run is None) == (args.request is None):
        raise RecordIntegrityError("name one of --run and --request")
    return stop_request(Store(binding.state_root), run_id=args.run, request_sha256=args.request, reason=args.reason,
                        sequence=args.sequence, ending=ports)


def _do_close(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    return close_run(args.run, binding=binding, ports=ports)


def _do_reconcile(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    return {"runs": reconcile(binding=binding, ports=ports, supervisor_restarted=args.supervisor_restarted)}


def _do_status(args: argparse.Namespace, binding: Binding, ports: Ports) -> object:
    return status(binding=binding, ports=ports)


REQUIRED_PATH = {"type": Path, "required": True}
# Every command: its arguments and what it does. All of them also take --binding.
COMMANDS = {
    "admit": ((("--request", REQUIRED_PATH), ("--brief", REQUIRED_PATH)), _do_admit),
    "preflight-start": ((("--run", {"required": True}), ("--goal-reading", REQUIRED_PATH), ("--trace", REQUIRED_PATH)),
                        _do_preflight_start),
    "preflight-finish": ((("--run", {"required": True}), ("--goal-reading", REQUIRED_PATH)), _do_preflight_finish),
    "request": ((("--from", {**REQUIRED_PATH, "dest": "source"}),), _do_request),
    "stop": ((("--run", {}), ("--request", {}), ("--reason", {"choices": STOP_REASONS, "required": True}),
              ("--sequence", {"type": int, "default": 0})), _do_stop),
    "close": ((("--run", {"required": True}),), _do_close),
    "reconcile": ((("--supervisor-restarted", {"action": "store_true"}),), _do_reconcile),
    "status": ((), _do_status),
}


def _succeeded(result: object) -> bool:
    if isinstance(result, Response):
        return result.accepted
    if isinstance(result, Admission):
        return result.outcome is Outcome.AWAITING_GOAL
    return True


def print_json(value: object) -> None:
    print(canonical_json(jsonable(value)))


def main(argv: Sequence[str] | None = None, *, ports_factory: Callable[[Binding], Ports] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Admit, supervise and close one research run. No Goal, grant or model call is made here.")
    commands = parser.add_subparsers(dest="action", required=True)
    for name, (arguments, _) in COMMANDS.items():
        command = commands.add_parser(name)
        command.add_argument("--binding", type=Path, required=True)
        for flag, options in arguments:
            command.add_argument(flag, **options)
    args = parser.parse_args(argv)
    try:
        binding = load_binding(args.binding)
        result = COMMANDS[args.action][1](args, binding, (ports_factory or default_ports)(binding))
    except Refused as error:
        print_json({"refused": error.reason.value, "detail": list(error.detail)})
        return 1
    except UNAVAILABLE as error:
        print_json({"invalid": True, "error": type(error).__name__})
        return 2
    print_json(result)
    return 0 if _succeeded(result) else 1


if __name__ == "__main__":
    raise SystemExit(main())
