"""Prespecified confirmation over existing paired campaigns; never promotion."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from decimal import Decimal
from fractions import Fraction
import fcntl
import io
from pathlib import Path
import os
import subprocess
import sys
import tarfile
import tempfile
from typing import Iterator, Mapping, Sequence

from bench import harness, research
from bench.agg_util import estimated_usd_total
from bench.command_policy import build_pinned_condition, inspect_producer, _metadata_command
from bench.manifest import (CORE_TASK_IDS, DEVELOPMENT_CONDITIONS, CampaignConfig, CampaignSpec,
    DevelopmentPreparationConsent, LiveRunGrant, canonical_json, sha256_file, sha256_text, require_git_revision, serial_schedule)
from bench.process_lifecycle import ControllerStepTimeout, operation_deadline
from bench.report import report_campaign, trial_views
from bench.research_replay import (HISTORICAL_CONTROLLERS, HISTORICAL_REPORT_TIMEOUT_SECONDS, REPORT_EXPORT_TIMEOUT_SECONDS,
                                  ReporterTimeoutError)
from bench.trial_records import (CliCondition, RecordIntegrityError, admission_fault,
    decode_record_json, record_dict, require_digest, require_text)

PROTOCOL_SHA256 = "1b0f3ef8b90f3be48a381ebab81709aa4fac7882f7d710b0e8fa5fee7acd8169"
TASK_LIST_SHA256 = "2aae1e5ccdf645697466472ba011f19d87466ad70796ba2e306e52c3d9145d8c"
RETAINED_COMMIT = "d0265d318d578c61c9b17592c8b90cd9865fa347"
GUIDANCE = ("Relative file paths start from the command's current working directory, not the repository root.\n"
            "Try a supplied relative path unchanged before adding parent directories or changing directories.\n\n")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def selected_tasks() -> tuple[str, ...]:
    value = decode_record_json(Path(__file__).with_name("confirmation").joinpath("task_ids.json").read_bytes())
    if type(value) is not list or sha256_text(canonical_json(value)) != TASK_LIST_SHA256:
        raise RecordIntegrityError("confirmation task list changed")
    return tuple(value)


def _read(root: Path, name: str) -> object:
    return decode_record_json(harness._read_source(root, name))


def _publish(root: Path, name: str, value: object) -> None:
    harness._write_private(root / name, (canonical_json(record_dict(value)) + "\n").encode())


@contextmanager
def _locked(root: Path) -> Iterator[Path]:
    root = harness._root(root)
    if not root.is_dir() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise RecordIntegrityError("confirmation root must be private and owned")
    path = root / ".confirmation.lock"
    harness._assert_no_symlinks(path)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield root


@dataclass(frozen=True)
class ConfirmationSpec:
    config: CampaignConfig
    consent: DevelopmentPreparationConsent
    implementation_commit: str
    implementation_sha256: str
    harness_sha256: str
    research_sha256: str
    runtime_sha256: str
    selection_sha256: str
    approval_quote: str
    protocol_sha256: str = PROTOCOL_SHA256
    record: str = "confirmation_manifest"

    def __post_init__(self) -> None:
        if self.record != "confirmation_manifest" or self.protocol_sha256 != PROTOCOL_SHA256:
            raise RecordIntegrityError("unknown confirmation protocol")
        require_git_revision(self.implementation_commit)
        require_text(self.approval_quote, "confirmation approval")
        for name in ("implementation_sha256", "harness_sha256", "research_sha256", "runtime_sha256", "selection_sha256"):
            require_digest(getattr(self, name), name)
        config = self.config
        if not isinstance(config, CampaignConfig) or type(self.consent) is not DevelopmentPreparationConsent:
            raise RecordIntegrityError("confirmation requires checked configuration and consent")
        self.consent.assert_scope(config)
        if (not config.development_study or config.task_ids != selected_tasks() or config.repetitions != 2 or
                config.seed != 1729 or config.timeout_seconds != 180 or config.max_turns != 30 or
                config.retry_allowance != 0 or config.guidance != "reference" or
                config.attempt_usd != 0.1 or config.campaign_usd != 9.8):
            raise RecordIntegrityError("confirmation configuration differs from protocol")
        if (Path(config.output_root).name != "assessment" or
                Path(config.pin_root) != self.root / "pins" or self.root == Path(config.source_root) or
                self.root in Path(config.source_root).parents):
            raise RecordIntegrityError("invalid confirmation locations")
        if config.claude_executable is not None and config.endpoint is None:
            if ((config.model, config.effort, config.thinking_policy) !=
                    ("claude-haiku-4-5-20251001", None, "disabled") or
                    config.producer_commits["candidate"] != RETAINED_COMMIT):
                raise RecordIntegrityError("confirmation live producer or model changed")

    @property
    def root(self) -> Path:
        return Path(self.config.output_root).parent

    @property
    def identity(self) -> str:
        return sha256_text(canonical_json(record_dict(self)))

    @property
    def configs(self) -> dict[str, CampaignConfig]:
        return {"canary": replace(self.config, task_ids=("cli-canary",), repetitions=1,
                    campaign_usd=0.2, output_root=str(self.root / "canary")),
                "assessment": self.config}

    @classmethod
    def from_dict(cls, raw: object) -> ConfirmationSpec:
        if type(raw) is not dict or set(raw) != {field.name for field in fields(cls)}:
            raise RecordIntegrityError("missing or unknown confirmation manifest fields")
        values = dict(raw)
        values["config"] = CampaignConfig.from_dict(values["config"])
        values["consent"] = DevelopmentPreparationConsent.from_dict(values["consent"])
        return cls(**values)


def verify_source_pair(spec: ConfirmationSpec) -> None:
    repo = Path(spec.config.source_root)
    baseline, candidate = (spec.config.producer_commits[role] for role in DEVELOPMENT_CONDITIONS)
    changed = _metadata_command(["git", "diff", "--no-renames", "--name-only", baseline, candidate], cwd=repo).stdout
    if changed != b"src/protocol.rs\n":
        raise RecordIntegrityError("confirmation requires the exact guidance-only source difference")
    before = _metadata_command(["git", "show", baseline + ":src/protocol.rs"], cwd=repo).stdout
    after = _metadata_command(["git", "show", candidate + ":src/protocol.rs"], cwd=repo).stdout
    if after.count(GUIDANCE.encode()) != 1 or before != after.replace(GUIDANCE.encode(), b"", 1):
        raise RecordIntegrityError("confirmation guidance intervention differs")


def verify_selection(spec: ConfirmationSpec, selection: object, *, current: bool) -> None:
    if type(selection) is not dict or sha256_text(canonical_json(selection)) != spec.selection_sha256:
        raise RecordIntegrityError("confirmation selection identity differs")
    if (selection.get("unused_task_ids") != list(spec.config.task_ids) or
            selection.get("task_list_sha256") != TASK_LIST_SHA256 or type(selection.get("roots")) is not list):
        raise RecordIntegrityError("confirmation selection scope differs")
    repo = Path(spec.config.source_root)
    used, roots = set(), set()
    for entry in selection["roots"]:
        relative = entry["root"]
        if type(relative) is not str or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise RecordIntegrityError("unsafe prior research location")
        root = repo / relative
        if root in roots:
            raise RecordIntegrityError("duplicate prior research root")
        roots.add(root)
        if sha256_file(root / "research.json") != entry["spec_sha256"]:
            raise RecordIntegrityError("prior research specification changed")
        starts = {str(path.relative_to(repo)): path for path in root.glob("iterations/*/*/campaign/attempts/*/started.json")}
        if set(starts) != set(entry["started_records"]):
            raise RecordIntegrityError("prior research exposure inventory changed")
        for name, path in starts.items():
            harness._assert_no_symlinks(path)
            if sha256_file(path) != entry["started_records"][name]:
                raise RecordIntegrityError("prior research start changed")
            task = _read(path.parent, path.name)["key"]["task_id"]
            if task != "cli-canary":
                if task not in CORE_TASK_IDS:
                    raise RecordIntegrityError("unknown prior research task")
                used.add(task)
    if tuple(task for task in CORE_TASK_IDS if task not in used) != spec.config.task_ids:
        raise RecordIntegrityError("confirmation task was exposed or selection omitted an unused task")
    if current:
        discovered = {path.parent for path in spec.root.parent.glob("*/research.json")}
        if discovered != {root for root in roots if root.parent == spec.root.parent}:
            raise RecordIntegrityError("prior research root inventory changed")


def _current(spec: ConfirmationSpec) -> None:
    if (spec.implementation_sha256 != sha256_file(__file__) or
            spec.harness_sha256 != harness.harness_source_identity() or
            spec.research_sha256 != sha256_file(research.__file__) or
            spec.runtime_sha256 != research.runtime_identity(spec.config) or
            sha256_file(Path(__file__).with_name("confirmation") / "PROTOCOL.md") != spec.protocol_sha256):
        raise RecordIntegrityError("confirmation reporting source or runtime changed")
    source = _metadata_command(["git", "show", spec.implementation_commit + ":bench/confirmation.py"],
        cwd=Path(spec.config.source_root)).stdout
    if sha256_text(source.decode()) != spec.implementation_sha256:
        raise RecordIntegrityError("confirmation implementation commit differs")


def load_confirmation(root: Path) -> ConfirmationSpec:
    spec = ConfirmationSpec.from_dict(_read(root, "confirmation.json"))
    if spec.root != root:
        raise RecordIntegrityError("confirmation root differs")
    authorization = _read(root, "authorization-evidence.json")
    if authorization != {"confirmation_id": spec.identity, "approval_quote": spec.approval_quote,
            "prepared_sha256": sha256_file(root / "prepared.json") if (root / "prepared.json").exists() else None,
            "launch_authority": False}:
        raise RecordIntegrityError("confirmation authorization identity differs")
    return spec


def prepare_confirmation(spec: ConfirmationSpec, selection: dict, *, cargo: Path) -> dict[str, object]:
    _current(spec)
    verify_selection(spec, selection, current=True)
    verify_source_pair(spec)
    root = spec.root
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    with _locked(root), operation_deadline("preparation", research.CONTROLLER_STEP_TIMEOUT_SECONDS):
        _publish(root, "confirmation.json", spec)
        _publish(root, "selection.json", selection)
        try:
            for role in DEVELOPMENT_CONDITIONS:
                build_pinned_condition(Path(spec.config.source_root), CliCondition(role), root / "pins" / role,
                    cargo=cargo, producer_commits=spec.config.producer_commits)
            prepared = {}
            for name, config in spec.configs.items():
                proposal = harness.configured_campaign(config, prepare_only=True,
                    preparation_consent=spec.consent if name == "assessment" else None)
                prepared[name] = proposal["identity"]
            _publish(root, "prepared.json", {"confirmation_id": spec.identity, "campaigns": prepared})
        except BaseException:
            _publish(root, "hold.json", {"reason": "preparation_fault"})
            _publish(root, "authorization-evidence.json", {"confirmation_id": spec.identity,
                "approval_quote": spec.approval_quote, "prepared_sha256": None, "launch_authority": False})
            raise
        _publish(root, "authorization-evidence.json", {"confirmation_id": spec.identity,
            "approval_quote": spec.approval_quote, "prepared_sha256": sha256_file(root / "prepared.json"),
            "launch_authority": False})
    return {"confirmation_id": spec.identity, "provider_calls": 0, "campaigns": prepared}


def _child(spec: ConfirmationSpec, name: str) -> tuple[CampaignSpec, list, list, list[str]]:
    config = spec.configs[name]
    directory = Path(config.output_root)
    proposal = _read(directory, "proposal.json")
    child = CampaignSpec.from_dict(proposal["spec"])
    prepared = _read(spec.root, "prepared.json")
    if (prepared != {"confirmation_id": spec.identity, "campaigns": {
            key: _read(Path(value.output_root), "proposal.json")["identity"] for key, value in spec.configs.items()}} or
            proposal.get("identity") != child.identity or proposal.get("authorization") != "not granted" or
            child.schedule != serial_schedule(config.task_ids, repetitions=config.repetitions,
                seed=config.seed, conditions=DEVELOPMENT_CONDITIONS) or
            dict(child.producer_commits) != dict(config.producer_commits)):
        raise RecordIntegrityError("confirmation child identity or scope differs")
    expected_backend = "claude_cli" if config.claude_executable is not None and config.endpoint is None else "synthetic"
    if (child.conditions != DEVELOPMENT_CONDITIONS or not child.development_study or
            child.grant_usd != (config.campaign_usd if config.claude_executable else None) or
            child.reservation_usd != (config.attempt_usd if config.claude_executable else None) or
            any(member.backend != expected_backend or member.retry_allowance != 0 or
                member.requested_model != config.model or member.effort != config.effort or
                member.thinking_policy != config.thinking_policy or member.harness_sha256 != spec.harness_sha256 or
                dict(member.limits) != {"timeout_seconds": 180, "max_turns": 30}
                for member in child.members.values())):
        raise RecordIntegrityError("confirmation child runtime or allocation differs")
    if not (directory / "campaign").exists():
        return child, [], [], []
    loaded, starts, results, faults = harness.load_campaign_bundles((directory / "campaign",))
    if loaded.identity != child.identity:
        raise RecordIntegrityError("confirmation campaign changed")
    report = report_campaign((directory / "campaign",))
    return child, starts, results, [*faults, *report["faults"]]


def _sign_sums(weights: Sequence[Fraction]) -> list[Fraction]:
    values = [Fraction(0)]
    for weight in weights:
        values = [value + direction * weight for value in values for direction in (-1, 1)]
    return values


def assess(rows: Sequence[dict[str, object]]) -> dict[str, object]:
    tasks = selected_tasks()
    expected = {(task, role, repetition) for task in tasks for role in DEVELOPMENT_CONDITIONS for repetition in range(2)}
    keys = [(row["task"], row["role"], row["repetition"]) for row in rows]
    if len(keys) != len(set(keys)) or set(keys) != expected:
        raise RecordIntegrityError("confirmation requires the exact complete paired grid")
    if any(type(row["success"]) is not bool or not isinstance(row["cost"], Decimal) or
           not row["cost"].is_finite() or row["cost"] < 0 for row in rows):
        raise RecordIntegrityError("confirmation requires known finite costs and success dispositions")
    cells = {task: {role: {
        "successes": sum(row["success"] for row in rows if (row["task"], row["role"]) == (task, role)),
        "cost": sum((row["cost"] for row in rows if (row["task"], row["role"]) == (task, role)), Decimal(0))}
        for role in DEVELOPMENT_CONDITIONS} for task in tasks}
    successes = {role: sum(cell[role]["successes"] for cell in cells.values()) for role in DEVELOPMENT_CONDITIONS}
    costs = {role: sum((cell[role]["cost"] for cell in cells.values()), Decimal(0)) for role in DEVELOPMENT_CONDITIONS}
    summary = {"successes": successes, "costs": {role: str(value) for role, value in costs.items()},
        "cost_per_attempt": {role: str(costs[role] / (len(tasks) * 2)) for role in DEVELOPMENT_CONDITIONS},
        "cost_per_success": {role: str(costs[role] / successes[role]) if successes[role] else None for role in DEVELOPMENT_CONDITIONS},
        "per_task": {task: {role: {"successes": cell[role]["successes"], "cost": str(cell[role]["cost"])}
            for role in DEVELOPMENT_CONDITIONS} for task, cell in cells.items()},
        "promotion_allowed": False}
    total_success, total_cost = sum(successes.values()), Fraction(sum(costs.values()))
    success_weights = [Fraction(cell["candidate"]["successes"] - cell["baseline"]["successes"]) for cell in cells.values()]
    cost_weights = [total_cost * success_weights[index] - total_success *
        Fraction(cell["candidate"]["cost"] - cell["baseline"]["cost"]) for index, cell in enumerate(cells.values())]
    probabilities = {}
    for name, weights in (("success", success_weights), ("resource", cost_weights)):
        values, observed = _sign_sums(weights), sum(weights)
        probabilities[name + "_benefit"] = Fraction(sum(value >= observed for value in values), len(values))
        probabilities[name + "_loss"] = Fraction(sum(value <= observed for value in values), len(values))
    verdict = "inconclusive"
    resource_gain = costs["baseline"] * successes["candidate"] - costs["candidate"] * successes["baseline"]
    if all(successes.values()):
        if (all(weight >= 0 for weight in success_weights) and resource_gain > 0 and
                probabilities["resource_benefit"] <= Fraction(1, 20)):
            verdict = "confirmed"
        elif ((sum(success_weights) < 0 and probabilities["success_loss"] <= Fraction(1, 40)) or
              (resource_gain < 0 and probabilities["resource_loss"] <= Fraction(1, 40))):
            verdict = "not_confirmed"
    return {**summary, "verdict": verdict, "exact_probabilities": {key: str(value) for key, value in probabilities.items()}}


def _report(root: Path, *, active_step: Path | None = None) -> dict[str, object]:
    spec = load_confirmation(root)
    _current(spec)
    verify_selection(spec, _read(root, "selection.json"), current=False)
    verify_source_pair(spec)
    starts, results, faults, observations = [], [], [], []
    descriptive = {role: {"tokens": 0, "tool_calls": 0} for role in DEVELOPMENT_CONDITIONS}
    children = {}
    for step in sorted((root / "steps").glob("*")):
        harness._assert_no_symlinks(step)
        start = _read(step, "started.json")
        if (type(start) is not dict or set(start) != {"confirmation_id", "started_attempts"} or
                start["confirmation_id"] != spec.identity or type(start["started_attempts"]) is not int or
                not 0 <= start["started_attempts"] < 74 or step.name != f"{start['started_attempts']:04d}"):
            raise RecordIntegrityError("invalid confirmation step")
        if not (step / "finished.json").exists():
            if step != active_step:
                faults.append("unfinished_step")
        elif _read(step, "finished.json") != {"start_sha256": sha256_file(step / "started.json")}:
            raise RecordIntegrityError("confirmation step identity differs")
    if (root / "hold.json").exists():
        hold = _read(root, "hold.json")
        if type(hold) is not dict or set(hold) != {"reason"} or hold["reason"] not in ("preparation_fault", "advance_fault", "attempt_fault"):
            raise RecordIntegrityError("invalid confirmation hold")
        faults.append(hold["reason"])
    if not (root / "prepared.json").exists():
        if any(root.glob("*/campaign/attempts/*")):
            raise RecordIntegrityError("confirmation activity before preparation")
        faults.append("preparation_incomplete")
    else:
        for name in ("canary", "assessment"):
            child, child_starts, child_results, child_faults = _child(spec, name)
            starts.extend(child_starts); results.extend(child_results); faults.extend(child_faults)
            children[name] = child.identity
            if name == "canary" and any(result.grade.kind != "pass" for result in child_results):
                faults.append("canary_failed")
            if name == "assessment":
                views = trial_views(tuple((child.identity, *item) for item in child.schedule), child_starts, child_results, campaign=child)
                by_key = {result.key: result for result in child_results}
                for view in views:
                    result = by_key.get(view.disposition.selected)
                    if result is not None and result.execution.kind == "completed" and result.grade.kind in ("pass", "fail"):
                        observations.append({"task": result.key.task_id, "role": result.key.condition,
                            "repetition": result.key.repetition, "success": view.workflow_success,
                            "cost": Decimal(str(result.usage.estimated_usd)) if result.usage.estimated_usd is not None else None})
                for result in child_results:
                    if (result.execution.kind == "completed" and admission_fault(result) is None and
                            result.usage.estimated_usd is not None and
                            all(getattr(result.usage, field) is not None for field in TOKEN_FIELDS)):
                        tokens, calls, _ = research._measure(result,
                            root / name / "campaign/attempts" / harness.campaign_attempt_name(result.key))
                        descriptive[result.key.condition]["tokens"] += tokens
                        descriptive[result.key.condition]["tool_calls"] += calls
    keys = [start.key for start in starts]
    if len(keys) != len(set(keys)) or len(children.values()) != len(set(children.values())):
        raise RecordIntegrityError("duplicate confirmation attempt or child")
    by_key = {result.key: result for result in results}
    reserved = Decimal(0)
    for start in starts:
        result = by_key.get(start.key)
        if result is None or result.usage.estimated_usd is None:
            reserved += Decimal(str(start.reservation_usd if start.reservation_usd is not None else spec.config.attempt_usd))
            faults.append("unknown_usage")
        if result is not None:
            if admission_fault(result) or result.execution.kind != "completed" or result.grade.kind not in ("pass", "fail"):
                faults.append("invalid_attempt")
            if any(getattr(result.usage, field) is None for field in TOKEN_FIELDS):
                faults.append("unknown_usage")
    spent = estimated_usd_total(results)
    if len(starts) > 74 or spent > Decimal("10"):
        faults.append("confirmation_allocation_exceeded")
    complete = len(results) == 74 and len(observations) == 72 and not faults
    analysis = assess(observations) if complete else None
    return {"record": "confirmation_report", "confirmation_id": spec.identity,
        "state": "held" if faults else "finished" if complete else "ready",
        "hold": sorted(set(faults)) or None, "exit_code": int(bool(faults)),
        "started_attempts": len(starts), "completed_attempts": len(results),
        "spent_api_equivalent_usd": str(spent), "reserved_api_equivalent_usd": str(reserved),
        "usage_known": "unknown_usage" not in faults, "allocation_api_equivalent_usd": "10",
        "analysis": analysis, "measurements": descriptive, "campaigns": children, "fresh_validation": False,
        "promotion_allowed": False, "launch_authority": False}


def report_confirmation(root: Path) -> dict[str, object]:
    with _locked(root), operation_deadline("report", HISTORICAL_REPORT_TIMEOUT_SECONDS):
        return _report(root)


def advance_confirmation(root: Path, *, grants: Mapping[str, LiveRunGrant] | None) -> dict[str, object]:
    with _locked(root), operation_deadline("advance", research.CONTROLLER_STEP_TIMEOUT_SECONDS):
        spec = load_confirmation(root)
        if spec.config.claude_executable is not None and spec.config.endpoint is None:
            if grants is None or set(grants) != set(spec.configs):
                raise RecordIntegrityError("explicit confirmation child grants required")
        step = None
        try:
            before = _report(root)
            if before["state"] != "ready":
                return before
            verify_selection(spec, _read(root, "selection.json"), current=True)
            if grants is not None:
                for name in spec.configs:
                    grants[name].assert_scope(_child(spec, name)[0])
            step = root / "steps" / f"{before['started_attempts']:04d}"
            _publish(step, "started.json", {"confirmation_id": spec.identity,
                "started_attempts": before["started_attempts"]})
            name = "canary" if len(_child(spec, "canary")[2]) < 2 else "assessment"
            config = spec.configs[name]
            result = harness.configured_campaign(config, preparation_consent=spec.consent if name == "assessment" else None,
                live_grant=grants[name] if grants is not None else None,
                prerequisite_bundle=root / "canary/campaign" if name == "assessment" and grants is not None else None,
                stop_after=1)
            if result.get("admission_hold") not in (None, "operator_stop"):
                _publish(root, "hold.json", {"reason": "attempt_fault"})
            after = _report(root, active_step=step)
            if after["started_attempts"] != before["started_attempts"] + 1:
                if not (root / "hold.json").exists():
                    _publish(root, "hold.json", {"reason": "advance_fault"})
            _publish(step, "finished.json", {"start_sha256": sha256_file(step / "started.json")})
            return _report(root)
        except BaseException:
            if not (root / "hold.json").exists():
                _publish(root, "hold.json", {"reason": "advance_fault"})
            if step is not None and (step / "started.json").exists() and not (step / "finished.json").exists():
                _publish(step, "finished.json", {"start_sha256": sha256_file(step / "started.json")})
            raise


def replay_confirmation(root: Path) -> dict[str, object]:
    """Read the original implementation when the installed one has changed."""
    try:
        with operation_deadline("report", HISTORICAL_REPORT_TIMEOUT_SECONDS):
            return _replay_confirmation(root)
    except (ControllerStepTimeout, subprocess.TimeoutExpired):
        raise ReporterTimeoutError() from None
    except ValueError as error:
        if str(error) == "producer inspection deadline exceeded":
            raise ReporterTimeoutError() from None
        raise RecordIntegrityError("confirmation reporter refused replay") from None


def _replay_confirmation(root: Path) -> dict[str, object]:
    with _locked(root):
        spec = load_confirmation(root)
    if (spec.implementation_sha256 == sha256_file(__file__) and
            spec.harness_sha256 == harness.harness_source_identity() and
            spec.research_sha256 == sha256_file(research.__file__)):
        return report_confirmation(root)
    if (spec.implementation_sha256, spec.implementation_commit) not in HISTORICAL_CONTROLLERS:
        raise RecordIntegrityError("confirmation implementation was never recorded")
    with operation_deadline("report", HISTORICAL_REPORT_TIMEOUT_SECONDS), tempfile.TemporaryDirectory(prefix="mdtools_confirmation_") as temporary:
        destination = Path(temporary)
        paths = _metadata_command(["git", "ls-tree", "--name-only", spec.implementation_commit + ":bench"],
            cwd=Path(spec.config.source_root), timeout_seconds=REPORT_EXPORT_TIMEOUT_SECONDS).stdout.decode().splitlines()
        names = ["bench/" + name for name in paths if name.endswith(".py") or name == "requirements.lock"]
        names += ["bench/confirmation/PROTOCOL.md", "bench/confirmation/task_ids.json"]
        archive = _metadata_command(["git", "archive", spec.implementation_commit, "--", *names],
            cwd=Path(spec.config.source_root), timeout_seconds=REPORT_EXPORT_TIMEOUT_SECONDS).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            if any(not (member.isdir() and member.name in ("bench", "bench/confirmation")) and
                   (not member.isfile() or member.name not in names) for member in bundle.getmembers()):
                raise RecordIntegrityError("unsafe confirmation reporter export")
            bundle.extractall(destination)
        if sha256_file(destination / "bench/confirmation.py") != spec.implementation_sha256:
            raise RecordIntegrityError("confirmation implementation identity differs")
        program = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from bench.confirmation import report_confirmation; from bench.manifest import canonical_json; "
            "print(canonical_json(report_confirmation(Path(sys.argv[2]))))")
        report = decode_record_json(inspect_producer([sys.executable, "-I", "-B", "-c", program, str(destination), str(root)],
                                                    timeout_seconds=HISTORICAL_REPORT_TIMEOUT_SECONDS))
        if type(report) is not dict or report.get("confirmation_id") != spec.identity:
            raise RecordIntegrityError("confirmation replay identity differs")
        return report


def verify_saved_confirmation(root: Path, saved: object, *, implementation_sha256: str) -> dict[str, object]:
    if load_confirmation(root).implementation_sha256 != implementation_sha256:
        raise RecordIntegrityError("claimed confirmation implementation differs")
    expected = replay_confirmation(root)
    if canonical_json(saved) != canonical_json(expected):
        raise RecordIntegrityError("saved confirmation report differs from replay")
    return expected
