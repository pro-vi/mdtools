"""Bounded research admission and replay above the existing campaign runner.

An operator grant is supplied on each mutation. Saved authority is audit evidence,
never permission to launch. This module does not implement a provider or grader.

One run tests one hypothesis over every task for a fixed number of repetitions per arm and decides only on the complete
schedule. The decision rule is `bench.stats.decide`; a nomination never replaces the incumbent.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
import decimal
from decimal import Decimal
import fcntl
from fractions import Fraction
import hashlib
import math
import os
from pathlib import Path
import platform
import re
import socket
import statistics
import subprocess
import sys
from typing import Iterator, Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import harness, stats
from bench.candidate_sandbox import CandidateSandbox, Reason, cargo_test_policy
from bench.claude_shell import ContainmentError
from bench.agg_util import estimated_usd_total
from bench.command_policy import (CliCondition, ConditionPin, ToolGuidance,
    DYLD_PROFILE, NativeWarmupError, ProducerInspectionTimeout, PROCESS_REAP_TIMEOUT_SECONDS, _stop_owned_group,
    bounded_platform, build_pinned_condition, resolve_toolkit, tool_reference, verify_condition)
from bench.process_lifecycle import (ControllerStepTimeout, PhaseTimings, ProcessDeadline,
                                    capture_command, operation_deadline)
from bench.manifest import (CORE_TASK_IDS, CampaignConfig, CampaignSpec, DevelopmentPreparationConsent,
    DEVELOPMENT_CONDITIONS, LiveRunGrant, canonical_json, require_git_revision,
    sha256_file, sha256_text)
from bench.agg_util import TrialView
from bench.report import report_campaign, trial_views
from bench.trial_records import (SCHEMA, AttemptResult, AttemptStart, RecordIntegrityError,
    ToolCall, admission_fault, decode_record_json, record_dict, require_digest,
    require_index, require_quantity, require_text, ADMISSION_FAULTS, INFRASTRUCTURE_REASONS)


TASKS = CORE_TASK_IDS
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
PRODUCT_PATHS = ("Cargo.toml", "Cargo.lock", "README.crate.md", "src", "benches", "tests")
MAX_CONSECUTIVE_WARMUP_FAULTS = 3
POLICY = {
    "tasks": TASKS, "roles": DEVELOPMENT_CONDITIONS, "repetitions": 8, "maximum_iterations": 1,
    # Contiguous repetitions, reported for information only; they never enter the decision.
    "time_blocks": ((0, 1), (2, 3), (4, 5), (6, 7)),
    # The mean success loss a route accepts. The resource route nominates a cost cut that loses up to this much; the
    # correctness route nominates only a gain, and its margin only decides when it rejects.
    "success_margin_points": {"resource": 10, "correctness": 5}, "cost_tolerance": (3, 16),
    # What the cost tests read. A raw receipt cost has no verified upper bound, so the development target is a capped utility:
    # each attempt is scored min(cost, cap). Totals, reservations and reports keep every raw dollar; the capped score certifies
    # no raw saving, and an approval for it is an approval for the screen only.
    "cost_support": {"metric": stats.CAPPED_DEVELOPMENT_UTILITY, "cap_usd": (1, 10), "provenance": stats.APPROVED_BOUNDED_METRIC},
    # The rule itself: its thresholds, bets, scores and contrasts, and the digest of the code that applies them.
    "statistic": stats.RULE,
}
POLICY_SHA256 = sha256_text(canonical_json(POLICY))
# The resource quantities a report measures, each with the unit of its absolute candidate-minus-baseline difference.
# Only Bash calls are counted (see `_measure`), so the quantity is named for them.
RESOURCES = {"cost_difference": "usd", "token_difference": "tokens", "bash_call_difference": "count"}
# The names a research report gives its measurements, ``<metric>:<units>``. A brief writes its forecast and falsifier in these names
# and they are evaluated from the report that carries them. A report carries them only for a completed assessment, as candidate
# minus baseline equal-task means (``percent`` is relative to the baseline's equal-task mean); a run rejected before any trial
# leaves every forecast and falsifier unknown.
MEASUREMENT_KEYS = ("success_difference:points",
                    *(f"{name}:{unit}" for name, absolute in RESOURCES.items() for unit in ("percent", absolute)))
# The reasons of a run rejected before any trial, and of one still waiting for its schedule; the reasons of a scored run are
# `stats.REASONS`.
PROTECTED_PATH_CHANGED, UNCHANGED_PRODUCER, PRODUCT_TESTS_FAILED = (
    "protected_product_path_changed", "unchanged_producer", "product_tests_failed")
PRECHECK_REASONS = (PROTECTED_PATH_CHANGED, UNCHANGED_PRODUCER, PRODUCT_TESTS_FAILED)
AWAITING_SCHEDULE = "awaiting_assessment_schedule"
# Where a trusted launch controller's response carries the two receipts the native proof reads, under its ``detail``.
REGISTRATION, TERMINAL = "registration", "terminal"
# Two days is a generous operating allowance for serialized preparation and
# advance work. Owned-child shutdown has separate finite allowances; neither
# allowance extends the frozen per-trial execution deadline.
CONTROLLER_STEP_TIMEOUT_SECONDS = 172800
_STEP_PHASES = frozenset(("advance", "validation", "preparation", "canary", "assessment"))
HOLD_CODES = frozenset((*ADMISSION_FAULTS, *INFRASTRUCTURE_REASONS,
    "controller_fault", "controller_step_timeout", "controller_step_interrupted", "process_timeout",
    "producer_inspection_timeout", "operator_stop", "preflight_required", "proposal_required",
    "native_launcher_warmup_timeout", "registry_lock_timeout", "process_enumeration_timeout",
    "owned_process_stop_timeout", "step_cleanup_timeout", "containment_error",
    "preparation_or_evidence_fault", "unfinished_attempt", "unknown_estimated_cost",
    "unknown_resource_measurement", "incomplete_evidence", "missing_attempt_start",
    "native_launcher_warmup_fault", "native_launcher_warmup_limit", "research_allocation_exceeded",
    "allocation_exceeded", "usage_allocation_exceeded", "attempt_allowance_exhausted",
    "usage_allowance_exhausted", "child_did_not_start_exactly_one_attempt", "canary_failed",
    "live_attempt_limit", "grant_exhausted", "incomplete_contract_prefix", "capture_unavailable", "grader_unavailable",
    "permission_denied", "model_identity_unavailable", "model_mismatch", *(reason.value for reason in Reason)))


@dataclass
class _ControllerStep:
    root: Path
    directory: Path
    phase: str = "validation"
    hold: str | None = None
    timings: dict[str, float | None] | None = None
    reason_code: str | None = None
    cleanup_fault: str | None = None


_active_step: ContextVar[_ControllerStep | None] = ContextVar("active_research_step", default=None)


def _hold_code(value: object) -> str:
    return value if type(value) is str and value in HOLD_CODES else "controller_fault"


def _failure_reason(error: BaseException) -> str:
    if isinstance(error, ControllerStepTimeout):
        return "controller_step_timeout"
    if isinstance(error, subprocess.TimeoutExpired):
        return "process_timeout"
    if isinstance(error, ProducerInspectionTimeout):
        return "producer_inspection_timeout"
    if isinstance(error, (NativeWarmupError, ContainmentError)):
        return _hold_code(error.reason_code)
    return "controller_fault"


def _failure_timings(error: BaseException) -> dict[str, float | None] | None:
    value = getattr(error, "timings", None)
    if isinstance(value, PhaseTimings):
        return value.snapshot()
    if value is not None:
        return PhaseTimings.from_dict(value).snapshot()
    return None


def _last_step(root: Path, spec: ResearchSpec) -> dict[str, object] | None:
    # Historical readers are frozen separately. Never reinterpret their runs here.
    if spec.controller_sha256 != sha256_file(__file__):
        return None
    directory = root / "controller-steps"
    if not directory.exists():
        return None
    harness._assert_no_symlinks(directory)
    paths = sorted(directory.iterdir())
    if [path.name for path in paths] != [f"{number:04d}" for number in range(1, len(paths) + 1)]:
        raise RecordIntegrityError("invalid controller step sequence")
    last = None
    active = _active_step.get()
    for number, path in enumerate(paths, 1):
        if last and last["hold"] not in (None, "operator_stop"):
            raise RecordIntegrityError("controller advanced past a fault")
        start = read_record(path, "started.json")
        if start != {"research_id": spec.identity, "controller_sha256": spec.controller_sha256, "number": number}:
            raise RecordIntegrityError("controller step identity changed")
        if active is not None and active.directory == path:
            last = None
            continue
        if not (path / "finished.json").exists():
            if path != paths[-1]:
                raise RecordIntegrityError("controller advanced past an unfinished step")
            last = {"hold": "controller_step_interrupted", "phase": "advance", "timings": None,
                    "reason_code": "controller_step_interrupted", "cleanup_fault": None}
            continue
        finished = read_record(path, "finished.json")
        if (type(finished) is not dict or set(finished) != {"start_sha256", "hold", "phase", "timings", "reason_code", "cleanup_fault"} or
                finished["start_sha256"] != sha256_file(path / "started.json") or
                type(finished["phase"]) is not str or finished["phase"] not in _STEP_PHASES or
                (finished["hold"] is not None and finished["hold"] not in HOLD_CODES) or
                (finished["reason_code"] is not None and finished["reason_code"] not in HOLD_CODES) or
                finished["cleanup_fault"] not in (None, "step_cleanup_unverified")):
            raise RecordIntegrityError("invalid controller step outcome")
        timing = finished["timings"]
        if timing is not None and (type(timing) is not dict or set(timing) != set(PhaseTimings().snapshot()) or
                any(value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0)
                    for value in timing.values())):
            raise RecordIntegrityError("invalid controller timeout timing")
        if last and last["hold"] not in (None, "operator_stop"):
            raise RecordIntegrityError("controller advanced past a fault")
        last = finished
    return last


@contextmanager
def _controller_step(root: Path, spec: ResearchSpec) -> Iterator[_ControllerStep]:
    if spec.controller_sha256 != sha256_file(__file__) or spec.harness_sha256 != harness.harness_source_identity():
        raise RecordIntegrityError("frozen evaluator or research policy changed")
    parent = root / "controller-steps"
    number = len(list(parent.iterdir())) + 1 if parent.exists() else 1
    directory = parent / f"{number:04d}"
    _publish(directory, "started.json", {"research_id": spec.identity,
        "controller_sha256": spec.controller_sha256, "number": number})
    step = _ControllerStep(root, directory)
    token = _active_step.set(step)
    try:
        with operation_deadline("advance", CONTROLLER_STEP_TIMEOUT_SECONDS):
            yield step
    except BaseException as error:
        step.hold = "controller_step_timeout" if isinstance(error, ControllerStepTimeout) else "controller_fault"
        step.reason_code = _failure_reason(error)
        error.research_phase = step.phase
        if getattr(error, "cleanup_fault", None) == "step_cleanup_unverified":
            step.cleanup_fault = error.cleanup_fault
        if isinstance(error, ControllerStepTimeout):
            if error.phase == "preparation":
                step.phase = "preparation"
            error.phase = step.phase
            error.research_id = spec.identity
        step.timings = _failure_timings(error)
        raise
    finally:
        _active_step.reset(token)
        _publish(directory, "finished.json", {"start_sha256": sha256_file(directory / "started.json"),
            "hold": step.hold, "phase": step.phase, "timings": step.timings,
            "reason_code": step.reason_code, "cleanup_fault": step.cleanup_fault})


def runtime_identity(config: CampaignConfig) -> str:
    source=Path(harness.__file__).parent
    content={"files":{name:sha256_file(source/name) for name in
        ("neutral_scorer.py","requirements.lock","claude_shell.py")},
        "python":sys.version,"python_sha256":sha256_file(sys.executable),
        "toolkit":{name:sha256_file(path) for name,path in resolve_toolkit().items()}}
    if config.claude_executable is not None:
        content.update(runner_sha256=sha256_file(config.claude_executable),
                       native_profile_sha256=sha256_file(DYLD_PROFILE),platform=bounded_platform())
    return sha256_text(canonical_json(content))


def _closed(raw: object, kind: type) -> dict[str, object]:
    if type(raw) is not dict or set(raw) != {field.name for field in fields(kind)}:
        raise RecordIntegrityError("missing or unknown " + kind.__name__ + " fields")
    return dict(raw)


def _envelope(schema: str, record: str, expected: str) -> None:
    if schema != SCHEMA or record != expected:
        raise RecordIntegrityError("unknown research record")


@dataclass(frozen=True)
class ResearchCheckpoint:
    """A grant binds an exact prefix of an earlier comparison. It grants nothing by itself."""

    source: str
    research_id: str
    candidate: str
    count: int
    spent_usd: str
    evidence_sha256: str
    refused_until: int | None

    def __post_init__(self) -> None:
        if type(self.source) is not str or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", self.source):
            raise RecordIntegrityError("checkpoint must name a sibling run")
        require_digest(self.research_id, "checkpoint source")
        require_git_revision(self.candidate)
        require_index(self.count, "completed trials")
        require_digest(self.evidence_sha256, "checkpoint evidence")
        if self.refused_until is not None:
            require_index(self.refused_until, "checkpoint refusal reset")
            if not self.refused_until:
                raise RecordIntegrityError("checkpoint refusal lacks reset")
        length = len(DEVELOPMENT_CONDITIONS) * (1 + len(TASKS) * POLICY["repetitions"])
        if not 0 < self.count < length:
            raise RecordIntegrityError("checkpoint needs a nonempty incomplete schedule")
        try:
            if (type(self.spent_usd) is not str or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[Ee][-+]?[0-9]+)?", self.spent_usd)
                    or not Decimal(self.spent_usd).is_finite()):
                raise ValueError
        except (ValueError, decimal.InvalidOperation):
            raise RecordIntegrityError("invalid checkpoint amount") from None

    def progress(self, started: int, spent: Decimal) -> dict[str, object]:
        """The controller limits the whole comparison. Only the new segment adds to the standing allocation."""
        if type(started) is not int or started < self.count or not spent.is_finite() or spent < Decimal(self.spent_usd):
            raise RecordIntegrityError("checkpoint exceeds cumulative records")
        return {**record_dict(self), "uninterrupted": False, "new_attempts": started - self.count,
                "new_spent_usd": str(spent - Decimal(self.spent_usd))}


@dataclass(frozen=True)
class ResearchSpec:
    config: CampaignConfig
    preparation_consent: DevelopmentPreparationConsent
    product_root: str
    initial_baseline: str
    cargo: str
    harness_sha256: str
    controller_sha256: str
    runtime_sha256: str
    # The commit that holds the controller and harness sources a later replay re-runs; the product incumbent
    # (`initial_baseline`) is a separate choice and need not be the same commit.
    controller_source_commit: str
    # The one route this run is judged by, fixed here and never chosen after results.
    route: str
    policy_sha256: str = POLICY_SHA256
    schema: str = SCHEMA
    record: str = "research_spec"
    checkpoint: ResearchCheckpoint | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self) -> None:
        _envelope(self.schema, self.record, "research_spec")
        if self.checkpoint is not None and type(self.checkpoint) is not ResearchCheckpoint:
            raise RecordIntegrityError("invalid research checkpoint")
        if not isinstance(self.config, CampaignConfig) or type(self.preparation_consent) is not DevelopmentPreparationConsent:
            raise RecordIntegrityError("research requires checked configuration and development consent")
        if (not self.config.development_study or self.config.task_ids != TASKS or
                self.config.repetitions != POLICY["repetitions"] or
                self.config.retry_allowance != 0 or self.config.guidance != "reference"):
            raise RecordIntegrityError(f"research requires the frozen {len(TASKS)}-task, {POLICY['repetitions']}-repetition policy")
        if self.route not in stats.ROUTES:
            raise RecordIntegrityError("research requires one predeclared route")
        self.preparation_consent.assert_scope(self.config)
        root = Path(self.config.output_root)
        if Path(self.config.pin_root) != root / "pins":
            raise RecordIntegrityError("research pin_root must be output_root/pins")
        for location in (self.product_root, self.cargo, self.config.output_root):
            require_text(location, "research location")
            if not Path(location).is_absolute() or ".." in Path(location).parts or location == "/":
                raise RecordIntegrityError("research requires safe absolute locations")
        if root == Path(self.product_root) or root in Path(self.product_root).parents:
            raise RecordIntegrityError("research output cannot contain the product repository")
        require_git_revision(self.initial_baseline)
        require_git_revision(self.controller_source_commit)
        if set(self.config.producer_commits.values()) != {self.initial_baseline}:
            raise RecordIntegrityError("research template must bind both initial roles to the baseline")
        for digest in (self.harness_sha256, self.controller_sha256, self.runtime_sha256, self.policy_sha256):
            require_digest(digest, "research identity")
        if self.policy_sha256 != POLICY_SHA256:
            raise RecordIntegrityError("research policy is not the qualified frozen policy")
        if self.live and (self.config.model != "claude-haiku-4-5-20251001" or self.config.effort is not None or
                          self.config.thinking_policy != "disabled"):
            raise RecordIntegrityError("live research requires the frozen evaluation model and thinking policy")

    @property
    def live(self) -> bool:
        return self.config.claude_executable is not None and self.config.endpoint is None

    @property
    def identity(self) -> str:
        return sha256_text(canonical_json(record_dict(self)))

    @classmethod
    def create(cls, config: CampaignConfig, preparation_consent: DevelopmentPreparationConsent,
               product_root: Path, initial_baseline: str, cargo: Path, *, controller_source_commit: str,
               route: str) -> ResearchSpec:
        return cls(config, preparation_consent, str(product_root), initial_baseline, str(cargo),
                   harness.harness_source_identity(), sha256_file(__file__), runtime_identity(config),
                   controller_source_commit, route)

    @classmethod
    def from_dict(cls, raw: object) -> ResearchSpec:
        if type(raw) is dict and "checkpoint" in raw:
            checkpoint = ResearchCheckpoint(**_closed(raw["checkpoint"], ResearchCheckpoint))
        else:
            checkpoint = None
        payload = _closed({**raw, "checkpoint": checkpoint} if type(raw) is dict else raw, cls)
        payload["config"] = CampaignConfig.from_dict(payload["config"])
        payload["preparation_consent"] = DevelopmentPreparationConsent.from_dict(payload["preparation_consent"])
        return cls(**payload)


@dataclass(frozen=True)
class ResearchGrant:
    research_id: str
    approval_quote: str
    max_iterations: int
    max_attempts: int
    max_usd: float
    schema: str = SCHEMA
    record: str = "research_grant"

    def __post_init__(self) -> None:
        _envelope(self.schema, self.record, "research_grant")
        require_digest(self.research_id, "granted research")
        require_text(self.approval_quote, "operator approval quote")
        for name in ("max_iterations", "max_attempts", "max_usd"):
            require_quantity(getattr(self, name), name, integral=name != "max_usd")
            if getattr(self, name) is None or getattr(self, name) <= 0:
                raise RecordIntegrityError("positive explicit research limits required")
        per_iteration = len(DEVELOPMENT_CONDITIONS) * (1 + len(TASKS) * POLICY["repetitions"])
        if self.max_iterations > POLICY["maximum_iterations"] or self.max_attempts > self.max_iterations * per_iteration:
            raise RecordIntegrityError("research grant exceeds the qualified iteration/trial scope")

    @property
    def identity(self) -> str:
        return sha256_text(canonical_json(record_dict(self)))

    def assert_scope(self, spec: ResearchSpec) -> None:
        if self.research_id != spec.identity or self.max_usd != spec.config.campaign_usd:
            raise RecordIntegrityError("research grant identity or allocation mismatch")

    @classmethod
    def from_dict(cls, raw: object) -> ResearchGrant:
        return cls(**_closed(raw, cls))


@dataclass(frozen=True)
class ResearchIteration:
    research_id: str
    number: int
    baseline: str
    candidate: str
    hypothesis: str
    schema: str = SCHEMA
    record: str = "research_iteration"

    def __post_init__(self) -> None:
        _envelope(self.schema, self.record, "research_iteration")
        require_digest(self.research_id, "iteration research")
        require_index(self.number, "iteration number")
        if self.number < 1:
            raise RecordIntegrityError("iteration numbers start at one")
        require_git_revision(self.baseline)
        require_git_revision(self.candidate)
        require_text(self.hypothesis, "hypothesis")

    @property
    def identity(self) -> str:
        return sha256_text(canonical_json(record_dict(self)))

    @classmethod
    def from_dict(cls, raw: object) -> ResearchIteration:
        return cls(**_closed(raw, cls))


@dataclass(frozen=True)
class ResearchDecision:
    iteration_id: str
    baseline: str
    candidate: str
    verdict: str
    reason: str
    evidence_sha256: str
    schema: str = SCHEMA
    record: str = "research_decision"

    def __post_init__(self) -> None:
        _envelope(self.schema, self.record, "research_decision")
        for value in (self.iteration_id, self.evidence_sha256):
            require_digest(value, "decision identity")
        for value in (self.baseline, self.candidate):
            require_git_revision(value)
        if self.verdict not in stats.LABELS:
            raise RecordIntegrityError("unknown research decision")
        if self.reason not in (*stats.REASONS, *PRECHECK_REASONS):
            raise RecordIntegrityError("unknown research decision reason")

    @classmethod
    def from_dict(cls, raw: object) -> ResearchDecision:
        return cls(**_closed(raw, cls))


def read_record(root: Path, name: str) -> object:
    return decode_record_json(harness._read_source(root, name))


def _publish(root: Path, name: str, payload: object) -> None:
    data = (canonical_json(record_dict(payload)) + "\n").encode()
    if (root / name).exists():
        if harness._read_source(root, name) != data:
            raise RecordIntegrityError("conflicting immutable research publication: " + name)
        return
    harness._write_private(root / name, data)


@contextmanager
def _locked(root: Path, *, create: bool = False) -> Iterator[Path]:
    root = harness._root(root)
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not root.is_dir() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise RecordIntegrityError("research root must be private and controller-owned")
    lock = root / ".research.lock"
    harness._assert_no_symlinks(lock)
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield root


def frozen_identities(spec: ResearchSpec) -> dict[str, str]:
    """The identities a research definition froze."""
    return {"harness": spec.harness_sha256, "controller": spec.controller_sha256, "policy": spec.policy_sha256,
            "runtime": spec.runtime_sha256}


def current_identities(spec: ResearchSpec) -> dict[str, str]:
    """The same identities as they are now, computed from the sources and the toolchain and never from a record."""
    return {"harness": harness.harness_source_identity(), "controller": sha256_file(__file__), "policy": POLICY_SHA256,
            "runtime": runtime_identity(spec.config)}


def _current(spec: ResearchSpec) -> None:
    if frozen_identities(spec) != current_identities(spec):
        raise RecordIntegrityError("frozen evaluator or research policy changed")
    harness._core_tasks(spec.config, spec.preparation_consent)


def _is_controller_source(name: str) -> bool:
    """A benchmark source file a replay re-runs: Python modules other than tests, and the dependency lock."""
    return (name.endswith(".py") and not name.startswith("test_") and name != "conftest.py") or name == "requirements.lock"


def controller_source_fault(spec: ResearchSpec) -> str | None:
    """None when `controller_source_commit` holds exactly the controller sources that run now, else a fixed reason.

    A later replay re-runs the sources of that commit, so a commit that differs from the running files in any of them (or
    lacks one, or holds one more) could not reproduce this run's report. Test modules are not controller sources.
    """
    here = Path(__file__).resolve().parent
    try:
        listing = harness._core_git(Path(spec.product_root), "ls-tree", "-z", spec.controller_source_commit + ":bench")
    except RecordIntegrityError:
        return "controller_source_commit_unavailable"
    committed = {}
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.decode().split()
        if _is_controller_source(name.decode("utf-8")):
            if mode not in ("100644", "100755") or kind != "blob":
                return "controller_source_not_regular_files"
            committed[name.decode("utf-8")] = oid
    running = {path.name for path in here.iterdir() if _is_controller_source(path.name) and path.is_file() and not path.is_symlink()}
    if set(committed) != running:
        return "controller_source_files_differ"
    for name, oid in committed.items():
        data = (here / name).read_bytes()
        if hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != oid:
            return "controller_source_files_differ"
    return None


def _authority(root: Path, spec: ResearchSpec, grant: ResearchGrant | None) -> ResearchGrant:
    if not isinstance(grant, ResearchGrant):
        raise RecordIntegrityError("explicit operator-supplied research grant required")
    grant.assert_scope(spec)
    saved = _audit_grant(root)
    if saved.identity != grant.identity:
        raise RecordIntegrityError("changed research authority requires a new explicitly scoped run")
    return grant


def _audit_grant(root: Path) -> ResearchGrant:
    raw = read_record(root,"authorization-evidence.json")
    if type(raw) is not dict or set(raw) != {"grant","grant_id","launch_authority"} or raw["launch_authority"] is not False:
        raise RecordIntegrityError("invalid research authorization evidence")
    grant = ResearchGrant.from_dict(raw["grant"])
    if grant.identity != raw["grant_id"]:
        raise RecordIntegrityError("research authorization digest mismatch")
    return grant


class ControllerSourceError(RecordIntegrityError):
    """The definition's `controller_source_commit` does not hold the running controller sources; `fault` is the fixed reason."""

    def __init__(self, fault: str) -> None:
        super().__init__("controller source commit does not hold the running controller sources: " + fault)
        self.fault = fault


def check_research(spec: ResearchSpec, grant: ResearchGrant | None) -> None:
    """Everything a definition must satisfy before anything is written, and nothing is written: the supplied grant names the
    definition, the evaluator and policy identities are the running ones, and the controller commit holds the running
    controller sources. A launch controller calls this before it spends a study slot."""
    if not isinstance(grant, ResearchGrant):
        raise RecordIntegrityError("explicit operator-supplied research grant required")
    grant.assert_scope(spec)
    _current(spec)
    if (fault := controller_source_fault(spec)) is not None:
        raise ControllerSourceError(fault)


def initialize_research(spec: ResearchSpec, grant: ResearchGrant | None) -> dict[str, object]:
    """Freeze the definition and audit the supplied grant (the publish step; `check_research` and `prefetch_dependencies` come
    first). Repeating it for the same definition and grant is a no-op."""
    check_research(spec, grant)
    with _locked(Path(spec.config.output_root), create=True) as root:
        allowed = {".research.lock", "research.json", "authorization-evidence.json", "iterations", "pins",
                   "preflight-start.json", "preflight.json", "controller-steps"}
        if any(path.name not in allowed for path in root.iterdir()):
            raise RecordIntegrityError("research destination contains unrelated state")
        if (root/"research.json").exists() or (root/"authorization-evidence.json").exists():
            if not ((root/"research.json").is_file() and (root/"authorization-evidence.json").is_file() and (root/"iterations").is_dir()):
                raise RecordIntegrityError("incomplete research initialization requires inspection")
            if load_research(root).identity != spec.identity:
                raise RecordIntegrityError("changed immutable research definition")
            _authority(root,spec,grant)
        _publish(root, "research.json", spec)
        _publish(root, "authorization-evidence.json", {"grant":record_dict(grant),
                  "grant_id":grant.identity,"launch_authority":False})
        (root / "iterations").mkdir(mode=0o700, exist_ok=True)
        return {"research_id": spec.identity, "provider_calls": 0, "launch_authority_from_saved_state": False,
                "next_action": "capture zero-trial preflight with the supplied grant" if spec.live else
                               "register an in-scope proposal with the supplied grant"}


def load_research(root: Path) -> ResearchSpec:
    spec = ResearchSpec.from_dict(read_record(root, "research.json"))
    if harness._root(Path(spec.config.output_root)) != harness._root(root):
        raise RecordIntegrityError("research root contradicts frozen definition")
    return spec


def _iterations(root: Path, spec: ResearchSpec) -> list[ResearchIteration]:
    """The registered iterations, in a canonical sequence. A decision never moves the incumbent, so every iteration names the
    definition's initial baseline, and the policy allows no more than its maximum."""
    directory = root / "iterations"
    harness._assert_no_symlinks(directory)
    result = []
    for path in sorted(directory.iterdir()):
        harness._assert_no_symlinks(path)
        if not path.is_dir():
            raise RecordIntegrityError("unexpected iteration entry")
        item = ResearchIteration.from_dict(read_record(path, "iteration.json"))
        if item.research_id != spec.identity or item.number != len(result)+1 or path.name != f"{item.number:04d}":
            raise RecordIntegrityError("iteration registry is not a canonical sequence")
        if item.baseline != spec.initial_baseline or item.number > POLICY["maximum_iterations"]:
            raise RecordIntegrityError("iteration baseline contradicts decision history")
        result.append(item)
    return result


def _iteration_root(root: Path, item: ResearchIteration) -> Path:
    return root / "iterations" / f"{item.number:04d}"


def _decision(root: Path, item: ResearchIteration) -> ResearchDecision | None:
    directory = _iteration_root(root, item)
    if not (directory / "decision.json").exists():
        return None
    decision = ResearchDecision.from_dict(read_record(directory, "decision.json"))
    if (decision.iteration_id, decision.baseline, decision.candidate) != (item.identity, item.baseline, item.candidate):
        raise RecordIntegrityError("decision contradicts its immutable proposal")
    return decision


def registration_receipt(item: ResearchIteration, created: bool) -> dict[str, object]:
    """What registering a proposal reports. `created` is true only for the call that made the iteration, so a repeat cannot
    stand for new work."""
    return {"iteration_id": item.identity, "number": item.number, "created": created, "provider_calls": 0,
            "next_action": "advance with the same supplied grant"}


def register_proposal(root: Path, proposal: object, *, grant: ResearchGrant | None,
                      goal_reading: object = None) -> tuple[ResearchIteration, bool]:
    """Return the immutable proposal and whether this locked call created it."""
    if type(proposal) is not dict or set(proposal) != {"baseline", "candidate", "hypothesis"}:
        raise RecordIntegrityError("proposal requires only baseline, candidate and hypothesis; no authority fields")
    with _locked(root) as root:
        spec = load_research(root)
        grant = _authority(root, spec, grant)
        _current(spec)
        stopped = _last_step(root, spec)
        if stopped and stopped["hold"] not in (None, "operator_stop"):
            raise RecordIntegrityError("controller hold forbids new proposal preparation")
        _require_preflight(root, spec, grant, goal_reading)
        items = _iterations(root, spec)
        evidence = _Evidence(root, spec, items)
        _check_decisions(root, spec, items, evidence)
        account = _account(spec, items, evidence)
        if account["faults"]:
            raise RecordIntegrityError("unresolved research evidence forbids a new proposal")
        for item in items:
            if (item.baseline, item.candidate) == (proposal["baseline"], proposal["candidate"]):
                if item.hypothesis == proposal["hypothesis"]:
                    return item, False
                raise RecordIntegrityError("source pair already registered; inspect its existing hypothesis")
        if items and _decision(root, items[-1]) is None:
            raise RecordIntegrityError("unfinished iteration forbids a new proposal")
        if len(items) >= grant.max_iterations:
            raise RecordIntegrityError("research iteration allowance exhausted")
        item = ResearchIteration(spec.identity, len(items)+1, **proposal)
        if item.baseline != spec.initial_baseline:
            raise RecordIntegrityError("proposal has a stale baseline")
        if spec.checkpoint and spec.checkpoint.candidate != item.candidate:
            raise RecordIntegrityError("checkpoint candidate changed")
        for revision in (item.baseline, item.candidate):
            if harness._core_git(Path(spec.product_root), "rev-parse", f"{revision}^{{commit}}").decode().strip() != revision:
                raise RecordIntegrityError("proposal source must resolve to its exact commit")
        _publish(_iteration_root(root, item), "iteration.json", item)
        return item, True


def path_in_scope(path: str) -> bool:
    """Whether a candidate may change ``path``: the CLI and its tests, the data projection and the protocol text. ``scope_fault``
    applies this to every product path a candidate changes, and a brief may name only paths that pass it."""
    return (path.startswith("src/cli/") or path in ("src/data.rs", "src/protocol.rs") or
            (path.startswith("tests/cli") and path.endswith(".rs")))


def scope_fault(spec: ResearchSpec, candidate: str) -> str | None:
    """``protected_product_path_changed`` when ``candidate`` changes any product path outside ``path_in_scope``, else None."""
    changed = harness._core_git(Path(spec.product_root), "diff", "--no-renames", "--name-only", "-z", spec.initial_baseline,
                               candidate, "--", *PRODUCT_PATHS).decode().split("\0")
    for path in filter(None, changed):
        if not path_in_scope(path):
            return PROTECTED_PATH_CHANGED
    return None


def _pin(raw: object) -> ConditionPin:
    if type(raw) is not dict:
        raise RecordIntegrityError("invalid research producer pin")
    payload = dict(raw)
    payload["condition"] = CliCondition(payload["condition"])
    return ConditionPin(**payload)


def _configs(spec: ResearchSpec, item: ResearchIteration) -> dict[str, CampaignConfig]:
    directory = _iteration_root(Path(spec.config.output_root), item)
    common = replace(spec.config, pin_root=str(Path(spec.config.pin_root) / f"{item.number:04d}"),
                     producer_commits={"baseline": item.baseline, "candidate": item.candidate})
    return {"canary": replace(common, task_ids=("cli-canary",), repetitions=1, output_root=str(directory / "canary")),
            "assessment": replace(common, output_root=str(directory / "assessment"))}


def _consent(spec: ResearchSpec, config: CampaignConfig) -> DevelopmentPreparationConsent | None:
    return None if config.phase == "canary" else replace(spec.preparation_consent, output_roots=(config.output_root,))


def _prepared(root: Path, spec: ResearchSpec, item: ResearchIteration) -> dict[str, object] | None:
    directory = _iteration_root(root, item)
    if not (directory / "prepared.json").exists():
        return None
    raw = read_record(directory, "prepared.json")
    if type(raw) is not dict or set(raw) != {"iteration_id", "pins", "campaigns", "verification"} or raw["iteration_id"] != item.identity:
        raise RecordIntegrityError("invalid prepared iteration")
    bindings = {"baseline": item.baseline, "candidate": item.candidate}
    if type(raw["pins"]) is not dict or set(raw["pins"]) != set(DEVELOPMENT_CONDITIONS):
        raise RecordIntegrityError("prepared producer inventory changed")
    for role, value in raw["pins"].items():
        pin = _pin(value)
        if pin.condition.value != role:
            raise RecordIntegrityError("prepared producer role changed")
        for locator in (pin.executable, pin.schema_path):
            if type(locator) is not str or root not in harness._root(Path(locator)).parents:
                raise RecordIntegrityError("research producer locator escapes its run")
        verify_condition(pin, producer_commits=bindings)
    if type(raw["campaigns"]) is not dict or set(raw["campaigns"]) != {"canary", "assessment"}:
        raise RecordIntegrityError("prepared child inventory changed")
    for name, config in _configs(spec, item).items():
        child = CampaignSpec.from_dict(raw["campaigns"][name])
        saved = read_record(Path(config.output_root), "proposal.json")
        if saved != {"authorization": "not granted", "identity": child.identity, "spec": record_dict(child)}:
            raise RecordIntegrityError("prepared child proposal changed")
        if dict(child.producer_commits) != bindings:
            raise RecordIntegrityError("prepared child source selection changed")
    if raw["verification"] != _product_verification(directory, spec, exit_code=0):
        raise RecordIntegrityError("prepared product verification changed")
    return raw


def _product_verification(directory: Path, spec: ResearchSpec, *, exit_code: int) -> dict[str, object]:
    verification = read_record(directory, "product-check.json")
    if (type(verification) is not dict or set(verification) != {"argv", "exit_code", "artifacts"} or
            type(verification["exit_code"]) is not int or verification["exit_code"] != exit_code):
        raise RecordIntegrityError("required product verification unavailable")
    if verification["argv"] != [spec.cargo, "test", "--locked", "--offline", "--all-targets"]:
        raise RecordIntegrityError("product verification command changed")
    if type(verification["artifacts"]) is not dict or set(verification["artifacts"]) != {"product-check.stdout", "product-check.stderr"}:
        raise RecordIntegrityError("product verification artifacts missing")
    for name, digest in verification["artifacts"].items():
        if hashlib.sha256(harness._read_source(directory, name)).hexdigest() != digest:
            raise RecordIntegrityError("product verification artifact changed")
    if exit_code == 101 and not _has_product_failure_diagnostic(
            harness._read_source(directory, "product-check.stdout"),
            harness._read_source(directory, "product-check.stderr")):
        raise RecordIntegrityError("product failure diagnostic is missing")
    return verification


def _has_product_failure_diagnostic(stdout: bytes, stderr: bytes) -> bool:
    pattern = rb"(?m)^(?:test result: FAILED(?:[. ;]|$)|error\[E[0-9]{4}\]:)"
    return any(re.search(pattern, stream) is not None for stream in (stdout, stderr))


def prefetch_dependencies(spec: ResearchSpec) -> None:
    """Fetch the frozen baseline's locked dependencies into the local cache so every later build runs offline. It writes
    nothing under the research root, and a launch controller runs it before it spends a study slot."""
    source = Path(spec.product_root)
    expected = {name: harness._core_git(source, "show", f"{spec.initial_baseline}:{name}")
                for name in ("Cargo.toml", "Cargo.lock")}
    if any(harness._read_source(source, name) != data for name, data in expected.items()):
        raise RecordIntegrityError("dependency manifest differs from the frozen baseline")
    try:
        checked = _run_product_check([spec.cargo, "fetch", "--locked", "--offline"], source,
            {"PATH": str(Path(spec.cargo).parent) + ":/usr/bin:/bin", "HOME": str(Path.home()), "LC_ALL": "C"})
    except subprocess.SubprocessError:
        raise RecordIntegrityError("dependency cache preflight did not finish before admission") from None
    if checked.returncode:
        raise RecordIntegrityError("dependency cache preflight failed before admission; explicitly fetch dependencies before retrying")
    if any(harness._read_source(source, name) != data for name, data in expected.items()):
        raise RecordIntegrityError("dependency manifest changed during preflight")


PRODUCT_CHECK_TIMEOUT_SECONDS = 28800


def _run_product_check(command: list[str], source: Path, environment: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    """Own Cargo and its descendants, including on timeout or interruption."""
    return capture_command(command, cwd=source, env=environment,
                           timeout_seconds=PRODUCT_CHECK_TIMEOUT_SECONDS)


def _run_candidate_check(command: list[str], source: Path, environment: dict[str, str],
                         *, repo: Path) -> subprocess.CompletedProcess[bytes]:
    """Run candidate-controlled product tests in a kernel-enforced sandbox, never on the host. The sandbox may only read
    the source, so Cargo builds into its scratch."""
    with CandidateSandbox(cargo_test_policy(Path(command[0]), source, repo)) as sandbox:
        return sandbox.run(command, cwd=source, env={**environment, "CARGO_TARGET_DIR": str(sandbox.scratch / "target")},
                           timeout_seconds=PRODUCT_CHECK_TIMEOUT_SECONDS)


def _prepare(root: Path, spec: ResearchSpec, item: ResearchIteration, grant: ResearchGrant) -> None:
    with operation_deadline("preparation", CONTROLLER_STEP_TIMEOUT_SECONDS):
        _prepare_iteration(root, spec, item, grant)


def _prepare_iteration(root: Path, spec: ResearchSpec, item: ResearchIteration, grant: ResearchGrant) -> None:
    directory = _iteration_root(root, item)
    if _prepared(root, spec, item) is not None or _decision(root, item) is not None:
        return
    if (directory / "preparing.json").exists():
        raise RecordIntegrityError("interrupted iteration preparation requires inspection")
    if spec.checkpoint:
        _prepare_checkpoint(root, spec, item, grant)
        return
    fault = scope_fault(spec, item.candidate)
    if fault is not None:
        evidence = {"iteration_id": item.identity, "reason": fault}
        _publish(directory, "precheck.json", evidence)
        _publish(directory, "decision.json", ResearchDecision(item.identity, item.baseline, item.candidate,
            "rejected", fault, sha256_text(canonical_json(evidence))))
        return
    _publish(directory, "preparing.json", {"iteration_id": item.identity})
    configs = _configs(spec, item)
    bindings = configs["assessment"].producer_commits
    pins = {}
    for role in bindings:
        target = Path(configs["assessment"].pin_root) / role
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        pins[role] = build_pinned_condition(Path(spec.product_root), CliCondition(role), target,
                                            cargo=Path(spec.cargo), producer_commits=bindings)
    builds = [decode_record_json(Path(pin.schema_path).with_name("build.json").read_bytes()) for pin in pins.values()]
    for name in ("argv", "environment", "cargo", "rustc", "lock_sha256", "package_version"):
        if builds[0].get(name) != builds[1].get(name):
            raise RecordIntegrityError("producer build inputs changed between baseline and candidate")
    signatures = [(pin.binary_sha256, pin.schema_sha256,
                   sha256_text(tool_reference(pin, guidance=ToolGuidance.REFERENCE, producer_commits=bindings)))
                  for pin in pins.values()]
    if signatures[0] == signatures[1]:
        evidence = {"iteration_id": item.identity, "reason": UNCHANGED_PRODUCER, "signatures": signatures}
        _publish(directory, "precheck.json", evidence)
        _publish(directory, "decision.json", ResearchDecision(item.identity, item.baseline, item.candidate,
            "rejected", UNCHANGED_PRODUCER, sha256_text(canonical_json(evidence))))
        return
    command = [spec.cargo, "test", "--locked", "--offline", "--all-targets"]
    source = Path(configs["assessment"].pin_root) / "candidate/source"
    checked = _run_candidate_check(command, source,
        {"PATH": str(Path(spec.cargo).parent) + ":/usr/bin:/bin", "HOME": str(Path.home()), "LC_ALL": "C", "CARGO_BUILD_JOBS": "1"},
        repo=Path(spec.product_root))
    artifacts = {}
    for name, payload in (("product-check.stdout", checked.stdout), ("product-check.stderr", checked.stderr)):
        _publish_bytes = directory / name
        harness._write_private(_publish_bytes, payload)
        artifacts[name] = sha256_file(_publish_bytes)
    verification = {"argv": command, "exit_code": checked.returncode, "artifacts": artifacts}
    _publish(directory, "product-check.json", verification)
    if checked.returncode == 101 and _has_product_failure_diagnostic(checked.stdout, checked.stderr):
        evidence = {"iteration_id": item.identity, "reason": PRODUCT_TESTS_FAILED,
                    "pins": {name: record_dict(pin) for name, pin in pins.items()}, "verification": verification}
        _publish(directory, "precheck.json", evidence)
        _publish(directory, "decision.json", ResearchDecision(item.identity, item.baseline, item.candidate,
            "rejected", PRODUCT_TESTS_FAILED, sha256_text(canonical_json(evidence))))
        return
    if checked.returncode:
        raise RecordIntegrityError("product verification did not complete successfully; inspect its evidence")
    campaigns = {name: harness.configured_campaign(config, prepare_only=True,
                    preparation_consent=_consent(spec, config))["spec"] for name, config in configs.items()}
    _publish(directory, "prepared.json", {"iteration_id": item.identity,
        "pins": {name: record_dict(pin) for name, pin in pins.items()}, "campaigns": campaigns,
        "verification": verification})


class _Campaign:
    """One campaign of an iteration as verified in this call: its frozen specification and every attempt in it.

    Attempts are kept by directory name and listed in name order, which is the order a fresh load lists them in, so the
    digest of a decision's evidence does not depend on how the campaign was read. `refresh` checks only the attempts that
    are new since the last read. A campaign that has not started has no directory yet and no attempts."""

    def __init__(self, directory: Path, loaded: CampaignSpec, starts: Sequence[AttemptStart], results: Sequence[AttemptResult],
                 faults: Sequence[str]) -> None:
        self.directory, self.spec = directory, loaded
        self.started = directory.exists()
        self.faults = list(faults)
        self._attempts: dict[str, list[AttemptStart | AttemptResult | None]] = {}
        for start in starts:
            self._attempts[harness.campaign_attempt_name(start.key)] = [start, None]
        for result in results:
            self._attempts[harness.campaign_attempt_name(result.key)][1] = result
        self.seen = self._listing()
        self._views: tuple[TrialView, ...] | None = None

    def _listing(self) -> set[str]:
        attempts = self.directory / "attempts"
        harness._assert_no_symlinks(attempts)
        return {path.name for path in attempts.iterdir()} if attempts.is_dir() else set()

    @property
    def starts(self) -> list[AttemptStart]:
        return [self._attempts[name][0] for name in sorted(self._attempts)]

    @property
    def results(self) -> list[AttemptResult]:
        return [self._attempts[name][1] for name in sorted(self._attempts) if self._attempts[name][1] is not None]

    def views(self) -> tuple[TrialView, ...]:
        if self._views is None:
            self._views = trial_views(tuple((self.spec.identity, *entry) for entry in self.spec.schedule), self.starts, self.results,
                                     campaign=self.spec)
        return self._views

    def refresh(self) -> None:
        """Check the attempts added since the last read as a full load would, then the records as a whole. The research and
        campaign locks keep anyone else from changing the earlier ones while this call holds them."""
        for name in sorted(self._listing() - self.seen):
            found = harness.load_campaign_attempt(self.spec, self.directory / "attempts" / name)
            if found is None:
                self.faults.append("missing_attempt_start")
            else:
                start, result, fault = found
                self._attempts[name] = [start, result]
                if fault:
                    self.faults.append(fault)
            self.seen.add(name)
        self._views = None
        self.views()  # the cross-checks a full load ends with: schedule membership, duplicates and dispositions


class _Evidence:
    """What one call knows about a research root's iterations, read and verified once: each preparation and, for a prepared
    iteration, its canary and assessment campaigns. The same object serves the accounting, the assessment and the status,
    and `refresh` brings a campaign forward after a dispatch."""

    def __init__(self, root: Path, spec: ResearchSpec, items: Sequence[ResearchIteration]) -> None:
        self.root, self.spec = root, spec
        self._prepared: dict[int, dict[str, object] | None] = {}
        self._campaigns: dict[tuple[int, str], _Campaign] = {}
        for item in items:
            self.load(item)

    def load(self, item: ResearchIteration) -> None:
        """Read an iteration afresh; also how a preparation made in this call enters."""
        self._prepared[item.number] = _prepared(self.root, self.spec, item)
        self._open(item)
        if self.spec.checkpoint and self.prepared(item) is not None:
            _verify_inherited(self.spec.checkpoint, item, self)

    def _open(self, item: ResearchIteration) -> None:
        """Read the campaigns of an iteration whose preparation has been read."""
        prepared = self._prepared[item.number]
        for name in ("canary", "assessment"):
            self._campaigns.pop((item.number, name), None)
            if prepared is not None:
                child = CampaignSpec.from_dict(prepared["campaigns"][name])
                directory = Path(_configs(self.spec, item)[name].output_root) / "campaign"
                if not directory.exists():
                    self._campaigns[(item.number, name)] = _Campaign(directory, child, (), (), ())
                    continue
                loaded, starts, results, faults = harness.load_campaign_bundles((directory,))
                if loaded.identity != child.identity:
                    raise RecordIntegrityError("foreign research child campaign")
                self._campaigns[(item.number, name)] = _Campaign(directory, loaded, starts, results, faults)

    def prepared(self, item: ResearchIteration) -> dict[str, object] | None:
        return self._prepared[item.number]

    def campaign(self, item: ResearchIteration, name: str) -> _Campaign:
        if self._prepared[item.number] is None:
            raise RecordIntegrityError("iteration has no checked preparation")
        return self._campaigns[(item.number, name)]

    def refresh(self, item: ResearchIteration, name: str) -> None:
        """Bring a campaign forward after a dispatch; the first dispatch of a campaign reads it whole."""
        found = self.campaign(item, name)
        if found.started:
            found.refresh()
        else:
            self._open(item)


def _account(spec: ResearchSpec, items: Sequence[ResearchIteration], evidence: _Evidence) -> dict[str, object]:
    starts, results, faults, identities = [], [], [], set()
    for item in items:
        if evidence.prepared(item) is None:
            if any((Path(config.output_root) / "campaign").exists() for config in _configs(spec, item).values()):
                raise RecordIntegrityError("child activity lacks registered preparation")
            continue
        for name in ("canary", "assessment"):
            child = evidence.campaign(item, name)
            if child.spec.identity in identities:
                raise RecordIntegrityError("research child identity reused across iterations")
            identities.add(child.spec.identity)
            starts.extend(child.starts)
            results.extend(child.results)
            faults.extend(child.faults)
    keys = [start.key for start in starts]
    if len(set(keys)) != len(keys):
        raise RecordIntegrityError("duplicate research attempt")
    by_key = {result.key: result for result in results}
    if len(by_key) != len(results) or not set(by_key) <= set(keys):
        raise RecordIntegrityError("research result/start mismatch")
    reserved = Decimal(0)
    for start in starts:
        result = by_key.get(start.key)
        if result is None or result.usage.estimated_usd is None:
            reserved += Decimal(str(start.reservation_usd if start.reservation_usd is not None else spec.config.attempt_usd))
            faults.append("unfinished_attempt" if result is None else "unknown_estimated_cost")
        if result is not None and admission_fault(result):
            faults.append(admission_fault(result))
        if result is not None and result.execution.kind == "infrastructure_error":
            faults.append(result.execution.reason)
        if result is not None and any(getattr(result.usage, name) is None for name in TOKEN_FIELDS):
            faults.append("unknown_resource_measurement")
    return {"started": len(starts), "completed": len(results), "spent": estimated_usd_total(results),
            "reserved": reserved, "faults": sorted(set(faults))}


def _checkpoint_rows(item: ResearchIteration, evidence: _Evidence, count: int | None = None) -> list[tuple[_Campaign, AttemptStart, AttemptResult]]:
    """Read in frozen order. Arrival times and the order of filenames are not schedule positions."""
    rows = []
    gap = False
    for name in ("canary", "assessment"):
        campaign = evidence.campaign(item, name)
        starts = {start.key.trial[1:]: start for start in campaign.starts}
        results = {result.key: result for result in campaign.results}
        if len(starts) != len(campaign.starts):
            raise RecordIntegrityError("checkpoint contains a repeated attempt")
        for entry in campaign.spec.schedule:
            # A later start may still be unresolved. Accounting must see its reservation even then.
            if count is not None and len(rows) == count:
                return rows
            start = starts.get(entry)
            if start is not None and (start.key.ordinal or start.key not in results):
                raise RecordIntegrityError("checkpoint contains an unfinished or repeated attempt")
            if start is None:
                gap = True
            elif gap:
                raise RecordIntegrityError("checkpoint skips a scheduled trial")
            else:
                rows.append((campaign, start, results[start.key]))
    return rows


def _prefix_digest(item: ResearchIteration, evidence: _Evidence, rows: Sequence[tuple]) -> str:
    prepared = evidence.prepared(item)
    return sha256_text(canonical_json({
        "baseline": item.baseline, "candidate": item.candidate, "hypothesis": item.hypothesis,
        "verification": prepared["verification"],
        "campaigns": [evidence.campaign(item, name).spec.identity for name in ("canary", "assessment")],
        "attempts": [[record_dict(start), record_dict(result)] for _, start, result in rows]}))


def _verify_inherited(mark: ResearchCheckpoint, item: ResearchIteration, evidence: _Evidence) -> None:
    rows = _checkpoint_rows(item, evidence, mark.count)
    if (len(rows) != mark.count or item.candidate != mark.candidate or
            _prefix_digest(item, evidence, rows) != mark.evidence_sha256 or
            estimated_usd_total([result for _, _, result in rows]) != Decimal(mark.spent_usd)):
        raise RecordIntegrityError("inherited checkpoint evidence changed")


def _stream(directory: Path, result: AttemptResult) -> list[dict]:
    """The controller records two views. Refuse a missing event even if the other stream looks complete."""
    def events(name: str) -> list[dict]:
        data = harness._read_source(directory, name)
        if hashlib.sha256(data).hexdigest() != result.artifacts.get(name):
            raise RecordIntegrityError("checkpoint stream digest changed")
        return [decode_record_json(line) for line in data.splitlines() if line.strip()]

    raw = events("artifacts/stdout.bin")
    if (not raw or not all(type(event) is dict for event in raw) or
            canonical_json(raw) != canonical_json(events("events.jsonl")) or
            raw[-1].get("type") != "result" or sum(row.get("type") == "result" for row in raw) != 1):
        raise RecordIntegrityError("checkpoint provider streams disagree")
    return raw


def _weekly_refusal(result: AttemptResult, events: Sequence[dict]) -> int:
    """Claude Code 2.1.283 records a rejected request as a synthetic error followed by a zero-usage terminal."""
    def zero(usage: dict) -> bool:
        counters = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        if not all(type(usage.get(key)) is int and usage[key] == 0 for key in counters):
            return False
        for name in ("server_tool_use", "cache_creation", "output_tokens_details"):
            detail = usage.get(name)
            if detail is not None and (type(detail) is not dict or any(type(n) is not int or n for n in detail.values())):
                return False
        return usage.get("iterations") in (None, [])

    try:
        if [e["type"] for e in events] != ["system", "rate_limit_event", "assistant", "result"]:
            raise ValueError
        init, limit, error, final = events
        info, message = limit["rate_limit_info"], error["message"]
        window = info["unifiedWindows"]["seven_day"]
        reset = info["resetsAt"]
        if (not init.get("session_id") or any(e.get("session_id") != init["session_id"] for e in events) or
                result.backend != "claude_cli" or result.execution.kind != "infrastructure_error" or
                result.execution.reason != "receipt_integrity" or result.grade.kind != "not_run" or
                result.permission_fault is not None or result.observed_model is not None or result.evidence_complete or
                result.usage.estimated_usd != 0 or any(getattr(result.usage, key) != 0 for key in TOKEN_FIELDS) or
                init["subtype"] != "init" or init["apiKeySource"] != "none" or init["claude_code_version"] != "2.1.283" or
                info["status"] != "rejected" or info["rateLimitType"] != "seven_day" or
                info["isUsingOverage"] is not False or info["overageStatus"] != "rejected" or
                type(reset) is not int or reset <= 0 or window["resetsAt"] != reset or
                type(window["utilization"]) not in (int, float) or window["utilization"] != 1 or
                final.get("permission_denials") != [] or final.get("subtype") != "success" or
                error["error"] != "rate_limit" or message["model"] != "<synthetic>" or
                not message["content"] or any(part["type"] != "text" for part in message["content"]) or
                not zero(message["usage"]) or final["is_error"] is not True or final["terminal_reason"] != "api_error" or
                final["api_error_status"] != 429 or final["modelUsage"] != {} or not zero(final["usage"]) or
                type(final["total_cost_usd"]) not in (int, float) or final["total_cost_usd"] != 0 or
                type(final["duration_api_ms"]) is not int or final["duration_api_ms"] != 0):
            raise ValueError
        return reset
    except (ValueError, TypeError, AttributeError, KeyError):
        raise RecordIntegrityError("checkpoint lacks a proven zero-work weekly refusal") from None


def _check_observation(directory: Path, task: harness.BenchTask | None, member, result: AttemptResult, live: bool) -> None:
    if (admission_fault(result) or result.usage.estimated_usd is None or result.usage.completeness != "complete" or
            (result.execution.kind == "completed" and result.exit_code != 0) or
            any(getattr(result.usage, key) is None for key in TOKEN_FIELDS) or
            (live and not result.live_study_evidence)):
        raise RecordIntegrityError("checkpoint has an unresolved observation")
    if live:
        stream = _stream(directory, result)
        if (stream[0].get("apiKeySource") != "none" or stream[0].get("subtype") != "init" or
                not stream[0].get("session_id") or stream[0]["session_id"] != stream[-1].get("session_id") or
                stream[-1].get("permission_denials") != [] or
                any((event.get("rate_limit_info") or {}).get("status") == "rejected" for event in stream)):
            raise RecordIntegrityError("checkpoint observation has conflicting provider evidence")
    if result.execution.kind == "budget_exhausted" and result.live_study_evidence and result.key.task_id != "cli-canary":
        return
    if result.execution.kind != "completed" or result.grade.kind not in ("pass", "fail"):
        raise RecordIntegrityError("checkpoint observation is not a scored outcome")

    def artifact(name: str) -> bytes:
        data = harness._read_source(directory, name)
        if hashlib.sha256(data).hexdigest() != result.artifacts.get(name):
            raise RecordIntegrityError("checkpoint grading artifact changed")
        return data

    if result.key.task_id == "cli-canary":
        if result.grade.kind != "pass" or hashlib.sha256(artifact("artifacts/final/input.md")).hexdigest() != member.expected_sha256:
            raise RecordIntegrityError("checkpoint requires successful canaries")
        return
    if task is None:
        raise RecordIntegrityError("checkpoint task is missing")
    captured = harness.captured_references(task)
    expected = harness._read_source(directory.parents[2] / "expected", task.expected_output)
    if hashlib.sha256(expected).hexdigest() != member.expected_sha256:
        raise RecordIntegrityError("checkpoint expected artifact changed")
    grade = harness.grade_submission(task.scorer, artifact=task.expected_artifact,
        actual_file=artifact("artifacts/final/" + captured[0]) if captured else None,
        final_text=artifact("artifacts/final_submission.bin") if task.expected_artifact != "file_contents" else b"",
        expected=expected, expected_stdout=task.expected_stdout.encode() if task.expected_stdout is not None else None)
    if grade != result.grade:
        raise RecordIntegrityError("checkpoint grade does not replay")


def _inspect_prefix(root: Path) -> tuple[ResearchCheckpoint, ResearchSpec, ResearchIteration, _Evidence]:
    spec = load_research(root)
    grant = _audit_grant(root)
    grant.assert_scope(spec)
    if spec.harness_sha256 != harness.harness_source_identity() or spec.runtime_sha256 != runtime_identity(spec.config):
        raise RecordIntegrityError("checkpoint evaluator changed")
    items = _iterations(root, spec)
    if len(items) != 1 or _decision(root, items[0]) is not None:
        raise RecordIntegrityError("checkpoint requires one incomplete comparison")
    item = items[0]
    evidence = _Evidence(root, spec, items)
    if evidence.prepared(item) is None:
        raise RecordIntegrityError("checkpoint has no preparation")
    rows = _checkpoint_rows(item, evidence)
    account = _account(spec, items, evidence)
    if (not rows or account["reserved"] or len(rows) != account["started"] or len(rows) > grant.max_attempts or
            account["spent"] > Decimal(str(grant.max_usd))):
        raise RecordIntegrityError("checkpoint has an unresolved reservation or allocation")
    reset = None
    if account["faults"]:
        campaign, _, last = rows[-1]
        if account["faults"] != ["receipt_integrity"]:
            raise RecordIntegrityError("checkpoint has unresolved attempt faults")
        stream = _stream(campaign.directory / "attempts" / harness.campaign_attempt_name(last.key), last)
        reset = _weekly_refusal(last, stream)
        rows.pop()
    tasks = {t.id: t for t in harness._core_tasks(spec.config, spec.preparation_consent)}
    for campaign, start, result in rows:
        member = campaign.spec.members[campaign.spec.member_name(start.key.task_id, start.key.condition)]
        directory = campaign.directory / "attempts" / harness.campaign_attempt_name(start.key)
        _check_observation(directory, tasks.get(start.key.task_id), member, result, spec.live)
    cost = estimated_usd_total([result for _, _, result in rows])
    if cost != account["spent"]:
        raise RecordIntegrityError("checkpoint spend disagrees with verified trials")
    if spec.live:
        _replay_preflight(root, spec, grant)
        for name in ("canary", "assessment"):
            child = evidence.campaign(item, name)
            if child.started:
                prior = evidence.campaign(item, "canary") if name == "assessment" else None
                issued, prerequisite = harness.load_authorization_evidence(child.directory, child.spec)
                if (issued != _child_grant(child.spec, _configs(spec, item)[name], grant, prior.spec if prior else None)
                        or prerequisite != (prior.directory if prior else None)):
                    raise RecordIntegrityError("checkpoint campaign authorization changed")
    mark = ResearchCheckpoint(root.name, spec.identity, item.candidate, len(rows), str(cost),
                              _prefix_digest(item, evidence, rows), reset)
    return mark, spec, item, evidence


def inspect_checkpoint(root: Path) -> ResearchCheckpoint:
    """Reconstruct the usable prefix. Closure, reset, ownership and new authority belong to admission."""
    with _locked(root) as locked:
        return _inspect_prefix(locked)[0]


def _check_source(spec: ResearchSpec, previous: ResearchSpec) -> None:
    # Only the authorization, output location and research controller may change. The evaluator stays pinned.
    relocated = replace(previous, config=replace(previous.config, output_root=spec.config.output_root,
                        pin_root=spec.config.pin_root), preparation_consent=replace(previous.preparation_consent,
                        approval_quote=spec.preparation_consent.approval_quote,
                        output_roots=spec.preparation_consent.output_roots), controller_sha256=spec.controller_sha256,
                        controller_source_commit=spec.controller_source_commit, checkpoint=spec.checkpoint)
    if relocated.identity != spec.identity or previous.identity != spec.checkpoint.research_id:
        raise RecordIntegrityError("checkpoint comparison changed")


def _prepare_checkpoint(root: Path, spec: ResearchSpec, item: ResearchIteration, grant: ResearchGrant) -> None:
    """Copy only verified evidence into a fresh private root. Leave all parent bytes and permissions alone."""
    mark = spec.checkpoint
    directory = _iteration_root(root, item)
    with _locked(root.parent / mark.source) as source:
        current, previous, prior, evidence = _inspect_prefix(source)
        _check_source(spec, previous)
        if (mark != current or item.candidate != prior.candidate or item.hypothesis != prior.hypothesis or
                scope_fault(spec, item.candidate) is not None):
            raise RecordIntegrityError("checkpoint source or proposal changed")
        _publish(directory, "preparing.json", {"iteration_id": item.identity})
        prepared = evidence.prepared(prior)
        configs = _configs(spec, item)
        pins = {}
        for role, raw in prepared["pins"].items():
            pin = _pin(raw)
            dest = Path(configs["assessment"].pin_root) / role
            old = Path(previous.config.pin_root) / f"{prior.number:04d}" / role
            harness._assert_no_symlinks(dest)
            for name in ("md", "build.json", "schema.json"):
                harness._write_private(dest / name, harness._read_source(old, name))
            (dest / "md").chmod(0o700)
            pins[role] = replace(pin, executable=str(dest / "md"), schema_path=str(dest / "schema.json"))
            _publish(dest, "pin.json", pins[role])
        for name in ("product-check.json", "product-check.stdout", "product-check.stderr"):
            harness._write_private(directory / name, harness._read_source(_iteration_root(source, prior), name))
        campaigns = {}
        rows = _checkpoint_rows(prior, evidence, mark.count)
        staged = []
        for name, config in configs.items():
            child = evidence.campaign(prior, name)
            fresh = harness.configured_campaign(config, prepare_only=True, preparation_consent=_consent(spec, config))
            if child.spec.identity != fresh["identity"]:
                raise RecordIntegrityError("checkpoint schedule or member changed")
            campaigns[name] = fresh["spec"]
            selected = [(start, result) for campaign, start, result in rows if campaign is child]
            if not selected:
                continue
            # An interruption while copying evidence must not expose a partially assembled campaign to accounting.
            dest = Path(config.output_root) / "incoming"
            harness._assert_no_symlinks(dest)
            dest.mkdir(mode=0o700, exist_ok=False)
            staged.append(dest)
            _publish(dest, "campaign.json", fresh["spec"])
            _publish(dest, "schedule.json", {"experiment_id": child.spec.identity, "schedule": child.spec.schedule})
            if spec.live:
                prior_campaign = evidence.campaign(prior, "canary") if name == "assessment" else None
                issued = _child_grant(child.spec, config, grant, prior_campaign.spec if prior_campaign else None)
                _publish(dest, "authorization-evidence.json", {"grant": issued, "grant_id": issued.identity,
                    "prerequisite_bundle": str(directory / "canary/campaign") if prior_campaign else None})
            for start, result in selected:
                path = Path("attempts") / harness.campaign_attempt_name(start.key)
                for file in ("started.json", "experiment.json", "artifact_manifest.json", *result.artifacts, "result.json"):
                    harness._assert_no_symlinks(dest / path / file)
                    harness._write_private(dest / path / file, harness._read_source(child.directory / path, file))
        for path in staged:
            final = path.with_name("campaign")
            harness._assert_no_symlinks(final)
            if final.exists():
                raise RecordIntegrityError("checkpoint destination occupied")
            path.rename(final)
            harness._fsync_directory(final.parent)
        _publish(directory, "prepared.json", {"iteration_id": item.identity, "pins": pins, "campaigns": campaigns,
                                             "verification": prepared["verification"]})


def _measure(result: AttemptResult, directory: Path) -> tuple[int, int, Decimal]:
    if result.usage.estimated_usd is None or any(getattr(result.usage, name) is None for name in TOKEN_FIELDS):
        raise RecordIntegrityError("unknown research resource measurement")
    decoder = harness.ClaudeStreamDecoder(backend=result.backend, requested_model=result.requested_model)
    decoder.feed(harness._read_source(directory, "events.jsonl"))
    parsed = decoder.finish(require_receipt=False)
    if parsed.integrity_fault or parsed.permission_fault:
        raise RecordIntegrityError("invalid research tool evidence")
    return (sum(getattr(result.usage, name) for name in TOKEN_FIELDS),
            sum(isinstance(event, ToolCall) and event.tool_name == "Bash" for event in parsed.events),
            Decimal(str(result.usage.estimated_usd)))


@dataclass(frozen=True)
class _Assessed:
    """The scientific result of one iteration's assessment campaign, derived only from its receipts.

    `verdict` is None while the schedule is incomplete. `digest` (of the checked evidence), `detail` and `measurements` (the
    JSON-safe records a report carries beside the decision) exist only for a complete schedule.
    """
    verdict: str | None
    reason: str
    digest: str | None = None
    detail: dict[str, object] | None = None
    measurements: dict[str, str | None] | None = None


# An explicit context, so no ambient decimal setting can change the digits of a saved report.
_DECIMALS = decimal.Context(prec=28)


def _plain(value: Decimal) -> str:
    """A decimal string that is never scientific and has no negative zero."""
    return "0" if value == 0 else format(value.normalize(_DECIMALS), "f")


def _decimal_text(value: int | float | Fraction) -> str:
    """A number as a decimal string of at most 28 significant digits: a float as its shortest round-trip digits, a fraction as
    its quotient."""
    if isinstance(value, Fraction):
        return _plain(_DECIMALS.divide(Decimal(value.numerator), Decimal(value.denominator)))
    return _plain(Decimal(repr(value) if isinstance(value, float) else value))


def _quantity_pairs(experiment: str, tasks: Sequence[str], rows: Sequence[dict[str, object]], index: int) -> dict[str, list[stats.Pair]]:
    """The rows paired by the rule's own pairing, carrying one measured resource (tokens or Bash calls) as the quantity."""
    return stats.pair_observations([stats.Observation(experiment, row["task"], row["repetition"], row["role"],
                                                      cost=float(row["resources"][index])) for row in rows], tasks)


def _measurements(experiment: str, tasks: Sequence[str], rows: Sequence[dict[str, object]],
                  by_task: dict[str, list[stats.Pair]]) -> dict[str, str | None]:
    """The report's measurements, keyed as MEASUREMENT_KEYS: candidate minus baseline equal-task means of the run's own tasks,
    the success and cost ones from the pairs the rule used. A percent is relative to the baseline's equal-task mean and is
    undefined (None) when that mean is zero."""
    measurements = {"success_difference:points": _decimal_text(stats.equal_task_mean_difference(by_task, "success") * 100)}
    pairs = {"cost_difference": by_task, "token_difference": _quantity_pairs(experiment, tasks, rows, 0),
             "bash_call_difference": _quantity_pairs(experiment, tasks, rows, 1)}
    for name, unit in RESOURCES.items():
        difference = stats.equal_task_mean_difference(pairs[name], "cost")
        baseline = stats.equal_task_mean({task: statistics.mean(float(pair.baseline.cost) for pair in found)
                                          for task, found in pairs[name].items()})
        measurements[f"{name}:{unit}"] = _decimal_text(difference)
        measurements[f"{name}:percent"] = _decimal_text(difference * 100 / baseline) if baseline else None
    return {key: measurements[key] for key in MEASUREMENT_KEYS}


def _arm_totals(rows: Sequence[dict[str, object]], elapsed: dict[tuple[str, str, int], float | None]) -> dict[str, object]:
    """Per-arm totals. Cost per success is undefined (None) for an arm with no success, never zero or infinite."""
    totals = {}
    for role in DEVELOPMENT_CONDITIONS:
        mine = [row for row in rows if row["role"] == role]
        successes = sum(int(row["success"]) for row in mine)
        cost = sum((row["resources"][2] for row in mine), Decimal(0))
        times = [elapsed[(row["task"], role, row["repetition"])] for row in mine]
        totals[role] = {"attempts": len(mine), "successes": successes, "total_tokens": sum(row["resources"][0] for row in mine),
                        "bash_calls": sum(row["resources"][1] for row in mine), "cost_usd": _plain(cost),
                        "cost_per_success_usd": _plain(cost / successes) if successes else None,
                        "elapsed_seconds": None if any(value is None for value in times) else sum(times)}
    return totals


def _task_resources(outcomes: list[dict[str, object]], rows: Sequence[dict[str, object]],
                    elapsed: dict[tuple[str, str, int], float | None]) -> list[dict[str, object]]:
    """Each task's outcome row with the mean tokens, Bash calls and elapsed seconds of each arm. An unknown elapsed time
    leaves that arm's mean undefined (None)."""
    for outcome in outcomes:
        for role in DEVELOPMENT_CONDITIONS:
            mine = [row for row in rows if row["task"] == outcome["task"] and row["role"] == role]
            times = [elapsed[(row["task"], role, row["repetition"])] for row in mine]
            outcome[f"{role}_mean_tokens"] = _decimal_text(Fraction(sum(row["resources"][0] for row in mine), len(mine)))
            outcome[f"{role}_mean_bash_calls"] = _decimal_text(Fraction(sum(row["resources"][1] for row in mine), len(mine)))
            outcome[f"{role}_mean_elapsed_seconds"] = (None if any(value is None for value in times)
                                                       else _decimal_text(sum((Fraction(value) for value in times), Fraction(0)) / len(mine)))
    return outcomes


# What a report says about a nominee and about the guarantee, in the words the evidence supports. A report prints them as they are.
SELECTION_BIAS_STATEMENT = ("Its observed effect is subject to selection bias; the amount and sign of bias in an individual "
                            "estimate are unknown.")
SCOPE_STATEMENT = ("Development results concern this fixed 24-task panel and pinned evaluation model. A nominee is selected "
                   "development evidence, not independently validated general improvement. " + SELECTION_BIAS_STATEMENT)
GUARANTEE_STATEMENT = (
    "For a frozen candidate on fresh, complete, independent paired repetitions, the specified endpoint tests are uniformly "
    "level .005 for the fixed-panel mean targets under their stated support assumptions. Requiring both endpoints gives a "
    "conditional false-nomination probability at most .005 for a proposal that fails at least one route requirement, without "
    "endpoint independence. Across at most ten proposals, a union bound gives at most .05 if these conditional assumptions hold "
    "at every slot. Adaptively choosing candidates from prior feedback does not remove the need for that conditional validity. "
    "Neither this statement nor a simulator proves independence, cost support or unseen-task generalization. Missing support "
    "prevents a valid cost gate.")


def _limitations(route: str, margin: Fraction, task_count: int, supported: bool) -> list[str]:
    """What a report must say beside a verdict. One task is 1 / task_count of the mean; `margin` is the route's. The joint
    bound and the capped-cost reading are claimed only when the cost target was `supported`, so both endpoints had one."""
    one = 100 / task_count
    points = float(margin * 100)
    accepts = (f"The {route} route accepts a mean success loss of up to {points:g} points, which is as much as "
               f"{points / one:.1f} completely broken tasks" if route == "resource" else
               f"The {route} route nominates only a success gain, and rejects a mean success loss beyond {points:g} points")
    lines = [SCOPE_STATEMENT, GUARANTEE_STATEMENT if supported else stats.EXPLORATORY,
             f"The success difference is an equal-task mean: each of the {task_count} tasks weighs 1/{task_count}, so fully "
             f"breaking one task costs {one:.3f} points. {accepts}; it protects no single task, and per-task outcomes are listed."]
    if supported:
        lines.append("The cost tests read a capped development utility: each attempt scored at most the cap. They certify no saving "
                     "in raw dollars. Raw means, maxima, cap exceedances and total spend are reported beside them, and every raw "
                     "dollar is charged.")
    return lines + ["The tasks are hand-selected development tasks, not a random sample, and the proposer saw feedback on them.",
                    "A nomination permits independent validation only and adopts nothing. Inconclusive is not equality, and "
                    "failure to detect a loss is not preserved correctness."]


def _cost_report(rows: Sequence[dict[str, object]], support: stats.CostSupport) -> dict[str, object]:
    """Raw dollars beside the capped score the cost tests read: per arm the raw and the capped mean cost, the largest raw cost
    and the number of attempts above the cap. Nothing is capped in the totals, the grant limits or the accounting."""
    arms = {}
    for role in DEVELOPMENT_CONDITIONS:
        costs = [Fraction(row["resources"][2]) for row in rows if row["role"] == role]
        arms[role] = {"attempts": len(costs), "mean_cost_usd": _decimal_text(sum(costs, Fraction(0)) / len(costs)),
                      "capped_mean_cost_usd": _decimal_text(sum((min(cost, support.cap) for cost in costs), Fraction(0)) / len(costs)),
                      "max_cost_usd": _decimal_text(max(costs)), "cap_exceedances": sum(cost > support.cap for cost in costs)}
    return {"metric": support.metric, "cap_usd": _decimal_text(support.cap), "provenance": support.provenance, "arms": arms}


def _assess(root: Path, spec: ResearchSpec, item: ResearchIteration, evidence: _Evidence) -> _Assessed:
    """Apply the frozen rule to the checked receipts of a complete schedule; an incomplete one has no label and a missing or
    unknown measurement is never a failure."""
    canary, child = evidence.campaign(item, "canary"), evidence.campaign(item, "assessment")
    if canary.faults or len(canary.starts) != len(canary.spec.schedule) or any(not view.workflow_success for view in canary.views()):
        raise RecordIntegrityError("assessment requires complete successful canaries")
    if child.faults:
        raise RecordIntegrityError("assessment evidence fault: " + child.faults[0])
    by_key = {result.key: result for result in child.results}
    directory = Path(_configs(spec, item)["assessment"].output_root) / "campaign/attempts"
    finished, incomplete = [], False
    for view in child.views():
        if view.disposition.kind == "pending":
            incomplete = True
            continue
        if view.disposition.kind not in ("succeeded", "task_failed", "operational_failed"):
            raise RecordIntegrityError("unresolved assessment outcome")
        result = by_key[view.disposition.selected]
        if view.disposition.kind == "operational_failed" and result.execution.kind != "budget_exhausted":
            raise RecordIntegrityError("unresolved operational failure cannot be scored as a task failure")
        if admission_fault(result):
            raise RecordIntegrityError("assessment admission fault")
        finished.append((view, result))
    if incomplete:
        return _Assessed(None, AWAITING_SCHEDULE)
    digest = sha256_text(canonical_json({
        "prepared_sha256": sha256_file(_iteration_root(root, item) / "prepared.json"),
        "canary_id": canary.spec.identity, "canary_starts": [record_dict(start) for start in canary.starts],
        "canary_results": [record_dict(result) for result in canary.results], "campaign_id": child.spec.identity,
        "starts": [record_dict(start) for start in child.starts], "results": [record_dict(result) for result in child.results]}))
    rows, elapsed = [], {}
    for view, result in finished:
        rows.append({"task": result.key.task_id, "role": result.key.condition, "repetition": result.key.repetition,
                     "success": view.workflow_success, "resources": _measure(result, directory / harness.campaign_attempt_name(result.key))})
        elapsed[(result.key.task_id, result.key.condition, result.key.repetition)] = result.usage.elapsed_seconds
    return _score(spec.route, spec.config.task_ids, child.spec.identity, rows, elapsed, digest)


def policy_margin_and_tolerance(route: str) -> tuple[Fraction, Fraction]:
    """The success margin of a route and the cost tolerance the policy declares, as exact fractions."""
    return Fraction(POLICY["success_margin_points"][route], 100), Fraction(*POLICY["cost_tolerance"])


def policy_cost_support() -> stats.CostSupport:
    """The cost support the policy declares, its cap an exact fraction."""
    support = POLICY["cost_support"]
    return stats.CostSupport(support["metric"], Fraction(*support["cap_usd"]), support["provenance"])


def _score(route: str, tasks: Sequence[str], experiment: str, rows: Sequence[dict[str, object]],
           elapsed: dict[tuple[str, str, int], float | None], digest: str) -> _Assessed:
    """The label, its limitations, the per-task outcomes, diagnostics and measurements of a complete set of checked rows. The
    label comes from `stats.decide` alone; the diagnostics are computed beside it and nothing reads them back."""
    by_task = stats.pair_observations(
        [stats.Observation(experiment, row["task"], row["repetition"], row["role"], cost=float(row["resources"][2]),
                           success=row["success"]) for row in rows], tasks)
    margin, tolerance = policy_margin_and_tolerance(route)
    support = policy_cost_support()
    decision = stats.decide(by_task, route=route, tasks=tasks, repetitions=POLICY["repetitions"], margin=margin,
                            tolerance=tolerance, cost_support=support)
    detail = {"route": route, "verdict": decision.label, "reason": decision.reason,
              "decision": decision.as_dict(), "limitations": _limitations(route, margin, len(tasks), decision.supported),
              "per_task": _task_resources(stats.task_outcomes(by_task), rows, elapsed), "arms": _arm_totals(rows, elapsed),
              "cost_report": _cost_report(rows, support),
              "diagnostics": stats.diagnostics(by_task, blocks=POLICY["time_blocks"])}
    if decision.label == "nominated":
        detail["effect_label"] = SELECTION_BIAS_STATEMENT
    return _Assessed(decision.label, decision.reason, digest, detail, _measurements(experiment, tasks, rows, by_task))


def _check_decisions(root: Path, spec: ResearchSpec, items: Sequence[ResearchIteration],
                     evidence: _Evidence) -> dict[int, _Assessed]:
    """Replay every saved decision from its receipts. Returns the assessment of each decision that has one, by number."""
    assessed = {}
    for item in items:
        decision = _decision(root, item)
        if decision is None:
            continue
        directory = _iteration_root(root, item)
        if (directory / "precheck.json").exists():
            evidence_record = read_record(directory, "precheck.json")
            if decision.reason == PROTECTED_PATH_CHANGED:
                expected = {"iteration_id":item.identity,"reason":scope_fault(spec,item.candidate)}
            elif decision.reason == UNCHANGED_PRODUCER:
                config = _configs(spec,item)["assessment"]
                pins = harness.load_condition_pins(Path(config.pin_root),conditions=DEVELOPMENT_CONDITIONS,
                                                  producer_commits=config.producer_commits)
                signatures = [(pin.binary_sha256,pin.schema_sha256,
                    sha256_text(tool_reference(pin,guidance=ToolGuidance.REFERENCE,producer_commits=config.producer_commits)))
                    for pin in pins.values()]
                if signatures[0] != signatures[1]:
                    raise RecordIntegrityError("unchanged-producer decision does not replay")
                expected = {"iteration_id":item.identity,"reason":decision.reason,"signatures":signatures}
            elif decision.reason == PRODUCT_TESTS_FAILED:
                config = _configs(spec, item)["assessment"]
                pins = harness.load_condition_pins(Path(config.pin_root), conditions=DEVELOPMENT_CONDITIONS,
                                                  producer_commits=config.producer_commits)
                expected = {"iteration_id": item.identity, "reason": decision.reason,
                    "pins": {name: record_dict(pin) for name, pin in pins.items()},
                    "verification": _product_verification(directory, spec, exit_code=101)}
            else:
                raise RecordIntegrityError("unknown demonstrated precheck rejection")
            if (type(evidence_record) is not dict or evidence_record.get("iteration_id") != item.identity or
                    evidence_record.get("reason") != decision.reason or decision.verdict != "rejected" or
                    canonical_json(evidence_record) != canonical_json(expected) or
                    decision.evidence_sha256 != sha256_text(canonical_json(evidence_record))):
                raise RecordIntegrityError("precheck decision evidence mismatch")
        else:
            found = _assess(root, spec, item, evidence)
            if (decision.verdict, decision.reason, decision.evidence_sha256) != (found.verdict, found.reason, found.digest):
                raise RecordIntegrityError("research decision does not independently replay")
            assessed[item.number] = found
    return assessed


def _child_grant(spec: CampaignSpec, config: CampaignConfig, parent: ResearchGrant,
                 prerequisite: CampaignSpec | None) -> LiveRunGrant:
    if len(spec.schedule)>parent.max_attempts or config.campaign_usd>parent.max_usd:
        raise RecordIntegrityError("child grant exceeds supplied research authority")
    return LiveRunGrant(spec.identity, config.model, config.effort, config.thinking_policy, config.phase,
        config.task_ids, DEVELOPMENT_CONDITIONS, tuple(range(config.repetitions)), config.timeout_seconds,
        config.max_turns, config.attempt_usd, config.campaign_usd, len(spec.schedule), False,
        prerequisite.identity if prerequisite else None)


def _warmup_fault_count(root: Path, item: ResearchIteration, started: int) -> int:
    directory = _iteration_root(root, item) / "warmup-faults" / str(started)
    harness._assert_no_symlinks(directory)
    if not directory.exists():
        return 0
    names = {path.name for path in directory.iterdir()}
    count = len(names)
    if count > MAX_CONSECUTIVE_WARMUP_FAULTS or names != {f"{number}.json" for number in range(1, count + 1)}:
        raise RecordIntegrityError("incoherent warm-up fault sequence")
    for number in range(1, count + 1):
        expected = {"iteration_id": item.identity, "started_attempts": started, "ordinal": number}
        if canonical_json(read_record(directory, f"{number}.json")) != canonical_json(expected):
            raise RecordIntegrityError("warm-up fault does not match pending dispatch")
    return count


def _record_warmup_fault(root: Path, item: ResearchIteration, started: int) -> int:
    count = _warmup_fault_count(root, item, started)
    if count >= MAX_CONSECUTIVE_WARMUP_FAULTS:
        raise RecordIntegrityError("warm-up fault limit already reached")
    _publish(_iteration_root(root, item) / "warmup-faults" / str(started), f"{count + 1}.json",
        {"iteration_id": item.identity, "started_attempts": started, "ordinal": count + 1})
    return count + 1


def advance_research(root: Path, *, grant: ResearchGrant | None, stop_after: int | None = None,
                     goal_reading: object = None) -> dict[str, object]:
    try:
        return _advance_research(root, grant=grant, stop_after=stop_after, goal_reading=goal_reading)
    except ControllerStepTimeout as error:
        return {"research_id": getattr(error, "research_id", None), "state": "held", "exit_code": 1,
                "hold": "controller_step_timeout", "failed_phase": error.phase, "usage_known": False,
                "next_action": "inspect the hold; do not retry unfinished attempts"}


def _advance_research(root: Path, *, grant: ResearchGrant | None, stop_after: int | None = None,
                     goal_reading: object = None) -> dict[str, object]:
    if stop_after is not None:
        require_index(stop_after, "stop_after")
    with _locked(root) as root:
        spec = load_research(root)
        grant = _authority(root, spec, grant)
        previous = _last_step(root, spec)
        if previous and previous["hold"] not in (None, "operator_stop"):
            _current(spec)
            items = _iterations(root, spec)
            evidence = _Evidence(root, spec, items)
            return _status(root, spec, grant, items, evidence, saved=previous,
                           assessed=_check_decisions(root, spec, items, evidence))
        with _controller_step(root, spec) as step:
            # While this step runs it hides the earlier ones from `_last_step`, so its status calls carry no saved step.
            _current(spec)
            items = _iterations(root, spec)
            evidence = _Evidence(root, spec, items)
            checked = _check_decisions(root, spec, items, evidence)
            existing_faults = _account(spec, items, evidence)["faults"]
            if existing_faults:
                if previous:
                    step.phase = previous["phase"]
                return _status(root, spec, grant, items, evidence, existing_faults[0], saved=None, assessed=checked)
            if not items:
                return _status(root, spec, grant, items, evidence, saved=None)
            item = items[-1]
            if _decision(root, item) is not None:
                return _status(root, spec, grant, items, evidence, saved=None, assessed=checked)
            launched = 0
            dispatch_started = None
            try:
                _require_preflight(root, spec, grant, goal_reading)
                if evidence.prepared(item) is None:
                    step.phase = "preparation"
                    _prepare(root, spec, item, grant)
                    evidence.load(item)
                    if _decision(root, item) is not None:
                        return _status(root, spec, grant, items, evidence, saved=None)
                while True:
                    step.phase = "validation"
                    _current(spec)
                    account = _account(spec, items, evidence)
                    if account["faults"]:
                        return _status(root, spec, grant, items, evidence, account["faults"][0], saved=None)
                    if _warmup_fault_count(root, item, account["started"]) >= MAX_CONSECUTIVE_WARMUP_FAULTS:
                        return _status(root, spec, grant, items, evidence, "native_launcher_warmup_limit", saved=None)
                    if account["spent"] > Decimal(str(grant.max_usd)) or account["started"] > grant.max_attempts:
                        return _status(root, spec, grant, items, evidence, "research_allocation_exceeded", saved=None)
                    canary = evidence.campaign(item, "canary")
                    canary_done = len(canary.results) == len(canary.spec.schedule)
                    if canary_done:
                        if any(not view.workflow_success for view in canary.views()):
                            return _status(root, spec, grant, items, evidence, "canary_failed", saved=None)
                        assessed = _assess(root, spec, item, evidence)
                        if assessed.verdict is not None:
                            if not report_campaign((Path(_configs(spec,item)["assessment"].output_root)/"campaign",))["complete"]:
                                raise RecordIntegrityError("a scientific label requires complete independent campaign replay")
                            _publish(_iteration_root(root,item), "decision.json", ResearchDecision(item.identity,
                                item.baseline, item.candidate, assessed.verdict, assessed.reason, assessed.digest))
                            return _status(root, spec, grant, items, evidence, saved=None, assessed={item.number: assessed})
                    if stop_after is not None and launched >= stop_after:
                        return _status(root, spec, grant, items, evidence, "operator_stop", saved=None)
                    if account["started"] >= grant.max_attempts:
                        return _status(root, spec, grant, items, evidence, "attempt_allowance_exhausted", saved=None)
                    if account["spent"] + account["reserved"] + Decimal(str(spec.config.attempt_usd)) > Decimal(str(grant.max_usd)):
                        return _status(root, spec, grant, items, evidence, "usage_allowance_exhausted", saved=None)
                    name = "assessment" if canary_done else "canary"
                    step.phase = name
                    config = _configs(spec, item)[name]
                    child_grant = _child_grant(evidence.campaign(item, name).spec, config, grant,
                                               canary.spec if canary_done else None) if spec.live else None
                    _require_preflight(root, spec, grant, goal_reading)
                    dispatch_started = account["started"]
                    summary = harness.configured_campaign(config, stop_after=1, preparation_consent=_consent(spec,config),
                        live_grant=child_grant,
                        prerequisite_bundle=Path(_configs(spec,item)["canary"].output_root)/"campaign" if spec.live and canary_done else None)
                    dispatch_started = None
                    evidence.refresh(item, name)
                    after = _account(spec, items, evidence)
                    if summary.get("admission_hold") not in (None, "operator_stop"):
                        return _status(root, spec, grant, items, evidence, summary["admission_hold"], saved=None)
                    if after["started"] != account["started"] + 1:
                        return _status(root, spec, grant, items, evidence, "child_did_not_start_exactly_one_attempt", saved=None)
                    launched += 1
            except (RecordIntegrityError, OSError, ValueError, subprocess.SubprocessError) as error:
                # An unresolved build/inspection fault is not evidence against an idea.
                step.reason_code = _failure_reason(error)
                step.timings = _failure_timings(error)
                if getattr(error, "cleanup_fault", None) == "step_cleanup_unverified":
                    step.cleanup_fault = error.cleanup_fault
                try:
                    hold = "preparation_or_evidence_fault"
                    # What the fault left on disk is read afresh; the evidence held so far may be a step behind it.
                    evidence = _Evidence(root, spec, items)
                    if isinstance(error, NativeWarmupError) and dispatch_started is not None:
                        after = _account(spec, items, evidence)
                        if not after["faults"] and after["started"] == dispatch_started:
                            count = _record_warmup_fault(root, item, dispatch_started)
                            hold = ("native_launcher_warmup_fault" if count < MAX_CONSECUTIVE_WARMUP_FAULTS
                                    else "native_launcher_warmup_limit")
                    held = _status(root, spec, grant, items, evidence, hold, saved=None)
                except (RecordIntegrityError, OSError, ValueError):
                    step.hold = "preparation_or_evidence_fault"
                    held = {"research_id": spec.identity, "state": "held", "exit_code": 1,
                            "hold": "preparation_or_evidence_fault", "usage_known": False,
                            "next_action": "inspect evidence; no new attempts are authorized"}
                held["error"] = step.reason_code
                held["failed_phase"] = step.phase
                return held


def _status(root: Path, spec: ResearchSpec, grant: ResearchGrant, items: Sequence[ResearchIteration], evidence: _Evidence,
            hold: str | None = None, *, saved: dict[str, object] | None,
            assessed: dict[int, _Assessed] | None = None) -> dict[str, object]:
    """The report of a root. `saved` is the last finished controller step, read once by the caller (None while a step is
    running, because that step hides the earlier ones). `assessed` holds the scoring already done in this call, so the
    report never scores a second time."""
    active = _active_step.get()
    owned = active if active is not None and active.root == root else None
    account = _account(spec, items, evidence)
    decisions = [_decision(root, item) for item in items]
    finished = len(items) == grant.max_iterations and all(decisions)
    warmup_faults = (_warmup_fault_count(root, items[-1], account["started"])
                     if items and decisions[-1] is None else 0)
    hold = hold or (account["faults"][0] if account["faults"] else None) or (saved["hold"] if saved else None)
    if not hold and warmup_faults >= MAX_CONSECUTIVE_WARMUP_FAULTS:
        hold = "native_launcher_warmup_limit"
    if account["spent"] > Decimal(str(grant.max_usd)):
        hold = "usage_allocation_exceeded"
    if spec.live and not (root / "preflight.json").is_file():
        hold = hold or "preflight_required"
    if owned is not None:
        owned.hold = _hold_code(hold) if hold is not None else None
        hold = owned.hold
    phase = owned.phase if owned else saved["phase"] if saved else None
    reason = owned.reason_code if owned else saved["reason_code"] if saved else None
    timings = owned.timings if owned else saved["timings"] if saved else None
    cleanup_fault = owned.cleanup_fault if owned else saved["cleanup_fault"] if saved else None
    durable_fault = bool((owned or saved) and hold not in (None, "operator_stop"))
    found = None
    if decisions and decisions[-1] is not None and not (_iteration_root(root, items[-1]) / "precheck.json").exists():
        found = (assessed or {}).get(items[-1].number) or _assess(root, spec, items[-1], evidence)
    progress = {}
    if spec.checkpoint and items and evidence.prepared(items[0]) is not None:
        progress["checkpoint"] = spec.checkpoint.progress(account["started"], account["spent"])
    return {**progress, "research_id": spec.identity, "state": "held" if hold else "finished" if finished else "ready",
        "exit_code": 1 if hold else 0, "hold": hold, "baseline": spec.initial_baseline,
        **({"failed_phase": phase} if durable_fault else {}),
        **({"error": reason} if reason is not None else {}),
        **({"timeout_timings": timings} if timings is not None else {}),
        **({"cleanup_fault": cleanup_fault} if cleanup_fault is not None else {}),
        "candidate": items[-1].candidate if items and decisions[-1] is None else None,
        "task_ids": list(TASKS), "iterations": len(items), "max_iterations": grant.max_iterations,
        "started_attempts": account["started"], "completed_attempts": account["completed"], "max_attempts": grant.max_attempts,
        "consecutive_warmup_faults": warmup_faults,
        **({"usage_known": False} if "missing_attempt_start" in account["faults"] else {}),
        "spent_api_equivalent_usd": str(account["spent"]), "reserved_api_equivalent_usd": str(account["reserved"]),
        "allocation_api_equivalent_usd": str(grant.max_usd),
        "decisions": [record_dict(decision) for decision in decisions if decision is not None],
        **({"assessment": found.detail, "measurements": found.measurements} if found is not None and found.detail is not None else {}),
        "next_action": "inspect the hold; do not retry unfinished attempts" if durable_fault else
                       "complete zero-trial native preflight with the supplied grant" if hold == "preflight_required" else
                       "inspect the hold; do not retry unfinished attempts" if hold else "write readiness report" if finished else
                       "advance the registered proposal with the supplied grant" if items and decisions[-1] is None else
                       "register the next scoped hypothesis with the supplied grant",
        "saved_authorization_is_launch_authority": False, "fresh_validation": False}


def report_research(root: Path) -> dict[str, object]:
    with _locked(root) as root:
        return _report_locked(root)


def _report_locked(root: Path) -> dict[str, object]:
    spec = load_research(root)
    _current(spec)
    grant = _audit_grant(root)
    grant.assert_scope(spec)
    if (root / "preflight.json").exists():
        _replay_preflight(root, spec, grant)
    items = _iterations(root, spec)
    evidence = _Evidence(root, spec, items)
    return _status(root, spec, grant, items, evidence, saved=_last_step(root, spec),
                   assessed=_check_decisions(root, spec, items, evidence))


def complete_trace_size(path: Path) -> int:
    """Bound a growing rollout at its last complete record; keep frozen reads strict."""
    with path.open("rb") as stream:
        stop = os.fstat(stream.fileno()).st_size
        while stop:
            start = max(0, stop - 1024 * 1024)
            stream.seek(start)
            block = stream.read(stop - start)
            if len(block) != stop - start:
                raise RecordIntegrityError("native trace was truncated during capture")
            newline = block.rfind(b"\n")
            if newline >= 0:
                return start + newline + 1
            stop = start
    return 0


def _native_records(path: Path, start: int, stop: int) -> Iterator[tuple[dict[str, object], bytes]]:
    """Read a fixed byte window without copying private transcript text to errors."""
    with path.open("rb") as stream:
        stream.seek(start)
        while stream.tell() < stop:
            line = stream.readline(stop - stream.tell())
            if not line.endswith(b"\n"):
                raise RecordIntegrityError("incomplete native trace record")
            try:
                record = decode_record_json(line)
            except (ValueError, UnicodeError):
                raise RecordIntegrityError("invalid native trace JSON") from None
            if type(record) is not dict or type(record.get("payload")) is not dict:
                raise RecordIntegrityError("invalid native trace envelope")
            yield record, line


def _trace_prefix_digest(path: Path, size: int) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        remaining = size
        while remaining:
            block = stream.read(min(1024 * 1024, remaining))
            if not block:
                raise RecordIntegrityError("native trace prefix was truncated")
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def native_goal(goal: object, research_id: str) -> tuple[str, int, str]:
    if (type(goal) is not dict or goal.get("status") != "active" or
            type(goal.get("objective")) is not str or research_id not in goal["objective"]):
        raise RecordIntegrityError("native Goal is not active for this research identity")
    if any(character in goal["objective"] for character in "&<>"):
        raise RecordIntegrityError("native Goal objective must not contain &, < or >")
    require_text(goal.get("threadId"), "native Goal thread")
    require_index(goal.get("createdAt"), "native Goal creation")
    return goal["threadId"], goal["createdAt"], sha256_text(goal["objective"])


def _native_boundary_context(trace: Path, size: int, research_id: str, goal_reading: object) -> dict[str, object]:
    # Codex 0.160.0 may persist turns without persisting Goal update events.
    # The caller supplies the separate Goal API response, not a rollout guess.
    if type(goal_reading) is not dict:
        raise RecordIntegrityError("native boundary requires a Goal API reading")
    goal_thread, created, objective_digest = native_goal(goal_reading.get("goal"), research_id)
    reading_json = canonical_json(goal_reading)
    thread, turn = None, None
    active_turn = False
    digest = hashlib.sha256()
    for record, line in _native_records(trace, 0, size):
        digest.update(line)
        payload = record["payload"]
        if record.get("type") == "session_meta":
            thread = payload.get("id")
        elif record.get("type") == "event_msg":
            if payload.get("type") == "task_started":
                turn, active_turn = payload.get("turn_id"), True
            elif payload.get("type") in ("task_complete", "turn_aborted"):
                active_turn = False
    if thread != goal_thread or not active_turn:
        raise RecordIntegrityError("boundary requires this thread's active native turn")
    require_text(turn, "boundary turn")
    if _trace_prefix_digest(trace, size) != digest.hexdigest():
        raise RecordIntegrityError("native trace prefix changed during capture")
    return {"trace_path": str(trace), "prefix_bytes": size, "prefix_sha256": digest.hexdigest(),
            "thread_id": thread, "first_turn_id": turn, "goal_created_at": created,
            "goal_objective_sha256": objective_digest,
            "goal_reading": decode_record_json(reading_json),
            "goal_reading_sha256": sha256_text(reading_json)}


def _native_execution_outputs(payload: dict[str, object]) -> Iterator[dict[str, object]]:
    """The JSON object each successful execution call printed, as Codex CLI 0.160.0 code mode shows it: text blocks
    holding the execution's JSON. This is what the run agent was shown."""
    blocks = payload.get("output")
    if type(blocks) is not list:
        return
    for block in blocks:
        if type(block) is not dict or block.get("type") != "input_text" or type(block.get("text")) is not str:
            continue
        try:
            captured = decode_record_json(block["text"])
            if (type(captured) is not dict or type(captured.get("exit_code")) is not int or
                    captured["exit_code"] != 0 or type(captured.get("output")) is not str):
                continue
            output = decode_record_json(captured["output"])
        except (ValueError, UnicodeError):
            continue
        if type(output) is dict:
            yield output


def _native_continuation_records(context: Mapping[str, object], research_id: str,
                                 stop: int) -> Iterator[tuple[dict, bytes, str, bool]]:
    """One turn/input observer for preflight and completed-iteration proof. The automatic Goal continuation it recognizes is
    the runtime-tagged user message (`goal.internal_context`, whose text opens "Continue working toward the active thread
    goal." and carries the objective) that Codex 0.160.0 was observed to write when it re-enters an active Goal."""
    current_turn = context["first_turn_id"]
    ended, automatic = False, False
    awaiting_goal_input = False
    expected_goal = (context["thread_id"], context["goal_created_at"], context["goal_objective_sha256"])
    for record, line in _native_records(Path(context["trace_path"]), context["prefix_bytes"], stop):
        payload = record["payload"]
        if record.get("type") == "event_msg":
            kind = payload.get("type")
            if awaiting_goal_input and kind in ("thread_goal_updated", "thread_settings_applied"):
                raise RecordIntegrityError("native continuation contains manual resume evidence")
            if kind in ("user_message", "turn_aborted", "error"):
                raise RecordIntegrityError("native continuation interrupted by user input or runtime fault")
            if kind == "task_complete":
                if payload.get("turn_id") != current_turn:
                    raise RecordIntegrityError("native turn completion is out of order")
                ended = True
                awaiting_goal_input = True
            elif kind == "task_started":
                new_turn = payload.get("turn_id")
                require_text(new_turn, "native continuation turn")
                if not ended or new_turn == current_turn or new_turn == context["first_turn_id"]:
                    raise RecordIntegrityError("native continuation requires a distinct turn after completion")
                current_turn, ended, automatic = new_turn, False, False
            elif kind == "thread_goal_updated":
                if native_goal(payload.get("goal"), research_id) != expected_goal:
                    raise RecordIntegrityError("native Goal changed after the boundary")
            elif str(kind).startswith("thread_goal"):
                raise RecordIntegrityError("native Goal lifecycle changed after the boundary")
        elif record.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
            metadata, content = payload.get("internal_chat_message_metadata_passthrough"), payload.get("content")
            kinds = metadata.get("content_item_kinds") if type(metadata) is dict else None
            if (type(content) is list and type(kinds) is list and len(content) == len(kinds) and kinds and all(kind in
                    ("environments.environment_context", "agents_md.instructions") for kind in kinds)):
                yield record, line, current_turn, automatic and not ended
                continue
            if (type(metadata) is not dict or metadata.get("content_item_kinds") != ["goal.internal_context"] or
                    metadata.get("turn_id") != current_turn or
                    type(content) is not list or len(content) != 1 or type(content[0]) is not dict):
                raise RecordIntegrityError("native continuation contains non-Goal user input")
            text = content[0].get("text")
            if (content[0].get("type") != "input_text" or type(text) is not str or
                    not text.startswith('<codex_internal_context source="goal">\nContinue working toward the active thread goal.') or
                    not text.rstrip().endswith("</codex_internal_context>") or research_id not in text or
                    current_turn == context["first_turn_id"] or ended):
                raise RecordIntegrityError("native Goal continuation context does not match this run")
            _, separator, rest = text.partition("<objective>")
            objective, closing, _ = rest.partition("</objective>")
            if not separator or not closing or sha256_text(objective.strip()) != context["goal_objective_sha256"]:
                raise RecordIntegrityError("native continuation objective differs from the Goal API reading")
            automatic = True
            awaiting_goal_input = False
        yield record, line, current_turn, automatic and not ended


def _preflight_bindings(spec: ResearchSpec, grant: ResearchGrant) -> dict[str, str]:
    return {"research_id": spec.identity, "grant_id": grant.identity,
        "controller_sha256": spec.controller_sha256, "runtime_sha256": spec.runtime_sha256,
        "host_sha256": sha256_text(canonical_json({"node": socket.gethostname(), "platform": bounded_platform()}))}


def _unused_preflight(root: Path, spec: ResearchSpec) -> None:
    items = _iterations(root, spec)
    account = _account(spec, items, _Evidence(root, spec, items))
    if items or any(account[name] for name in ("started", "completed", "spent", "reserved", "faults")):
        raise RecordIntegrityError("preflight requires unused research with zero attempts and usage")


def begin_preflight(root: Path, *, trace: Path, goal_reading: object,
                    grant: ResearchGrant | None) -> dict[str, object]:
    """Freeze a native observation before any candidate admission or trial."""
    trace = harness._root(trace)
    with _locked(root) as root:
        spec = load_research(root)
        grant = _authority(root, spec, grant)
        _current(spec)
        _unused_preflight(root, spec)
        context = _native_boundary_context(trace, complete_trace_size(trace), spec.identity, goal_reading)
        start = {"schema": SCHEMA, "record": "research_preflight_start",
                 "bindings": _preflight_bindings(spec, grant), "context": context, "provider_calls": 0}
        _publish(root, "preflight-start.json", start)
        return start


def _checked_preflight_context(raw: object, research_id: str) -> dict[str, object]:
    if type(raw) is not dict:
        raise RecordIntegrityError("invalid preflight native context")
    require_text(raw.get("trace_path"), "preflight trace")
    require_index(raw.get("prefix_bytes"), "preflight trace size")
    trace = harness._root(Path(raw["trace_path"]))
    context = _native_boundary_context(trace, raw["prefix_bytes"], research_id, raw.get("goal_reading"))
    if canonical_json(raw) != canonical_json(context):
        raise RecordIntegrityError("preflight native context does not replay")
    return context


def _checked_start(spec: ResearchSpec, grant: ResearchGrant, start: object) -> dict[str, object]:
    """The boundary context of a preflight-start record, once the record has the expected shape, is bound to this run, grant,
    controller, runtime and host, and replays from the trace prefix."""
    if type(start) is not dict or set(start) != {"schema", "record", "bindings", "context", "provider_calls"}:
        raise RecordIntegrityError("invalid preflight start")
    _envelope(start["schema"], start["record"], "research_preflight_start")
    if (start["bindings"] != _preflight_bindings(spec, grant) or
            type(start["provider_calls"]) is not int or start["provider_calls"] != 0):
        raise RecordIntegrityError("preflight run, grant, controller, runtime or host changed")
    return _checked_preflight_context(start["context"], spec.identity)


def _preflight_receipt(spec: ResearchSpec, grant: ResearchGrant, start: object,
                       finish: object) -> dict[str, object]:
    before = _checked_start(spec, grant, start)
    after = _checked_preflight_context(finish, spec.identity)
    if any(before[name] != after[name] for name in
           ("trace_path", "thread_id", "goal_created_at", "goal_objective_sha256")):
        raise RecordIntegrityError("preflight Goal or trace identity changed")
    if after["prefix_bytes"] <= before["prefix_bytes"]:
        raise RecordIntegrityError("preflight requires a later automatic Goal turn")
    digest = hashlib.sha256()
    current_turn, automatic = None, False
    for _, line, current_turn, automatic in _native_continuation_records(before, spec.identity, after["prefix_bytes"]):
        digest.update(line)
    if not automatic or current_turn != after["first_turn_id"]:
        raise RecordIntegrityError("preflight requires an active automatic Goal turn")
    if _trace_prefix_digest(Path(after["trace_path"]), after["prefix_bytes"]) != after["prefix_sha256"]:
        raise RecordIntegrityError("preflight trace changed during verification")
    return {"schema": SCHEMA, "record": "research_preflight", "bindings": start["bindings"],
        "start_sha256": sha256_text(canonical_json(start)), "finish": after,
        "continuation_turn_id": current_turn, "trace_suffix_sha256": digest.hexdigest(),
        "preflight_passed": True, "started_attempts": 0, "spent_api_equivalent_usd": "0",
        "reserved_api_equivalent_usd": "0", "provider_calls": 0}


def complete_preflight(root: Path, *, goal_reading: object,
                       grant: ResearchGrant | None) -> dict[str, object]:
    """Publish a zero-trial receipt only after checked automatic re-entry."""
    with _locked(root) as root:
        spec = load_research(root)
        grant = _authority(root, spec, grant)
        _current(spec)
        _unused_preflight(root, spec)
        start = read_record(root, "preflight-start.json")
        if type(start) is not dict or type(start.get("context")) is not dict:
            raise RecordIntegrityError("invalid preflight start")
        require_text(start["context"].get("trace_path"), "preflight trace")
        trace = harness._root(Path(start["context"]["trace_path"]))
        finish = _native_boundary_context(trace, complete_trace_size(trace), spec.identity, goal_reading)
        receipt = _preflight_receipt(spec, grant, start, finish)
        _publish(root, "preflight.json", receipt)
        return receipt


# Preflight replays of this process, by the digests of everything a replay reads: both saved records, the definition, the
# grant, the bindings to this host and the trace prefix. The replay is a function of those bytes and this code, so one that
# already passed need not parse the rollout again. A changed byte in any input is a different key and replays in full.
_PREFLIGHT_REPLAYS: dict[tuple[str, ...], dict[str, object]] = {}


def _replay_preflight(root: Path, spec: ResearchSpec, grant: ResearchGrant) -> dict[str, object]:
    start_bytes = harness._read_source(root, "preflight-start.json")
    receipt_bytes = harness._read_source(root, "preflight.json")
    receipt = decode_record_json(receipt_bytes)
    if type(receipt) is not dict:
        raise RecordIntegrityError("invalid preflight receipt")
    finish = receipt.get("finish")
    key = None
    if type(finish) is dict and type(finish.get("trace_path")) is str and type(finish.get("prefix_bytes")) is int:
        try:
            trace_sha256 = _trace_prefix_digest(harness._root(Path(finish["trace_path"])), finish["prefix_bytes"])
            key = (hashlib.sha256(start_bytes).hexdigest(), hashlib.sha256(receipt_bytes).hexdigest(), spec.identity,
                   grant.identity, sha256_text(canonical_json(_preflight_bindings(spec, grant))), trace_sha256)
        except (OSError, ValueError):
            pass  # an unreadable trace is refused by the full replay below, with its own reason
    if key is not None and key in _PREFLIGHT_REPLAYS:
        return _PREFLIGHT_REPLAYS[key]
    expected = _preflight_receipt(spec, grant, decode_record_json(start_bytes), finish)
    if canonical_json(receipt) != canonical_json(expected):
        raise RecordIntegrityError("preflight receipt does not replay")
    if key is not None:
        _PREFLIGHT_REPLAYS[key] = expected
    return expected


def _require_preflight(root: Path, spec: ResearchSpec, grant: ResearchGrant, goal_reading: object) -> None:
    if not spec.live:
        return
    if not (root / "preflight.json").is_file():
        raise RecordIntegrityError("passing preflight receipt required before live admission")
    receipt = _replay_preflight(root, spec, grant)
    if type(goal_reading) is not dict:
        raise RecordIntegrityError("live admission requires a current Goal API reading")
    context = receipt["finish"]
    if native_goal(goal_reading.get("goal"), spec.identity) != (
            context["thread_id"], context["goal_created_at"], context["goal_objective_sha256"]):
        raise RecordIntegrityError("live admission Goal differs from passing preflight")


def terminal_receipt(report: Mapping[str, object]) -> dict[str, object]:
    """The compact receipt of a finished run: its identity and the sha256 of its replayed report. The digest binds the whole
    report without carrying any of it, so the run agent that is shown this receipt learns no label and no per-task result."""
    return {"schema": SCHEMA, "record": "research_terminal_replay", "research_id": report["research_id"],
            "report_sha256": sha256_text(canonical_json(report))}


def _shown_receipts(output: Mapping[str, object]) -> Mapping[str, object]:
    """The receipts a launch controller's accepted response carries, under its ``detail`` (`REGISTRATION`, `TERMINAL`)."""
    detail = output.get("detail") if output.get("accepted") is True else None
    return detail if type(detail) is dict else {}


def verify_continuation(root: Path, start: object) -> dict[str, object]:
    """Replay the native evidence of one hypothesis's lifecycle against its saved decision, never against manager prose.

    The window begins at the saved preflight-start context, before the first registration, and ends at the terminal
    receipt. It needs Codex's automatic Goal re-entry (as observed in Codex 0.160.0); then, in the output of an execution call begun inside that
    automatic flow, the registration receipt with `created: true` for the run's one iteration; then a terminal receipt whose
    report digest equals the digest of the report replayed now. The run agent is shown both receipts in the response of the
    launch controller (`REGISTRATION` and `TERMINAL` under its `detail`), which is what this reads in the rollout. Human or
    hook input and manual resumes refuse it; whatever follows the terminal receipt cannot revoke it. This proves one
    hypothesis's lifecycle, not autonomy between ideas.
    """
    with _locked(root) as root:
        spec = load_research(root)
        grant = _audit_grant(root)
        grant.assert_scope(spec)
        if canonical_json(start) != canonical_json(read_record(root, "preflight-start.json")):
            raise RecordIntegrityError("supplied preflight start differs from the saved boundary")
        context = _checked_start(spec, grant, start)
        report = _report_locked(root)
        if (report["research_id"] != spec.identity or report["state"] != "finished" or
                report["iterations"] != 1 or len(report["decisions"]) != 1):
            raise RecordIntegrityError("continuation requires exactly one completed research decision")
        item = _iterations(root, spec)[0]
        if item.identity != report["decisions"][0]["iteration_id"]:
            raise RecordIntegrityError("continuation decision names another iteration")
        trace = harness._root(Path(context["trace_path"]))
        stop = complete_trace_size(trace)
        verified_bytes = context["prefix_bytes"]
        registered, completed = False, False
        registration_turn = None
        calls: dict[str, str] = {}
        digest = hashlib.sha256()
        registration, terminal = canonical_json(registration_receipt(item, True)), canonical_json(terminal_receipt(report))
        for record, line, current_turn, automatic in _native_continuation_records(context, spec.identity, stop):
            digest.update(line)
            verified_bytes += len(line)
            payload = record["payload"]
            if record.get("type") == "response_item":
                kind = payload.get("type")
                if kind == "custom_tool_call" and payload.get("name") == "exec":
                    call_id = payload.get("call_id")
                    require_text(call_id, "native execution call")
                    if call_id in calls:
                        raise RecordIntegrityError("duplicate native execution call")
                    calls[call_id] = current_turn if automatic else ""
                elif kind == "custom_tool_call_output" and calls.get(payload.get("call_id")) == current_turn:
                    if not automatic:
                        continue
                    for output in _native_execution_outputs(payload):
                        shown = _shown_receipts(output)
                        if canonical_json(shown.get(REGISTRATION)) == registration:
                            registered, registration_turn = True, current_turn
                        if registered and canonical_json(shown.get(TERMINAL)) == terminal:
                            completed = True
                            break
            if completed:
                break
        if _trace_prefix_digest(trace, context["prefix_bytes"]) != context["prefix_sha256"]:
            raise RecordIntegrityError("native trace prefix changed during verification")
        if not registered or not completed:
            raise RecordIntegrityError("missing native continuation registration or terminal replay receipt")
        return {"continuation_verified": True,
            "scope": ("native continuation of the new segment only" if spec.checkpoint else
                      "native one-hypothesis lifecycle only; not live readiness or autonomy between ideas"),
            **({"uninterrupted": False, "checkpoint_sha256": spec.checkpoint.evidence_sha256} if spec.checkpoint else {}),
            "research_id": report["research_id"], "first_turn_id": context["first_turn_id"],
            "continuation_turn_id": registration_turn, "iteration_id": item.identity,
            "start_sha256": sha256_text(canonical_json(start)),
            "trace_prefix_sha256": context["prefix_sha256"], "trace_suffix_sha256": digest.hexdigest(),
            "trace_verified_bytes": verified_bytes, "provider_calls": 0}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bounded research over frozen development campaigns; no saved grant authorizes launch.",
        epilog="Examples: research.py status ROOT; research.py register ROOT PROPOSAL --grant GRANT; research.py advance ROOT --grant GRANT --stop-after 1")
    commands = parser.add_subparsers(dest="action", required=True)
    initialize = commands.add_parser("init", help="Freeze research definition and audit supplied authority; no provider call")
    initialize.add_argument("spec", type=Path)
    initialize.add_argument("--grant", type=Path, required=True)
    register = commands.add_parser("register", help="Admit one immutable source hypothesis; no provider call")
    register.add_argument("root", type=Path)
    register.add_argument("proposal", type=Path)
    register.add_argument("--grant", type=Path, required=True)
    register.add_argument("--goal-reading", type=Path, help="Current Goal API response; required for live research")
    advance = commands.add_parser("advance", help="Prepare and advance one registered iteration under a fresh supplied grant")
    advance.add_argument("root", type=Path)
    advance.add_argument("--grant", type=Path, required=True)
    advance.add_argument("--stop-after", type=int)
    advance.add_argument("--goal-reading", type=Path, help="Current Goal API response; required for live research")
    for name in ("preflight-start", "preflight-finish"):
        preflight = commands.add_parser(name, help="Freeze zero-trial native continuation evidence; no provider call",
            description="Observe native Goal continuation on an unused research run. No Goal or provider is started.")
        preflight.add_argument("root", type=Path)
        preflight.add_argument("--grant", type=Path, required=True, help="Explicit operator-supplied research grant JSON")
        preflight.add_argument("--goal-reading", type=Path, required=True, help="Fresh Goal API response JSON from this thread")
        if name == "preflight-start":
            preflight.add_argument("--trace", type=Path, required=True, help="This Goal thread's native JSONL rollout")
    for name in ("status", "report"):
        command = commands.add_parser(name, help="Replay records without provider calls or launch authority")
        command.add_argument("root", type=Path)
    continuation = commands.add_parser("verify-continuation", help="Check native automatic turns against the replayed decision; no launch")
    continuation.add_argument("root", type=Path)
    continuation.add_argument("--start", type=Path, required=True, help="The saved preflight-start record")
    args = parser.parse_args(argv)
    try:
        grant = ResearchGrant.from_dict(read_record(args.grant.parent,args.grant.name)) if hasattr(args,"grant") else None
        reading_path = getattr(args, "goal_reading", None)
        goal_reading = read_record(reading_path.parent, reading_path.name) if reading_path is not None else None
        if args.action == "init":
            spec = ResearchSpec.from_dict(read_record(args.spec.parent,args.spec.name))
            check_research(spec, grant)
            prefetch_dependencies(spec)
            result = initialize_research(spec, grant)
        elif args.action == "register":
            result = registration_receipt(*register_proposal(args.root, read_record(args.proposal.parent,args.proposal.name),
                                                           grant=grant, goal_reading=goal_reading))
        elif args.action == "advance":
            result = advance_research(args.root, grant=grant, stop_after=args.stop_after, goal_reading=goal_reading)
        elif args.action == "preflight-start":
            result = begin_preflight(args.root, trace=args.trace, goal_reading=goal_reading, grant=grant)
        elif args.action == "preflight-finish":
            result = complete_preflight(args.root, goal_reading=goal_reading, grant=grant)
        elif args.action == "verify-continuation":
            result = verify_continuation(args.root, read_record(args.start.parent, args.start.name))
        else:
            result = report_research(args.root)
    except BlockingIOError:
        result = {"state": "held", "exit_code": 1, "hold": "research_busy", "next_action": "wait for the active controller"}
    except (RecordIntegrityError, OSError, ValueError, TypeError, KeyError, ContainmentError, subprocess.SubprocessError) as error:
        result = {"state": "invalid", "exit_code": 2, "error": _failure_reason(error) if args.action == "advance" else str(error),
                  "help": "Check the explicit root, frozen definition and operator grant; do not edit saved evidence."}
    print(canonical_json(result))
    return result.get("exit_code", 0)


if __name__ == "__main__":
    raise SystemExit(main())
