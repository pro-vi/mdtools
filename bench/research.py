"""Bounded research admission and replay above the existing campaign runner.

An operator grant is supplied on each mutation. Saved authority is audit evidence,
never permission to launch. This module does not implement a provider or grader.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from decimal import Decimal
import fcntl
import hashlib
import math
import os
from pathlib import Path
import platform
import re
import socket
import subprocess
import sys
from typing import Iterator, Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import harness
from bench.candidate_sandbox import Reason, cargo_policy, run_contained
from bench.claude_shell import ContainmentError
from bench.agg_util import estimated_usd_total
from bench.command_policy import (CliCondition, ConditionPin, ToolGuidance,
    DYLD_PROFILE, NativeWarmupError, ProducerInspectionTimeout, PROCESS_REAP_TIMEOUT_SECONDS, _stop_owned_group,
    bounded_platform, build_pinned_condition, resolve_toolkit, tool_reference, verify_condition)
from bench.process_lifecycle import (ControllerStepTimeout, PhaseTimings, ProcessDeadline,
                                    capture_command, operation_deadline)
from bench.manifest import (CampaignConfig, CampaignSpec, DevelopmentPreparationConsent,
    DEVELOPMENT_CONDITIONS, LiveRunGrant, canonical_json, require_git_revision,
    sha256_file, sha256_text)
from bench.report import report_campaign, trial_views
from bench.trial_records import (SCHEMA, AttemptResult, AttemptStart, RecordIntegrityError,
    ToolCall, admission_fault, decode_record_json, record_dict, require_digest,
    require_index, require_quantity, require_text, ADMISSION_FAULTS, INFRASTRUCTURE_REASONS)


TASKS = ("T1", "T2", "T9", "T10", "T17", "T22")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
PRODUCT_PATHS = ("Cargo.toml", "Cargo.lock", "README.crate.md", "src", "benches", "tests")
MAX_CONSECUTIVE_WARMUP_FAULTS = 3
POLICY = {
    "tasks": TASKS, "roles": DEVELOPMENT_CONDITIONS, "repetitions": 4,
    "blocks": ((0, 1), (2, 3)), "maximum_iterations": 2,
    "success_loss_tolerance": 4, "strict_success_gain": 2,
    "resource_worsening": (3, 16), "strict_resource_gain": (2889, 10000),
    "metrics": ("total_tokens", "bash_calls", "estimated_usd"),
    "measurement_sha256": "8d3fcea3227e1c1b5cff9b5c9de046812feb4a86737aad970d8cef472f6eb4f1",
    "qualification_sha256": "79c5c646df7c8c667c64179c107fb2bbcf2713ad4fe3093028ded2842423f8e3",
}
POLICY_SHA256 = sha256_text(canonical_json(POLICY))
# The names a research report gives its measurements, ``<metric>:<units>``. A brief writes its forecast and falsifier in these names
# and they are evaluated from the report that carries them. A later change makes reports emit the values; until it does, every
# forecast and falsifier stays unknown.
MEASUREMENT_KEYS = ("success_difference:points", "cost_difference:percent", "cost_difference:usd", "token_difference:percent",
                    "token_difference:tokens", "tool_call_difference:percent", "tool_call_difference:count")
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
class ResearchSpec:
    config: CampaignConfig
    preparation_consent: DevelopmentPreparationConsent
    product_root: str
    initial_baseline: str
    cargo: str
    harness_sha256: str
    controller_sha256: str
    runtime_sha256: str
    policy_sha256: str = POLICY_SHA256
    schema: str = SCHEMA
    record: str = "research_spec"

    def __post_init__(self) -> None:
        _envelope(self.schema, self.record, "research_spec")
        if not isinstance(self.config, CampaignConfig) or type(self.preparation_consent) is not DevelopmentPreparationConsent:
            raise RecordIntegrityError("research requires checked configuration and development consent")
        if (not self.config.development_study or self.config.task_ids != TASKS or self.config.repetitions != 4 or
                self.config.retry_allowance != 0 or self.config.guidance != "reference"):
            raise RecordIntegrityError("research requires the frozen six-task, four-repetition policy")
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
               product_root: Path, initial_baseline: str, cargo: Path) -> ResearchSpec:
        return cls(config, preparation_consent, str(product_root), initial_baseline, str(cargo),
                   harness.harness_source_identity(), sha256_file(__file__), runtime_identity(config))

    @classmethod
    def from_dict(cls, raw: object) -> ResearchSpec:
        payload = _closed(raw, cls)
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
        if self.verdict not in ("retained", "rejected", "inconclusive"):
            raise RecordIntegrityError("unknown research decision")
        require_text(self.reason, "decision reason")

    @property
    def retained_source(self) -> str:
        return self.candidate if self.verdict == "retained" else self.baseline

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


def initialize_research(spec: ResearchSpec, grant: ResearchGrant | None) -> dict[str, object]:
    if not isinstance(grant, ResearchGrant):
        raise RecordIntegrityError("explicit operator-supplied research grant required")
    grant.assert_scope(spec)
    _current(spec)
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
        else:
            _prefetch_dependencies(spec)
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


def _retained(root: Path, spec: ResearchSpec, items: Sequence[ResearchIteration]) -> str:
    current = spec.initial_baseline
    unfinished = False
    for item in items:
        if unfinished or item.baseline != current:
            raise RecordIntegrityError("iteration baseline contradicts decision history")
        decision = _decision(root, item)
        if decision is None:
            unfinished = True
        else:
            current = decision.retained_source
    return current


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
        _check_decisions(root, spec, items)
        account = _account(root, spec, items)
        if account["faults"]:
            raise RecordIntegrityError("unresolved research evidence forbids a new proposal")
        current = _retained(root, spec, items)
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
        if item.baseline != current:
            raise RecordIntegrityError("proposal has a stale baseline")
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
            return "protected_product_path_changed"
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


def _prefetch_dependencies(spec: ResearchSpec) -> None:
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
    """Run candidate-controlled product tests in a kernel-enforced sandbox, never on the host."""
    return run_contained(cargo_policy(Path(command[0]), source, repo), command, cwd=source, env=environment,
                         timeout_seconds=PRODUCT_CHECK_TIMEOUT_SECONDS)


def _prepare(root: Path, spec: ResearchSpec, item: ResearchIteration) -> None:
    with operation_deadline("preparation", CONTROLLER_STEP_TIMEOUT_SECONDS):
        _prepare_iteration(root, spec, item)


def _prepare_iteration(root: Path, spec: ResearchSpec, item: ResearchIteration) -> None:
    directory = _iteration_root(root, item)
    if _prepared(root, spec, item) is not None or _decision(root, item) is not None:
        return
    if (directory / "preparing.json").exists():
        raise RecordIntegrityError("interrupted iteration preparation requires inspection")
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
    retained_pin = None
    for previous in _iterations(root, spec):
        if previous.number >= item.number:
            break
        decision = _decision(root, previous)
        prepared = _prepared(root, spec, previous)
        if decision is not None and prepared is not None:
            selected = "candidate" if decision.verdict == "retained" else "baseline"
            prior_pin = _pin(prepared["pins"][selected])
            if prior_pin.source_commit == item.baseline:
                retained_pin = replace(prior_pin, condition=CliCondition.BASELINE)
    for role, revision in bindings.items():
        target = Path(configs["assessment"].pin_root) / role
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if role == "baseline" and retained_pin is not None:
            pin = retained_pin
            verify_condition(pin, producer_commits=bindings)
            _publish(target, "pin.json", pin)
        else:
            pin = build_pinned_condition(Path(spec.product_root), CliCondition(role), target,
                                         cargo=Path(spec.cargo), producer_commits=bindings)
        pins[role] = pin
    builds = [decode_record_json(Path(pin.schema_path).with_name("build.json").read_bytes()) for pin in pins.values()]
    for name in ("argv", "environment", "cargo", "rustc", "lock_sha256", "package_version"):
        if builds[0].get(name) != builds[1].get(name):
            raise RecordIntegrityError("producer build inputs changed between baseline and candidate")
    signatures = [(pin.binary_sha256, pin.schema_sha256,
                   sha256_text(tool_reference(pin, guidance=ToolGuidance.REFERENCE, producer_commits=bindings)))
                  for pin in pins.values()]
    if signatures[0] == signatures[1]:
        evidence = {"iteration_id": item.identity, "reason": "unchanged_producer", "signatures": signatures}
        _publish(directory, "precheck.json", evidence)
        _publish(directory, "decision.json", ResearchDecision(item.identity, item.baseline, item.candidate,
            "rejected", "unchanged_producer", sha256_text(canonical_json(evidence))))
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
        evidence = {"iteration_id": item.identity, "reason": "product_tests_failed",
                    "pins": {name: record_dict(pin) for name, pin in pins.items()}, "verification": verification}
        _publish(directory, "precheck.json", evidence)
        _publish(directory, "decision.json", ResearchDecision(item.identity, item.baseline, item.candidate,
            "rejected", "product_tests_failed", sha256_text(canonical_json(evidence))))
        return
    if checked.returncode:
        raise RecordIntegrityError("product verification did not complete successfully; inspect its evidence")
    campaigns = {name: harness.configured_campaign(config, prepare_only=True,
                    preparation_consent=_consent(spec, config))["spec"] for name, config in configs.items()}
    _publish(directory, "prepared.json", {"iteration_id": item.identity,
        "pins": {name: record_dict(pin) for name, pin in pins.items()}, "campaigns": campaigns,
        "verification": verification})


def _child(root: Path, spec: ResearchSpec, item: ResearchIteration, name: str) -> tuple[CampaignSpec, list[AttemptStart], list[AttemptResult], list[str]]:
    prepared = _prepared(root, spec, item)
    if prepared is None:
        raise RecordIntegrityError("iteration has no checked preparation")
    child = CampaignSpec.from_dict(prepared["campaigns"][name])
    directory = Path(_configs(spec, item)[name].output_root) / "campaign"
    if not directory.exists():
        return child, [], [], []
    loaded, starts, results, faults = harness.load_campaign_bundles((directory,))
    if loaded.identity != child.identity:
        raise RecordIntegrityError("foreign research child campaign")
    return loaded, starts, results, faults


def _account(root: Path, spec: ResearchSpec, items: Sequence[ResearchIteration]) -> dict[str, object]:
    starts, results, faults, identities = [], [], [], set()
    for item in items:
        prepared = _prepared(root, spec, item)
        if prepared is None:
            if any((Path(config.output_root) / "campaign").exists() for config in _configs(spec, item).values()):
                raise RecordIntegrityError("child activity lacks registered preparation")
            continue
        for name in ("canary", "assessment"):
            child, child_starts, child_results, child_faults = _child(root, spec, item, name)
            if child.identity in identities:
                raise RecordIntegrityError("research child identity reused across iterations")
            identities.add(child.identity)
            starts.extend(child_starts)
            results.extend(child_results)
            faults.extend(child_faults)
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


def assess_blocks(rows: Sequence[dict[str, object]]) -> tuple[str | None, str]:
    """Apply the frozen rule to checked observations; missing is never failure."""
    gains = set(range(3))
    correctness = True
    defined = True
    worsening_numerator, worsening_denominator = POLICY["resource_worsening"]
    gain_numerator, gain_denominator = POLICY["strict_resource_gain"]
    for repetitions in POLICY["blocks"]:
        block = [row for row in rows if row["repetition"] in repetitions]
        expected = {(task, role, rep) for task in TASKS for role in DEVELOPMENT_CONDITIONS for rep in repetitions}
        keys = [(row["task"], row["role"], row["repetition"]) for row in block]
        if len(set(keys)) != len(keys) or not set(keys) <= expected:
            raise RecordIntegrityError("invalid assessment keys")
        if set(keys) != expected:
            return None, "awaiting_assessment_block"
        successes = {role: sum(row["success"] for row in block if row["role"] == role) for role in DEVELOPMENT_CONDITIONS}
        baseline, candidate = successes["baseline"], successes["candidate"]
        if candidate - baseline < -POLICY["success_loss_tolerance"]:
            return "rejected", "observed_success_loss"
        correctness &= candidate - baseline > POLICY["strict_success_gain"]
        if baseline == 0 or candidate == 0:
            defined = False
            continue
        totals = {role: tuple(sum((row["resources"][metric] for row in block if row["role"] == role), 0 if metric < 2 else Decimal(0))
                             for metric in range(3)) for role in DEVELOPMENT_CONDITIONS}
        pairs = [(totals["candidate"][m]*baseline, totals["baseline"][m]*candidate) for m in range(3)]
        if any((c-b)*worsening_denominator > b*worsening_numerator for c,b in pairs):
            return "rejected", "observed_resource_loss"
        gains.intersection_update(m for m,(c,b) in enumerate(pairs) if (b-c)*gain_denominator > b*gain_numerator)
    if defined and correctness:
        return "retained", "correctness_gain"
    if defined and gains:
        return "retained", "resource_gain"
    return "inconclusive", "within_selection_bands"


def _assessment(root: Path, spec: ResearchSpec, item: ResearchIteration) -> tuple[str | None, str, str]:
    canary, canary_starts, canary_results, canary_faults = _child(root, spec, item, "canary")
    canary_views = trial_views(tuple((canary.identity, *entry) for entry in canary.schedule),
                              canary_starts, canary_results, campaign=canary)
    if canary_faults or len(canary_starts) != len(canary.schedule) or any(not view.workflow_success for view in canary_views):
        raise RecordIntegrityError("assessment requires complete successful canaries")
    child, starts, results, faults = _child(root, spec, item, "assessment")
    if faults:
        raise RecordIntegrityError("assessment evidence fault: " + faults[0])
    views = trial_views(tuple((child.identity, *entry) for entry in child.schedule), starts, results, campaign=child)
    by_key = {result.key: result for result in results}
    rows = []
    directory = Path(_configs(spec, item)["assessment"].output_root) / "campaign/attempts"
    for view in views:
        if view.disposition.kind == "pending":
            continue
        if view.disposition.kind not in ("succeeded", "task_failed", "operational_failed"):
            raise RecordIntegrityError("unresolved assessment outcome")
        result = by_key[view.disposition.selected]
        if view.disposition.kind == "operational_failed" and result.execution.kind != "budget_exhausted":
            raise RecordIntegrityError("unresolved operational failure cannot be scored as a task failure")
        if admission_fault(result):
            raise RecordIntegrityError("assessment admission fault")
        rows.append({"task": result.key.task_id, "role": result.key.condition, "repetition": result.key.repetition,
                     "success": view.workflow_success, "resources": _measure(result, directory / harness.campaign_attempt_name(result.key))})
    verdict, reason = assess_blocks(rows)
    evidence = {"prepared_sha256": sha256_file(_iteration_root(root, item) / "prepared.json"),
                "canary_id": canary.identity, "canary_starts": [record_dict(start) for start in canary_starts],
                "canary_results": [record_dict(result) for result in canary_results],
                "campaign_id": child.identity,
                "starts": [record_dict(start) for start in starts],
                "results": [record_dict(result) for result in results]}
    return verdict, reason, sha256_text(canonical_json(evidence))


def _check_decisions(root: Path, spec: ResearchSpec, items: Sequence[ResearchIteration]) -> None:
    for item in items:
        decision = _decision(root, item)
        if decision is None:
            continue
        directory = _iteration_root(root, item)
        if (directory / "precheck.json").exists():
            evidence = read_record(directory, "precheck.json")
            if decision.reason == "protected_product_path_changed":
                expected = {"iteration_id":item.identity,"reason":scope_fault(spec,item.candidate)}
            elif decision.reason == "unchanged_producer":
                config = _configs(spec,item)["assessment"]
                pins = harness.load_condition_pins(Path(config.pin_root),conditions=DEVELOPMENT_CONDITIONS,
                                                  producer_commits=config.producer_commits)
                signatures = [(pin.binary_sha256,pin.schema_sha256,
                    sha256_text(tool_reference(pin,guidance=ToolGuidance.REFERENCE,producer_commits=config.producer_commits)))
                    for pin in pins.values()]
                if signatures[0] != signatures[1]:
                    raise RecordIntegrityError("unchanged-producer decision does not replay")
                expected = {"iteration_id":item.identity,"reason":decision.reason,"signatures":signatures}
            elif decision.reason == "product_tests_failed":
                config = _configs(spec, item)["assessment"]
                pins = harness.load_condition_pins(Path(config.pin_root), conditions=DEVELOPMENT_CONDITIONS,
                                                  producer_commits=config.producer_commits)
                expected = {"iteration_id": item.identity, "reason": decision.reason,
                    "pins": {name: record_dict(pin) for name, pin in pins.items()},
                    "verification": _product_verification(directory, spec, exit_code=101)}
            else:
                raise RecordIntegrityError("unknown demonstrated precheck rejection")
            if (type(evidence) is not dict or evidence.get("iteration_id") != item.identity or
                    evidence.get("reason") != decision.reason or decision.verdict != "rejected" or
                    canonical_json(evidence) != canonical_json(expected) or
                    decision.evidence_sha256 != sha256_text(canonical_json(evidence))):
                raise RecordIntegrityError("precheck decision evidence mismatch")
        else:
            verdict, reason, digest = _assessment(root, spec, item)
            if (decision.verdict, decision.reason, decision.evidence_sha256) != (verdict, reason, digest):
                raise RecordIntegrityError("research decision does not independently replay")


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
            _check_decisions(root, spec, items)
            return _status(root, spec, grant, items)
        with _controller_step(root, spec) as step:
            _current(spec)
            items = _iterations(root, spec)
            _check_decisions(root, spec, items)
            _retained(root, spec, items)
            existing_faults = _account(root, spec, items)["faults"]
            if existing_faults:
                if previous:
                    step.phase = previous["phase"]
                return _status(root, spec, grant, items, existing_faults[0])
            if not items:
                return _status(root, spec, grant, items)
            item = items[-1]
            if _decision(root, item) is not None:
                return _status(root, spec, grant, items)
            launched = 0
            dispatch_started = None
            try:
                _require_preflight(root, spec, grant, goal_reading)
                step.phase = "preparation"
                _prepare(root, spec, item)
                if _decision(root, item) is not None:
                    return _status(root, spec, grant, items)
                while True:
                    step.phase = "validation"
                    _current(spec)
                    account = _account(root, spec, items)
                    if account["faults"]:
                        return _status(root, spec, grant, items, account["faults"][0])
                    if _warmup_fault_count(root, item, account["started"]) >= MAX_CONSECUTIVE_WARMUP_FAULTS:
                        return _status(root, spec, grant, items, "native_launcher_warmup_limit")
                    if account["spent"] > Decimal(str(grant.max_usd)) or account["started"] > grant.max_attempts:
                        return _status(root, spec, grant, items, "research_allocation_exceeded")
                    canary, starts, results, faults = _child(root, spec, item, "canary")
                    if faults:
                        return _status(root, spec, grant, items, faults[0])
                    canary_done = len(results) == len(canary.schedule)
                    if canary_done:
                        views = trial_views(tuple((canary.identity, *entry) for entry in canary.schedule), starts, results, campaign=canary)
                        if any(not view.workflow_success for view in views):
                            return _status(root, spec, grant, items, "canary_failed")
                        verdict, reason, digest = _assessment(root, spec, item)
                        if verdict is not None:
                            if verdict == "retained" and not report_campaign((Path(_configs(spec,item)["assessment"].output_root)/"campaign",))["complete"]:
                                raise RecordIntegrityError("retention requires complete independent campaign replay")
                            _publish(_iteration_root(root,item), "decision.json", ResearchDecision(item.identity,
                                item.baseline, item.candidate, verdict, reason, digest))
                            return _status(root, spec, grant, items)
                    if stop_after is not None and launched >= stop_after:
                        return _status(root, spec, grant, items, "operator_stop")
                    if account["started"] >= grant.max_attempts:
                        return _status(root, spec, grant, items, "attempt_allowance_exhausted")
                    if account["spent"] + account["reserved"] + Decimal(str(spec.config.attempt_usd)) > Decimal(str(grant.max_usd)):
                        return _status(root, spec, grant, items, "usage_allowance_exhausted")
                    name = "assessment" if canary_done else "canary"
                    step.phase = name
                    config = _configs(spec, item)[name]
                    child, _, _, _ = _child(root, spec, item, name)
                    child_grant = _child_grant(child, config, grant, canary if canary_done else None) if spec.live else None
                    _require_preflight(root, spec, grant, goal_reading)
                    dispatch_started = account["started"]
                    summary = harness.configured_campaign(config, stop_after=1, preparation_consent=_consent(spec,config),
                        live_grant=child_grant,
                        prerequisite_bundle=Path(_configs(spec,item)["canary"].output_root)/"campaign" if spec.live and canary_done else None)
                    dispatch_started = None
                    after = _account(root, spec, items)
                    if summary.get("admission_hold") not in (None, "operator_stop"):
                        return _status(root, spec, grant, items, summary["admission_hold"])
                    if after["started"] != account["started"] + 1:
                        return _status(root, spec, grant, items, "child_did_not_start_exactly_one_attempt")
                    launched += 1
            except (RecordIntegrityError, OSError, ValueError, subprocess.SubprocessError) as error:
                # An unresolved build/inspection fault is not evidence against an idea.
                step.reason_code = _failure_reason(error)
                step.timings = _failure_timings(error)
                if getattr(error, "cleanup_fault", None) == "step_cleanup_unverified":
                    step.cleanup_fault = error.cleanup_fault
                try:
                    hold = "preparation_or_evidence_fault"
                    if isinstance(error, NativeWarmupError) and dispatch_started is not None:
                        after = _account(root, spec, items)
                        if not after["faults"] and after["started"] == dispatch_started:
                            count = _record_warmup_fault(root, item, dispatch_started)
                            hold = ("native_launcher_warmup_fault" if count < MAX_CONSECUTIVE_WARMUP_FAULTS
                                    else "native_launcher_warmup_limit")
                    held = _status(root, spec, grant, items, hold)
                except (RecordIntegrityError, OSError, ValueError):
                    step.hold = "preparation_or_evidence_fault"
                    held = {"research_id": spec.identity, "state": "held", "exit_code": 1,
                            "hold": "preparation_or_evidence_fault", "usage_known": False,
                            "next_action": "inspect evidence; no new attempts are authorized"}
                held["error"] = step.reason_code
                held["failed_phase"] = step.phase
                return held


def _status(root: Path, spec: ResearchSpec, grant: ResearchGrant, items: Sequence[ResearchIteration],
            hold: str | None = None) -> dict[str, object]:
    saved = _last_step(root, spec)
    active = _active_step.get()
    owned = active if active is not None and active.root == root else None
    account = _account(root, spec, items)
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
    current = _retained(root, spec, items)
    return {"research_id": spec.identity, "state": "held" if hold else "finished" if finished else "ready",
        "exit_code": 1 if hold else 0, "hold": hold, "baseline": current,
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
    _check_decisions(root, spec, items)
    return _status(root, spec, grant, items)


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


def _native_checkpoint_context(trace: Path, size: int, research_id: str,
                               goal_reading: object) -> dict[str, object]:
    # Codex 0.160.0 may persist turns without persisting Goal update events.
    # The caller supplies the separate Goal API response, not a rollout guess.
    if type(goal_reading) is not dict:
        raise RecordIntegrityError("native checkpoint requires a Goal API reading")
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
        raise RecordIntegrityError("checkpoint requires this thread's active native turn")
    require_text(turn, "checkpoint turn")
    if _trace_prefix_digest(trace, size) != digest.hexdigest():
        raise RecordIntegrityError("native trace prefix changed during capture")
    return {"trace_path": str(trace), "prefix_bytes": size, "prefix_sha256": digest.hexdigest(),
            "thread_id": thread, "first_turn_id": turn, "goal_created_at": created,
            "goal_objective_sha256": objective_digest,
            "goal_reading": decode_record_json(reading_json),
            "goal_reading_sha256": sha256_text(reading_json)}


def capture_continuation_checkpoint(root: Path, trace: Path, *, goal_reading: object) -> dict[str, object]:
    """Observe one completed iteration; create no Goal, trial, grant or saved file."""
    trace = harness._root(trace)
    with _locked(root) as root:
        report = _report_locked(root)
        if report["state"] != "ready" or report["iterations"] != 1 or len(report["decisions"]) != 1:
            raise RecordIntegrityError("continuation checkpoint requires only the first completed iteration")
        return {"schema": SCHEMA, "record": "research_continuation_checkpoint",
            "research_id": report["research_id"], "first_iteration_id": report["decisions"][0]["iteration_id"],
            "first_decision_sha256": sha256_text(canonical_json(report["decisions"][0])),
            **_native_checkpoint_context(trace, complete_trace_size(trace), report["research_id"], goal_reading)}


def _native_execution_receipts(payload: dict[str, object]) -> Iterator[dict[str, object]]:
    # Codex CLI 0.160.0 code-mode output: text blocks containing execution JSON.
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
            receipt = decode_record_json(captured["output"])
        except (ValueError, UnicodeError):
            continue
        if type(receipt) is dict:
            yield receipt


def _native_continuation_records(context: Mapping[str, object], research_id: str,
                                 stop: int) -> Iterator[tuple[dict, bytes, str, bool]]:
    """One turn/input observer for preflight and completed-iteration proof."""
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
                    raise RecordIntegrityError("native Goal changed after checkpoint")
            elif str(kind).startswith("thread_goal"):
                raise RecordIntegrityError("native Goal lifecycle changed after checkpoint")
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
    account = _account(root, spec, items)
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
        context = _native_checkpoint_context(trace, complete_trace_size(trace), spec.identity, goal_reading)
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
    context = _native_checkpoint_context(trace, raw["prefix_bytes"], research_id, raw.get("goal_reading"))
    if canonical_json(raw) != canonical_json(context):
        raise RecordIntegrityError("preflight native context does not replay")
    return context


def _preflight_receipt(spec: ResearchSpec, grant: ResearchGrant, start: object,
                       finish: object) -> dict[str, object]:
    if type(start) is not dict or set(start) != {"schema", "record", "bindings", "context", "provider_calls"}:
        raise RecordIntegrityError("invalid preflight start")
    _envelope(start["schema"], start["record"], "research_preflight_start")
    if (start["bindings"] != _preflight_bindings(spec, grant) or
            type(start["provider_calls"]) is not int or start["provider_calls"] != 0):
        raise RecordIntegrityError("preflight run, grant, controller, runtime or host changed")
    before = _checked_preflight_context(start["context"], spec.identity)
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
        finish = _native_checkpoint_context(trace, complete_trace_size(trace), spec.identity, goal_reading)
        receipt = _preflight_receipt(spec, grant, start, finish)
        _publish(root, "preflight.json", receipt)
        return receipt


def _replay_preflight(root: Path, spec: ResearchSpec, grant: ResearchGrant) -> dict[str, object]:
    receipt = read_record(root, "preflight.json")
    if type(receipt) is not dict:
        raise RecordIntegrityError("invalid preflight receipt")
    expected = _preflight_receipt(spec, grant, read_record(root, "preflight-start.json"), receipt.get("finish"))
    if canonical_json(receipt) != canonical_json(expected):
        raise RecordIntegrityError("preflight receipt does not replay")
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


def verify_continuation(root: Path, checkpoint: object) -> dict[str, object]:
    """Replay native turn evidence against decisions, never against manager prose."""
    fields = {"schema", "record", "research_id", "first_iteration_id", "first_decision_sha256",
        "trace_path", "prefix_bytes", "prefix_sha256", "thread_id", "first_turn_id",
        "goal_created_at", "goal_objective_sha256", "goal_reading", "goal_reading_sha256"}
    if type(checkpoint) is not dict or set(checkpoint) != fields:
        raise RecordIntegrityError("invalid continuation checkpoint fields")
    _envelope(checkpoint["schema"], checkpoint["record"], "research_continuation_checkpoint")
    for name in ("research_id", "first_iteration_id", "first_decision_sha256", "prefix_sha256",
                 "goal_objective_sha256", "goal_reading_sha256"):
        require_digest(checkpoint[name], "checkpoint " + name)
    for name in ("prefix_bytes", "goal_created_at"):
        require_index(checkpoint[name], "checkpoint " + name)
    for name in ("trace_path", "thread_id", "first_turn_id"):
        require_text(checkpoint[name], "checkpoint " + name)
    trace = harness._root(Path(checkpoint["trace_path"]))
    with _locked(root) as root:
        report = _report_locked(root)
        if (report["research_id"] != checkpoint["research_id"] or report["state"] != "finished" or
                report["iterations"] != 2 or len(report["decisions"]) != 2 or
                report["decisions"][0]["iteration_id"] != checkpoint["first_iteration_id"] or
                sha256_text(canonical_json(report["decisions"][0])) != checkpoint["first_decision_sha256"]):
            raise RecordIntegrityError("checkpoint does not match two completed research decisions")
        if _trace_prefix_digest(trace, checkpoint["prefix_bytes"]) != checkpoint["prefix_sha256"]:
            raise RecordIntegrityError("native trace prefix differs from checkpoint")
        context = _native_checkpoint_context(trace, checkpoint["prefix_bytes"], report["research_id"],
                                             checkpoint["goal_reading"])
        if any(checkpoint[name] != value for name, value in context.items()):
            raise RecordIntegrityError("checkpoint metadata does not replay from the native trace prefix")
        stop = complete_trace_size(trace)
        verified_bytes = checkpoint["prefix_bytes"]
        registered, completed = False, False
        registration_turn = None
        calls: dict[str, str] = {}
        digest = hashlib.sha256()
        registration = {"iteration_id": report["decisions"][1]["iteration_id"], "number": 2,
                        "created": True, "provider_calls": 0, "next_action": "advance with the same supplied grant"}
        for record, line, current_turn, automatic in _native_continuation_records(checkpoint, report["research_id"], stop):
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
                    for receipt in _native_execution_receipts(payload):
                        if receipt.get("created") is True and receipt == registration:
                            registered, registration_turn = True, current_turn
                        if receipt == report and registered:
                            completed = True
                            break
            if completed:
                break
        if _trace_prefix_digest(trace, checkpoint["prefix_bytes"]) != checkpoint["prefix_sha256"]:
            raise RecordIntegrityError("native trace prefix changed during verification")
        if not registered or not completed:
            raise RecordIntegrityError("missing native continuation registration or terminal replay receipt")
        return {"continuation_verified": True, "scope": "native continuation only; not live readiness",
            "research_id": report["research_id"], "first_turn_id": checkpoint["first_turn_id"],
            "continuation_turn_id": registration_turn, "second_iteration_id": registration["iteration_id"],
            "checkpoint_sha256": sha256_text(canonical_json(checkpoint)),
            "trace_prefix_sha256": checkpoint["prefix_sha256"], "trace_suffix_sha256": digest.hexdigest(),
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
    checkpoint = commands.add_parser("checkpoint", help="Observe the first completed iteration and native Goal turn; no launch")
    checkpoint.add_argument("root", type=Path)
    checkpoint.add_argument("--trace", type=Path, required=True)
    checkpoint.add_argument("--goal-reading", type=Path, required=True,
                            help="Fresh Goal API response JSON from this thread; not launch authority")
    continuation = commands.add_parser("verify-continuation", help="Check native automatic turns against replayed decisions; no launch")
    continuation.add_argument("root", type=Path)
    continuation.add_argument("--checkpoint", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        grant = ResearchGrant.from_dict(read_record(args.grant.parent,args.grant.name)) if hasattr(args,"grant") else None
        reading_path = getattr(args, "goal_reading", None)
        goal_reading = read_record(reading_path.parent, reading_path.name) if reading_path is not None else None
        if args.action == "init":
            result = initialize_research(ResearchSpec.from_dict(read_record(args.spec.parent,args.spec.name)), grant)
        elif args.action == "register":
            item, created = register_proposal(args.root, read_record(args.proposal.parent,args.proposal.name),
                                             grant=grant, goal_reading=goal_reading)
            result = {"iteration_id": item.identity, "number": item.number, "created": created, "provider_calls": 0,
                      "next_action": "advance with the same supplied grant"}
        elif args.action == "advance":
            result = advance_research(args.root, grant=grant, stop_after=args.stop_after, goal_reading=goal_reading)
        elif args.action == "preflight-start":
            result = begin_preflight(args.root, trace=args.trace, goal_reading=goal_reading, grant=grant)
        elif args.action == "preflight-finish":
            result = complete_preflight(args.root, goal_reading=goal_reading, grant=grant)
        elif args.action == "checkpoint":
            result = capture_continuation_checkpoint(args.root, args.trace, goal_reading=goal_reading)
        elif args.action == "verify-continuation":
            result = verify_continuation(args.root, read_record(args.checkpoint.parent, args.checkpoint.name))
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
