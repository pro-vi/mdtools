"""Frozen content identities and explicit launch permissions.

Locators are not identity. A specification neither grants launch permission nor
proves native containment.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, field, replace
from functools import cached_property, partial
import hashlib
import json
import random
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from bench.trial_records import (BACKENDS, CONDITIONS, SCHEMA, CliCondition, AttemptKey, RecordIntegrityError,
    record_dict, require_digest, require_artifact_path, require_quantity, require_text)

CORE_TASK_IDS = tuple(f"T{n}" for n in range(1, 25))
CORPUS_PATHS = ("bench/tasks", "bench/inputs", "bench/expected", "bench/holdout")
INTERFACE_CONDITIONS = (CliCondition.ORIGINAL_MD.value, CliCondition.CURRENT_COMPACT.value, CliCondition.REDESIGNED.value)
INTERFACE_TASK_IDS = ("public-tasks", "public-links", "public-frontmatter", "public-checkbox",
                      "public-section-replacement", "public-toml-field")
KEYWORD_CONDITIONS = (CliCondition.REDESIGNED.value, CliCondition.KEYWORD.value)
FLAG_GUIDANCE_CONDITIONS = (CliCondition.LONG_FLAGS.value, CliCondition.SHORT_FLAGS.value)
DEVELOPMENT_CONDITIONS = (CliCondition.BASELINE.value, CliCondition.CANDIDATE.value)
KEYWORD_TASK_IDS = ("grammar-filters", "grammar-section", "grammar-checkbox", "grammar-replace",
                    "grammar-frontmatter", "grammar-table-row")


def selected_conditions(value: object) -> tuple[str, ...]:
    """Admit a declared comparison, not every producer known to the reader."""
    if type(value) is not tuple or any(type(name) is not str for name in value) or len(set(value)) != len(value):
        raise RecordIntegrityError("invalid selected conditions")
    for inventory in (CONDITIONS, (CliCondition.NO_MD.value, CliCondition.ORIGINAL_MD.value),
                      (CliCondition.NO_MD.value, CliCondition.ORIGINAL_MD.value, CliCondition.CURRENT_COMPACT.value),
                      INTERFACE_CONDITIONS, KEYWORD_CONDITIONS, FLAG_GUIDANCE_CONDITIONS, DEVELOPMENT_CONDITIONS):
        if set(value) == set(inventory):
            return inventory
    raise RecordIntegrityError("unsupported selected conditions")


def sha256_file(path: str | Path) -> str:
    """SHA-256 of a file, read in 1 MiB blocks so a large binary is never held in memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(partial(handle.read, 1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def require_git_revision(value: object) -> None:
    if type(value) is not str or len(value) != 40 or any(c not in "0123456789abcdef" for c in value):
        raise RecordIntegrityError("source selection requires a full lowercase Git commit identity")


def producer_bindings(value: object) -> Mapping[str, str]:
    if not isinstance(value, Mapping) or set(value) != set(DEVELOPMENT_CONDITIONS):
        raise RecordIntegrityError("development requires explicit baseline/candidate source bindings")
    bindings = dict(value)
    for revision in bindings.values():
        require_git_revision(revision)
    return MappingProxyType(bindings)


@dataclass(frozen=True)
class CampaignConfig:
    """Operator inputs, not frozen evidence or permission to contact a provider."""
    task_ids: tuple[str, ...]
    pin_root: str
    source_root: str
    output_root: str
    command: tuple[str, ...]
    claude_executable: str | None
    endpoint: str | None
    model: str | None
    effort: str | None
    thinking_policy: str | None
    guidance: str
    repetitions: int
    seed: int
    timeout_seconds: float
    max_turns: int
    retry_allowance: int
    attempt_usd: float
    campaign_usd: float
    compact_source_commit: str | None = None
    conditions: tuple[str, ...] = CONDITIONS
    study_mode: str | None = field(default=None, metadata={"omit_if_none": True})
    producer_commits: Mapping[str, str] | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self) -> None:
        from bench.command_policy import ClaudeRunner, ToolGuidance
        ToolGuidance(self.guidance)
        inventory = selected_conditions(self.conditions)
        if self.study_mode not in (None, "development"):
            raise RecordIntegrityError("unsupported development study mode")
        if self.development_study:
            if inventory != DEVELOPMENT_CONDITIONS or self.compact_source_commit is not None:
                raise RecordIntegrityError("development requires paired roles without the compact override")
            object.__setattr__(self, "producer_commits", producer_bindings(self.producer_commits))
            if self.guidance != "reference" or self.retry_allowance != 0:
                raise RecordIntegrityError("development requires reference guidance and zero retries")
        elif inventory == DEVELOPMENT_CONDITIONS or self.producer_commits is not None:
            raise RecordIntegrityError("development bindings require explicit development mode")
        if self.compact_source_commit is not None:
            require_git_revision(self.compact_source_commit)
        if (type(self.task_ids) is not tuple or not self.task_ids or
            any(type(task) is not str for task in self.task_ids) or
            len(set(self.task_ids)) != len(self.task_ids) or
            (self.development_study and any(task not in (*CORE_TASK_IDS, "cli-canary") for task in self.task_ids)) or
            (not self.core_study and not self.development_study and any(task not in ("T1", "T2", "T10", "T21", "cli-canary", *INTERFACE_TASK_IDS, *KEYWORD_TASK_IDS) for task in self.task_ids)) or
            ("cli-canary" in self.task_ids and self.task_ids != ("cli-canary",)) or
            (self.core_study and (type(self.repetitions) is not int or self.repetitions != 5))):
            raise RecordIntegrityError("unsupported configured task scope")
        if set(self.task_ids) & set(INTERFACE_TASK_IDS) and (
                not self.interface_diagnostic or inventory != INTERFACE_CONDITIONS or
                self.repetitions != 1 or self.retry_allowance != 0):
            raise RecordIntegrityError("interface diagnostic requires all six public tasks, three producers, one repetition and zero retries")
        if inventory == FLAG_GUIDANCE_CONDITIONS:
            if (self.guidance != "reference" or self.retry_allowance != 0 or
                    (self.task_ids != ("cli-canary",) and not self.flag_guidance_diagnostic) or
                    self.repetitions != (1 if self.task_ids == ("cli-canary",) else 2)):
                raise RecordIntegrityError("flag guidance diagnostic requires paired reference guidance, two repetitions and zero retries; canaries use one repetition")
        elif set(self.task_ids) & set(KEYWORD_TASK_IDS) and (
                not self.keyword_diagnostic or inventory != KEYWORD_CONDITIONS or
                self.repetitions != 2 or self.retry_allowance != 0):
            raise RecordIntegrityError("keyword diagnostic requires all six public tasks, two producers, two repetitions and zero retries")
        for name in ("pin_root", "source_root", "output_root"):
            value = getattr(self, name)
            require_text(value, name)
            if not Path(value).is_absolute():
                raise RecordIntegrityError("config paths must be absolute")
        for name in ("repetitions", "seed", "timeout_seconds", "max_turns", "attempt_usd", "campaign_usd", "retry_allowance"):
            value = getattr(self, name)
            require_quantity(value, name, integral=name in ("repetitions", "seed", "max_turns", "retry_allowance"))
            if value is None or (name not in ("seed", "retry_allowance") and value <= 0):
                raise RecordIntegrityError("invalid configuration quantity")
        if self.retry_allowance not in (0, 1) or self.attempt_usd > self.campaign_usd:
            raise RecordIntegrityError("invalid retry or cost configuration")
        if type(self.command) is not tuple:
            raise RecordIntegrityError("command requires an argv tuple")
        if self.claude_executable is None:
            if not self.command or any(value is not None for value in (self.endpoint, self.model, self.effort, self.thinking_policy)):
                raise RecordIntegrityError("synthetic argv cannot contain Claude configuration")
            for argument in self.command:
                require_text(argument, "command argument", nonempty=False)
                if "\0" in argument:
                    raise RecordIntegrityError("NUL in command")
        else:
            if self.command or type(self.claude_executable) is not str or not Path(self.claude_executable).is_absolute():
                raise RecordIntegrityError("Claude config requires an explicit executable and no argv")
            ClaudeRunner(self.claude_executable, self.endpoint, self.model, self.effort,
                self.thinking_policy, self.max_turns, self.attempt_usd)

    @classmethod
    def from_dict(cls, raw: object) -> CampaignConfig:
        expected = {entry.name for entry in fields(cls)}
        if (type(raw) is not dict or not expected - {"compact_source_commit", "conditions", "study_mode", "producer_commits"} <= set(raw)
                or not set(raw) <= expected):
            raise RecordIntegrityError("missing/unknown campaign config fields")
        payload = dict(raw)
        for name in ("task_ids", "command", "conditions"):
            if name not in payload:
                continue
            if type(payload[name]) is not list:
                raise RecordIntegrityError("config scope and argv must be arrays")
            payload[name] = tuple(payload[name])
        return cls(**payload)

    @property
    def core_study(self) -> bool:
        return (not self.development_study and type(self.task_ids) is tuple and all(type(task) is str for task in self.task_ids)
                and set(self.task_ids) == set(CORE_TASK_IDS))

    @property
    def development_study(self) -> bool:
        return self.study_mode == "development"

    @property
    def interface_diagnostic(self) -> bool:
        return (type(self.task_ids) is tuple and all(type(task) is str for task in self.task_ids)
                and set(self.task_ids) == set(INTERFACE_TASK_IDS))

    @property
    def keyword_diagnostic(self) -> bool:
        return (type(self.task_ids) is tuple and all(type(task) is str for task in self.task_ids)
                and set(self.task_ids) == set(KEYWORD_TASK_IDS) and set(self.conditions) == set(KEYWORD_CONDITIONS))

    @property
    def flag_guidance_diagnostic(self) -> bool:
        return (type(self.task_ids) is tuple and all(type(task) is str for task in self.task_ids)
                and set(self.task_ids) == set(KEYWORD_TASK_IDS) and set(self.conditions) == set(FLAG_GUIDANCE_CONDITIONS))

    @property
    def phase(self) -> str:
        if self.development_study:
            return "canary" if self.task_ids == ("cli-canary",) else "development"
        if self.core_study:
            return "core_study"
        if self.interface_diagnostic:
            return "interface_diagnostic"
        if self.keyword_diagnostic:
            return "keyword_diagnostic"
        if self.flag_guidance_diagnostic:
            return "flag_guidance_diagnostic"
        return "canary" if self.task_ids == ("cli-canary",) else "public_pilot"


@dataclass(frozen=True)
class CorePreparationConsent:
    """Explicit controller-read permission; never permission to launch a model."""

    approval_quote: str
    source_root: str
    source_commit: str
    corpus_objects: Mapping[str, str]
    task_ids: tuple[str, ...]
    output_roots: tuple[str, ...]
    prior_exposure_acknowledged: bool
    action: str = "prepare_core_corpus"
    schema: str = "mdtools.core-preparation-consent/1"

    def __post_init__(self) -> None:
        require_text(self.approval_quote, "explicit preparation approval quote")
        if self.action != "prepare_core_corpus" or self.schema != "mdtools.core-preparation-consent/1":
            raise RecordIntegrityError("unknown preparation consent")
        if (type(self.task_ids) is not tuple or any(type(task) is not str for task in self.task_ids) or
            len(self.task_ids) != len(CORE_TASK_IDS) or set(self.task_ids) != set(CORE_TASK_IDS) or
            self.prior_exposure_acknowledged is not True):
            raise RecordIntegrityError("core preparation requires exact scope and exposure acknowledgment")
        self._validate_locations()

    def _validate_locations(self) -> None:
        if (not isinstance(self.corpus_objects, Mapping) or set(self.corpus_objects) != set(CORPUS_PATHS)):
            raise RecordIntegrityError("explicit corpus object identities required")
        for revision in (self.source_commit, *self.corpus_objects.values()):
            if type(revision) is not str or len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
                raise RecordIntegrityError("full Git object identity required")
        if type(self.output_roots) is not tuple or not self.output_roots:
            raise RecordIntegrityError("explicit private preparation destinations required")
        for location in (self.source_root, *self.output_roots):
            require_text(location, "preparation location")
            if not Path(location).is_absolute() or ".." in Path(location).parts or location == "/":
                raise RecordIntegrityError("invalid preparation location")
        if len(set(self.output_roots)) != len(self.output_roots):
            raise RecordIntegrityError("duplicate preparation destination")
        object.__setattr__(self, "corpus_objects", MappingProxyType(dict(self.corpus_objects)))

    def assert_scope(self, config: CampaignConfig) -> None:
        if (not config.core_study or config.source_root != self.source_root or
                config.output_root not in self.output_roots or set(config.task_ids) != set(self.task_ids)):
            raise RecordIntegrityError("preparation consent does not match source, scope or destination")

    @classmethod
    def from_dict(cls, raw: object) -> CorePreparationConsent:
        if type(raw) is not dict or set(raw) != {entry.name for entry in fields(cls)}:
            raise RecordIntegrityError("missing/unknown preparation consent fields")
        payload = dict(raw)
        for field_name in ("task_ids", "output_roots"):
            if type(payload[field_name]) is not list:
                raise RecordIntegrityError("invalid preparation consent list")
            payload[field_name] = tuple(payload[field_name])
        return cls(**payload)


@dataclass(frozen=True)
class DevelopmentPreparationConsent(CorePreparationConsent):
    """Read consent for a declared exposed subset; never a core-study grant."""

    action: str = "prepare_development_corpus"
    schema: str = "mdtools.development-preparation-consent"

    def __post_init__(self) -> None:
        require_text(self.approval_quote, "explicit preparation approval quote")
        if self.action != "prepare_development_corpus" or self.schema != "mdtools.development-preparation-consent":
            raise RecordIntegrityError("unknown development preparation consent")
        if (type(self.task_ids) is not tuple or not self.task_ids or
                any(type(task) is not str or task not in CORE_TASK_IDS for task in self.task_ids) or
                len(set(self.task_ids)) != len(self.task_ids) or self.prior_exposure_acknowledged is not True):
            raise RecordIntegrityError("development consent requires an exact exposed task subset")
        self._validate_locations()

    def assert_scope(self, config: CampaignConfig) -> None:
        if (not config.development_study or config.source_root != self.source_root or
                config.output_root not in self.output_roots or set(config.task_ids) != set(self.task_ids)):
            raise RecordIntegrityError("development consent does not match source, scope or destination")


def preparation_consent_from_dict(raw: object) -> CorePreparationConsent:
    if type(raw) is dict and raw.get("action") == "prepare_development_corpus":
        return DevelopmentPreparationConsent.from_dict(raw)
    return CorePreparationConsent.from_dict(raw)


@dataclass(frozen=True)
class ExperimentSpec:
    backend: str
    task_sha256: str
    prompt_sha256: str
    input_sha256: Mapping[str, str]
    expected_sha256: str
    command: tuple[str, ...]
    executable_sha256: str
    dependency_lock_sha256: str
    harness_sha256: str
    grader_sha256: str
    condition_sha256: str | None = None
    toolkit_sha256: Mapping[str, str] = field(default_factory=dict)
    support_sha256: Mapping[str, str] = field(default_factory=dict)
    expected_stdout_sha256: str | None = None
    answer_policy_sha256: str | None = None
    grader_version: str = "independent-source/1"
    requested_model: str | None = None
    effort: str | None = None
    thinking_policy: str | None = None
    runner_version: str = "synthetic-argv/1"
    runner_source_sha256: str | None = None
    runner_pin_sha256: str | None = None
    runner_configuration_sha256: str | None = None
    launcher_sha256: str | None = None
    profile_sha256: str | None = None
    limits: Mapping[str, float | int] = field(default_factory=lambda: {"timeout_seconds": 10, "max_turns": 30})
    retry_allowance: int = 1
    statistical_settings: Mapping[str, int] = field(default_factory=lambda: {"seed": 1729, "reps": 10000})
    interpreter: str = "python/3.9.6"
    platform_identity: str = "synthetic-portable"
    locators: Mapping[str, str] = field(default_factory=dict)
    schema: str = SCHEMA
    record: str = "experiment_spec"
    condition_source_commit: str | None = field(default=None, metadata={"omit_if_none": True})
    condition_binary_sha256: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self) -> None:
        if self.backend not in BACKENDS or self.schema != SCHEMA or self.record != "experiment_spec":
            raise RecordIntegrityError("unknown experiment backend/schema")
        if self.condition_source_commit is not None:
            require_git_revision(self.condition_source_commit)
            if self.condition_binary_sha256 is None:
                raise RecordIntegrityError("condition source identity requires its binary identity")
        if self.condition_binary_sha256 is not None:
            require_digest(self.condition_binary_sha256, "condition_binary_sha256")
            if self.condition_sha256 is None:
                raise RecordIntegrityError("condition binary identity requires a bound condition")
        for name in ("task_sha256", "prompt_sha256", "expected_sha256", "executable_sha256",
                     "dependency_lock_sha256", "harness_sha256", "grader_sha256"):
            require_digest(getattr(self, name), name)
        for name in ("condition_sha256", "expected_stdout_sha256", "answer_policy_sha256", "runner_source_sha256",
                     "runner_pin_sha256", "runner_configuration_sha256", "launcher_sha256", "profile_sha256"):
            digest = getattr(self, name)
            if digest is not None:
                require_digest(digest, name)
        for name in ("input_sha256", "support_sha256", "toolkit_sha256"):
            mapping = getattr(self, name)
            if not isinstance(mapping, Mapping):
                raise RecordIntegrityError("experiment digests require mappings")
            frozen = dict(mapping)
            for reference, digest in frozen.items():
                require_artifact_path(reference)
                require_digest(digest, name)
            object.__setattr__(self, name, MappingProxyType(frozen))
        if not self.input_sha256 or set(self.input_sha256) & set(self.support_sha256):
            raise RecordIntegrityError("missing or overlapping experiment inputs")
        if type(self.command) is not tuple or not self.command:
            raise RecordIntegrityError("experiment requires exact command tuple")
        for arg in self.command:
            require_text(arg, "command argument", nonempty=False)
            if "\0" in arg:
                raise RecordIntegrityError("NUL in experiment command")
        if not Path(self.command[0]).is_absolute():
            raise RecordIntegrityError("runner locator must be absolute")
        if type(self.retry_allowance) is not int or self.retry_allowance not in (0, 1):
            raise RecordIntegrityError("experiment retry allowance must be zero or one")
        if not isinstance(self.limits, Mapping) or set(self.limits) != {"timeout_seconds", "max_turns"}:
            raise RecordIntegrityError("closed experiment limits required")
        for name, quantity in self.limits.items():
            require_quantity(quantity, name, integral=name == "max_turns")
            if quantity is None or quantity <= 0:
                raise RecordIntegrityError("positive experiment limits required")
        if not isinstance(self.statistical_settings, Mapping) or set(self.statistical_settings) != {"seed", "reps"}:
            raise RecordIntegrityError("closed statistical settings required")
        for name, quantity in self.statistical_settings.items():
            require_quantity(quantity, name, integral=True)
            if quantity is None or (name == "reps" and quantity == 0):
                raise RecordIntegrityError("invalid statistical settings")
        for name in ("limits", "statistical_settings", "locators"):
            mapping = getattr(self, name)
            if not isinstance(mapping, Mapping):
                raise RecordIntegrityError("experiment requires locator/settings mapping")
            object.__setattr__(self, name, MappingProxyType(dict(mapping)))
        for name, locator in self.locators.items():
            require_text(name, "locator name")
            require_text(locator, "locator")
        for name in ("grader_version", "runner_version", "interpreter", "platform_identity"):
            require_text(getattr(self, name), name)
        for name in ("requested_model", "effort", "thinking_policy"):
            if getattr(self, name) is not None:
                require_text(getattr(self, name), name)
        if self.answer_policy_sha256 is None:
            raise RecordIntegrityError("complete answer policy identity required")
        if self.backend == "claude_cli" and any(getattr(self, name) is None for name in
            ("requested_model", "thinking_policy", "runner_source_sha256", "runner_pin_sha256", "runner_configuration_sha256", "launcher_sha256", "profile_sha256", "condition_sha256")):
            raise RecordIntegrityError("complete live runner/condition identity required")

    @property
    def identity(self) -> str:
        content = record_dict(self)
        content.pop("locators")
        # Executable bytes bind the runner; argv after argv[0] still binds its
        # behavior. Relocating the same regular executable is identity-neutral.
        content["command"] = ["@runner", *self.command[1:]]
        return sha256_text(canonical_json(content))

    @classmethod
    def from_dict(cls, raw: object) -> ExperimentSpec:
        expected = {f.name for f in fields(cls)}
        optional = {f.name for f in fields(cls) if f.metadata.get("omit_if_none")}
        if type(raw) is not dict or not expected - optional <= set(raw) <= expected or type(raw.get("command")) is not list:
            raise RecordIntegrityError("missing/unknown experiment fields")
        payload = dict(raw)
        payload["command"] = tuple(payload["command"])
        return cls(**payload)

    def assert_same_identity(self, other: ExperimentSpec) -> None:
        if not isinstance(other, ExperimentSpec) or self.identity != other.identity:
            raise RecordIntegrityError("changed experiment content; new experiment required")


@dataclass(frozen=True)
class CampaignSpec:
    """Checked aggregate of one model's task/condition specifications.

    Schedule entries name trials, never attempts. Relocation is neutral only
    where the constituent ExperimentSpec already declares a locator.
    """

    members: Mapping[str, ExperimentSpec]
    schedule: tuple[tuple[str, str, int], ...]
    prefix_length: int = 0
    grant_usd: float | None = None
    reservation_usd: float | None = None
    core_study: bool = False
    schema: str = SCHEMA
    record: str = "campaign_spec"
    study_mode: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != "campaign_spec" or type(self.core_study) is not bool:
            raise RecordIntegrityError("unknown campaign schema")
        if self.study_mode not in (None, "development") or (self.core_study and self.development_study):
            raise RecordIntegrityError("invalid development campaign mode")
        if not isinstance(self.members, Mapping) or not self.members:
            raise RecordIntegrityError("campaign requires checked members")
        members = dict(self.members)
        models = set()
        statistics = set()
        for name, spec in members.items():
            require_artifact_path(name)
            if not isinstance(spec, ExperimentSpec):
                raise RecordIntegrityError("campaign member requires ExperimentSpec")
            models.add((spec.backend, spec.requested_model, spec.effort, spec.thinking_policy))
            statistics.add(canonical_json(record_dict(spec.statistical_settings)))
        if len(models) != 1:
            raise RecordIntegrityError("campaign cannot pool models/configurations")
        if len(statistics) != 1:
            raise RecordIntegrityError("campaign requires common statistical settings")
        if type(self.schedule) is not tuple or not self.schedule or any(type(entry) is not tuple for entry in self.schedule):
            raise RecordIntegrityError("empty or malformed campaign schedule")
        used = set()
        for entry in self.schedule:
            if type(entry) is not tuple or len(entry) != 3:
                raise RecordIntegrityError("malformed scheduled trial")
            task, condition, repetition = entry
            AttemptKey("0" * 64, task, condition, repetition, 0)
            used.add(self.member_name(task, condition))
        if len(set(self.schedule)) != len(self.schedule):
            raise RecordIntegrityError("duplicate campaign schedule")
        if used != set(members):
            raise RecordIntegrityError("schedule/member mismatch")
        tasks = {entry[0] for entry in self.schedule}
        repetitions = {entry[2] for entry in self.schedule}
        conditions = self.conditions
        if (conditions == DEVELOPMENT_CONDITIONS) != self.development_study:
            raise RecordIntegrityError("development roles require explicit campaign mode")
        if self.development_study:
            if (not (tasks <= set(CORE_TASK_IDS) or tasks == {"cli-canary"}) or self.prefix_length != 0 or
                    any(member.retry_allowance != 0 for member in members.values())):
                raise RecordIntegrityError("development campaign requires declared tasks and zero retries")
            for role in conditions:
                selected = [members[self.member_name(task, role)] for task in tasks]
                sources = {member.condition_source_commit for member in selected}
                binaries = {member.condition_binary_sha256 for member in selected}
                identities = {member.condition_sha256 for member in selected}
                if None in sources or None in binaries or None in identities or len(sources) != 1 or len(binaries) != 1 or len(identities) != 1:
                    raise RecordIntegrityError("development role requires one explicit producer across tasks")
        width = len(conditions)
        if sorted(repetitions) != list(range(len(repetitions))) or set(self.schedule) != {
                (task, condition, repetition) for task in tasks for condition in conditions for repetition in repetitions}:
            raise RecordIntegrityError("campaign requires complete task/condition/repetition schedule")
        if any(len({(entry[0], entry[2]) for entry in self.schedule[index:index + width]}) != 1
               for index in range(0, len(self.schedule), width)):
            raise RecordIntegrityError("condition order must stay inside serial trial blocks")
        shared_runtime = ("executable_sha256", "dependency_lock_sha256", "harness_sha256", "grader_sha256",
            "grader_version", "toolkit_sha256", "runner_version", "runner_source_sha256", "runner_pin_sha256",
            "runner_configuration_sha256", "launcher_sha256", "profile_sha256", "limits", "retry_allowance",
            "interpreter", "platform_identity")
        for field_name in shared_runtime:
            if len({canonical_json(record_dict(getattr(member, field_name))) for member in members.values()}) != 1:
                raise RecordIntegrityError("campaign shared runtime mismatch: " + field_name)
        if len({member.command[1:] for member in members.values()}) != 1:
            raise RecordIntegrityError("campaign shared runner arguments mismatch")
        for task in tasks:
            group = [members[self.member_name(task, condition)] for condition in conditions]
            if conditions == FLAG_GUIDANCE_CONDITIONS:
                if (any(member.condition_source_commit is None or member.condition_binary_sha256 is None for member in group) or
                        len({(member.condition_source_commit, member.condition_binary_sha256) for member in group}) != 1 or
                        len({member.prompt_sha256 for member in group}) != 2):
                    raise RecordIntegrityError("flag guidance requires one producer and distinct reference prompts")
            for field_name in ("task_sha256", "input_sha256", "support_sha256", "expected_sha256",
                               "expected_stdout_sha256", "answer_policy_sha256"):
                if len({canonical_json(record_dict(getattr(member, field_name))) for member in group}) != 1:
                    raise RecordIntegrityError("campaign shared task contract mismatch: " + field_name)
        if type(self.prefix_length) is not int or not 0 <= self.prefix_length <= len(self.schedule):
            raise RecordIntegrityError("invalid prefix length")
        for name in ("grant_usd", "reservation_usd"):
            require_quantity(getattr(self, name), name)
        if (self.grant_usd is None) != (self.reservation_usd is None):
            raise RecordIntegrityError("budget requires grant and per-attempt reservation")
        if self.core_study:
            expected = {(task, condition, repetition) for task in CORE_TASK_IDS
                        for condition in conditions for repetition in range(5)}
            prefix = {(task, condition, 0) for task in ("T14", "T23") for condition in conditions}
            if set(self.schedule) != expected or self.prefix_length != len(prefix) or set(self.schedule[:len(prefix)]) != prefix:
                raise RecordIntegrityError(f"core study requires all {len(expected)} selected trials and {len(prefix)}-entry contract prefix")
        object.__setattr__(self, "members", MappingProxyType(members))

    @property
    def conditions(self) -> tuple[str, ...]:
        return selected_conditions(tuple(dict.fromkeys(entry[1] for entry in self.schedule)))

    @property
    def development_study(self) -> bool:
        return self.study_mode == "development"

    @property
    def producer_commits(self) -> Mapping[str, str]:
        if not self.development_study:
            return MappingProxyType({})
        return producer_bindings({condition: self.members[self.member_name(self.schedule[0][0], condition)].condition_source_commit
                                  for condition in self.conditions})

    @staticmethod
    def member_name(task_id: str, condition: str) -> str:
        require_artifact_path(task_id)
        return task_id + "/" + condition

    @cached_property
    def identity(self) -> str:
        content = {"schema": self.schema, "record": self.record,
            "members": {name: spec.identity for name, spec in self.members.items()},
            "schedule": self.schedule, "prefix_length": self.prefix_length,
            "grant_usd": self.grant_usd, "reservation_usd": self.reservation_usd,
            "core_study": self.core_study}
        if self.study_mode is not None:
            content["study_mode"] = self.study_mode
        return sha256_text(canonical_json(content))

    def retry_allowance(self, trial: tuple[str, str, str, int]) -> int:
        self.assert_trial(trial)
        entry = trial[1:]
        return 0 if entry in self.schedule[:self.prefix_length] else self.members[self.member_name(*entry[:2])].retry_allowance

    def assert_trial(self, trial: tuple[str, str, str, int]) -> None:
        if type(trial) is not tuple or len(trial) != 4 or trial[0] != self.identity or trial[1:] not in self.schedule:
            raise RecordIntegrityError("foreign/unscheduled campaign trial")

    def assert_member(self, key: AttemptKey, spec: ExperimentSpec) -> None:
        self.assert_trial(key.trial)
        self.members[self.member_name(key.task_id, key.condition)].assert_same_identity(spec)

    @classmethod
    def from_dict(cls, raw: object) -> CampaignSpec:
        expected = {f.name for f in fields(cls)}
        if type(raw) is not dict or not expected - {"study_mode"} <= set(raw) <= expected or type(raw.get("members")) is not dict or type(raw.get("schedule")) is not list:
            raise RecordIntegrityError("missing/unknown campaign fields")
        payload = dict(raw)
        payload["members"] = {name: ExperimentSpec.from_dict(spec) for name, spec in payload["members"].items()}
        if any(type(entry) is not list for entry in payload["schedule"]):
            raise RecordIntegrityError("malformed campaign schedule")
        payload["schedule"] = tuple(tuple(entry) for entry in payload["schedule"])
        return cls(**payload)


def serial_schedule(task_ids: tuple[str, ...], *, repetitions: int = 5,
                    seed: int = 1729, core_study: bool = False,
                    conditions: tuple[str, ...] = CONDITIONS) -> tuple[tuple[str, str, int], ...]:
    """Freeze randomized condition order within task/repetition blocks."""
    if type(task_ids) is not tuple or not task_ids or any(type(task) is not str for task in task_ids) or len(set(task_ids)) != len(task_ids):
        raise RecordIntegrityError("unique task IDs required")
    if type(repetitions) is not int or repetitions <= 0 or type(seed) is not int or seed < 0:
        raise RecordIntegrityError("invalid schedule settings")
    conditions = selected_conditions(conditions)
    for task_id in task_ids:
        require_artifact_path(task_id)
    blocks = [(task, repetition) for repetition in range(repetitions) for task in task_ids]
    if core_study:
        if set(task_ids) != set(CORE_TASK_IDS) or repetitions != 5:
            raise RecordIntegrityError("core study needs 24 tasks and five repetitions")
        prefix = [("T14", 0), ("T23", 0)]
        blocks = prefix + [block for block in blocks if block not in prefix]
    rng = random.Random(seed)
    schedule = []
    for task, repetition in blocks:
        order = list(conditions)
        rng.shuffle(order)
        schedule.extend((task, condition, repetition) for condition in order)
    return tuple(schedule)


@dataclass(frozen=True)
class LiveRunGrant:
    """Explicit operator-owned authority; an experiment spec is not consent.

    Every field is required. This record must only be constructed from an
    explicit scoped user grant, never inferred from saved results or defaults.
    """

    experiment_id: str
    model: str
    effort: str | None
    thinking_policy: str
    phase: str
    task_ids: tuple[str, ...]
    conditions: tuple[str, ...]
    repetitions: tuple[int, ...]
    timeout_seconds: float
    max_turns: int
    attempt_usd: float
    campaign_usd: float
    max_attempts: int
    core_contract_risk_acknowledged: bool
    prerequisite_experiment_id: str | None

    def __post_init__(self) -> None:
        require_digest(self.experiment_id, "granted experiment")
        require_text(self.model, "granted model")
        require_text(self.thinking_policy, "granted thinking policy")
        if self.effort is not None:
            require_text(self.effort, "granted effort")
        if self.phase not in ("canary", "public_pilot", "core_study", "prompt_comparison", "interface_diagnostic", "keyword_diagnostic", "flag_guidance_diagnostic", "development"):
            raise RecordIntegrityError("unknown live phase")
        if type(self.task_ids) is not tuple or not self.task_ids or any(type(task) is not str for task in self.task_ids) or len(set(self.task_ids)) != len(self.task_ids):
            raise RecordIntegrityError("explicit granted task IDs required")
        for task in self.task_ids:
            require_artifact_path(task)
        selected_conditions(self.conditions)
        if selected_conditions(self.conditions) == DEVELOPMENT_CONDITIONS and self.phase not in ("canary", "development"):
            raise RecordIntegrityError("development roles require their own live phase")
        if self.phase == "development" and selected_conditions(self.conditions) != DEVELOPMENT_CONDITIONS:
            raise RecordIntegrityError("development phase requires its paired roles")
        if self.phase == "prompt_comparison" and set(self.conditions) != set(CONDITIONS):
            raise RecordIntegrityError("prompt comparison requires its three-condition design")
        if type(self.repetitions) is not tuple or not self.repetitions:
            raise RecordIntegrityError("explicit granted repetitions required")
        for repetition in self.repetitions:
            if type(repetition) is not int or repetition < 0:
                raise RecordIntegrityError("invalid granted repetition")
        if len(set(self.repetitions)) != len(self.repetitions):
            raise RecordIntegrityError("duplicate granted repetition")
        for name in ("timeout_seconds", "max_turns", "attempt_usd", "campaign_usd", "max_attempts"):
            quantity = getattr(self, name)
            require_quantity(quantity, name, integral=name in ("max_turns", "max_attempts"))
            if quantity is None or quantity <= 0:
                raise RecordIntegrityError("positive explicit grant limits required")
        if self.attempt_usd > self.campaign_usd or type(self.core_contract_risk_acknowledged) is not bool:
            raise RecordIntegrityError("invalid live grant limits/acknowledgment")
        if self.prerequisite_experiment_id is not None:
            require_digest(self.prerequisite_experiment_id, "prerequisite experiment")
        if (self.phase == "canary") != (self.prerequisite_experiment_id is None):
            raise RecordIntegrityError("live phase requires its separate prerequisite experiment")

    def assert_scope(self, spec: CampaignSpec) -> None:
        if not isinstance(spec, CampaignSpec) or self.experiment_id != spec.identity:
            raise RecordIntegrityError("live grant does not match campaign identity")
        if any(member.backend != "claude_cli" or (member.requested_model, member.effort, member.thinking_policy) !=
               (self.model, self.effort, self.thinking_policy) or dict(member.limits) !=
               {"timeout_seconds": self.timeout_seconds, "max_turns": self.max_turns}
               for member in spec.members.values()):
            raise RecordIntegrityError("live grant model/configuration/limits mismatch")
        if spec.grant_usd != self.campaign_usd or spec.reservation_usd != self.attempt_usd:
            raise RecordIntegrityError("live grant budget/reservation mismatch")
        schedule = {(task, condition, repetition) for task in self.task_ids
                    for condition in self.conditions for repetition in self.repetitions}
        if set(spec.schedule) != schedule:
            raise RecordIntegrityError("live grant trial scope mismatch")
        core_ids = set(CORE_TASK_IDS)
        if spec.development_study:
            expected_phase = "canary" if set(self.task_ids) == {"cli-canary"} else "development"
            if self.phase != expected_phase:
                raise RecordIntegrityError("development grant phase mismatch")
        elif self.phase == "development":
            raise RecordIntegrityError("development grant requires a development campaign")
        if self.phase == "canary":
            if len(self.task_ids) != 1 or set(self.task_ids) & core_ids or self.repetitions != (0,) or self.max_attempts != len(self.conditions) or spec.core_study or any(member.retry_allowance != 0 for member in spec.members.values()):
                raise RecordIntegrityError("canary grant requires one synthetic trial per condition and zero retries")
        elif self.phase in ("public_pilot", "prompt_comparison"):
            if set(self.task_ids) != {"T1", "T2", "T10"} or self.repetitions != (0,) or spec.core_study:
                raise RecordIntegrityError("public pilot grant requires exactly T1/T2/T10 across its selected conditions")
            if self.phase == "prompt_comparison" and (self.max_attempts != 9 or any(member.retry_allowance != 0 for member in spec.members.values())):
                raise RecordIntegrityError("prompt comparison requires nine trials and zero retries per profile")
        elif self.phase == "interface_diagnostic":
            if (set(self.task_ids) != set(INTERFACE_TASK_IDS) or set(self.conditions) != set(INTERFACE_CONDITIONS) or
                    self.repetitions != (0,) or self.max_attempts != len(INTERFACE_TASK_IDS) * len(INTERFACE_CONDITIONS) or
                    spec.core_study or any(member.retry_allowance != 0 for member in spec.members.values())):
                raise RecordIntegrityError("interface diagnostic grant requires the complete public zero-retry grid")
        elif self.phase in ("keyword_diagnostic", "flag_guidance_diagnostic"):
            inventory = KEYWORD_CONDITIONS if self.phase == "keyword_diagnostic" else FLAG_GUIDANCE_CONDITIONS
            if (set(self.task_ids) != set(KEYWORD_TASK_IDS) or set(self.conditions) != set(inventory) or
                    self.repetitions != (0, 1) or self.max_attempts != 2 * len(KEYWORD_TASK_IDS) * len(inventory) or
                    spec.core_study or any(member.retry_allowance != 0 for member in spec.members.values())):
                raise RecordIntegrityError("grammar diagnostic grant requires the complete public zero-retry grid")
        elif self.phase == "development":
            if (not set(self.task_ids) <= core_ids or spec.conditions != DEVELOPMENT_CONDITIONS or
                    self.repetitions != tuple(range(len(self.repetitions))) or
                    self.max_attempts != len(spec.schedule) or any(member.retry_allowance != 0 for member in spec.members.values())):
                raise RecordIntegrityError("development grant requires its exact zero-retry grid")
        elif self.phase == "core_study":
            if not spec.core_study or set(self.task_ids) != core_ids or self.repetitions != tuple(range(5)) or not self.core_contract_risk_acknowledged:
                raise RecordIntegrityError("core grant requires all selected core trials and explicit T14/T23 contract-risk acknowledgment")
        maximum = len(spec.schedule) + sum(spec.retry_allowance((spec.identity, *entry)) for entry in spec.schedule)
        if self.max_attempts > maximum:
            raise RecordIntegrityError("grant attempts exceed frozen retry policy")

    @property
    def identity(self) -> str:
        return sha256_text(canonical_json(record_dict(self)))

    @classmethod
    def from_dict(cls, raw: object) -> LiveRunGrant:
        if type(raw) is not dict or set(raw) != {f.name for f in fields(cls)}:
            raise RecordIntegrityError("missing/unknown live grant evidence fields")
        payload = dict(raw)
        for name in ("task_ids", "conditions", "repetitions"):
            if type(payload[name]) is not list:
                raise RecordIntegrityError("malformed live grant scope evidence")
            payload[name] = tuple(payload[name])
        return cls(**payload)


def paired_prompt_schedule(campaign: CampaignSpec, seed: int) -> tuple[tuple[str, str, str, int], ...]:
    """Keep child order intact and counterbalance adjacent profile pairs."""
    if type(seed) is not int or seed < 0:
        raise RecordIntegrityError("invalid comparison seed")
    rng = random.Random(seed)
    conditions = list(CONDITIONS)
    rng.shuffle(conditions)
    offset = rng.randrange(2)
    first = [0] * len(campaign.schedule)
    for condition_index, condition in enumerate(conditions):
        positions = [index for index, entry in enumerate(campaign.schedule) if entry[1] == condition]
        order = [(index + offset + condition_index) % 2 for index in range(len(positions))]
        rng.shuffle(order)
        for index, leading in zip(positions, order):
            first[index] = leading
    profiles = ("full_help", "discovery")
    return tuple((profiles[side], *entry) for entry, leading in zip(campaign.schedule, first)
                 for side in (leading, 1 - leading))


@dataclass(frozen=True)
class PromptComparisonSpec:
    """A public diagnostic links campaigns; it never merges their identities."""
    campaigns: Mapping[str, CampaignSpec]
    seed: int
    schedule: tuple[tuple[str, str, str, int], ...]
    analysis: str = "paired-public-diagnostic/1"

    def __post_init__(self) -> None:
        if not isinstance(self.campaigns, Mapping) or set(self.campaigns) != {"full_help", "discovery"} or any(
                not isinstance(child, CampaignSpec) for child in self.campaigns.values()):
            raise RecordIntegrityError("comparison requires exactly two profile campaigns")
        if type(self.schedule) is not tuple or any(type(entry) is not tuple or len(entry) != 4 for entry in self.schedule):
            raise RecordIntegrityError("invalid paired schedule shape")
        for profile, task, condition, repetition in self.schedule:
            if profile not in self.campaigns:
                raise RecordIntegrityError("unknown scheduled profile")
            AttemptKey(self.campaigns[profile].identity, task, condition, repetition, 0)
        left, right = self.campaigns["full_help"], self.campaigns["discovery"]
        required = {(task, condition, 0) for task in ("T1", "T2", "T10") for condition in CONDITIONS}
        if any(child.core_study or child.prefix_length != 0 or set(child.schedule) != required or
               any(member.retry_allowance != 0 for member in child.members.values()) for child in (left, right)):
            raise RecordIntegrityError("comparison requires nine public zero-retry trials per profile")
        if (left.schedule, left.grant_usd, left.reservation_usd) != (right.schedule, right.grant_usd, right.reservation_usd):
            raise RecordIntegrityError("non-prompt campaign differences")
        for name, member in left.members.items():
            other = right.members[name]
            if replace(member, prompt_sha256=other.prompt_sha256).identity != other.identity:
                raise RecordIntegrityError("non-prompt member differences")
            if name.endswith("/no-md"):
                if member.prompt_sha256 != other.prompt_sha256:
                    raise RecordIntegrityError("no-md control prompts differ")
            elif member.prompt_sha256 == other.prompt_sha256:
                raise RecordIntegrityError("md guidance treatment is absent")
        if self.analysis != "paired-public-diagnostic/1" or self.schedule != paired_prompt_schedule(left, self.seed):
            raise RecordIntegrityError("changed comparison schedule or analysis")
        object.__setattr__(self, "campaigns", MappingProxyType(dict(self.campaigns)))

    @classmethod
    def create(cls, campaigns: Mapping[str, CampaignSpec], *, seed: int) -> PromptComparisonSpec:
        if "full_help" not in campaigns:
            raise RecordIntegrityError("missing full-help control")
        return cls(campaigns, seed, paired_prompt_schedule(campaigns["full_help"], seed))

    @property
    def identity(self) -> str:
        return sha256_text(canonical_json({"campaigns": {name: child.identity for name, child in self.campaigns.items()},
            "seed": self.seed, "schedule": self.schedule, "analysis": self.analysis}))

    @classmethod
    def from_dict(cls, raw: object) -> PromptComparisonSpec:
        if type(raw) is not dict or set(raw) != {entry.name for entry in fields(cls)} or type(raw["campaigns"]) is not dict or type(raw["schedule"]) is not list:
            raise RecordIntegrityError("missing/unknown comparison fields")
        if any(type(entry) is not list for entry in raw["schedule"]):
            raise RecordIntegrityError("invalid comparison schedule entries")
        return cls({name: CampaignSpec.from_dict(child) for name, child in raw["campaigns"].items()},
            raw["seed"], tuple(tuple(entry) for entry in raw["schedule"]), raw["analysis"])
