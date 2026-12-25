"""H content hashing intent, adapted to validated content identities."""

from dataclasses import replace

import pytest
from bench.manifest import ExperimentSpec, sha256_text
from bench.trial_records import RecordIntegrityError, record_dict


def synthetic_spec() -> ExperimentSpec:
    digest = sha256_text
    return ExperimentSpec("synthetic", digest("task"), digest("prompt"), {"input.md": digest("input")},
        digest("expected"), ("/synthetic/python", "-c", "pass"), digest("binary"), digest("lock"), digest("harness"), digest("grader"),
        answer_policy_sha256=digest("answer"))


def test_development_grant_cannot_be_relabelled_as_core_or_public() -> None:
    from bench.manifest import CampaignSpec, DEVELOPMENT_CONDITIONS, LiveRunGrant, serial_schedule
    digest = sha256_text("synthetic-live-boundary")
    member = replace(synthetic_spec(), backend="claude_cli", requested_model="synthetic-live-model",
        thinking_policy="disabled", runner_source_sha256=digest, runner_pin_sha256=digest,
        runner_configuration_sha256=digest, launcher_sha256=digest, profile_sha256=digest,
        condition_sha256=digest, condition_source_commit="1"*40, condition_binary_sha256=digest,
        retry_allowance=0)
    tasks = ("T9", "T22")
    members = {f"{task}/{role}": replace(member, task_sha256=sha256_text(task),
        condition_source_commit=("1" if role == "baseline" else "2")*40)
        for task in tasks for role in DEVELOPMENT_CONDITIONS}
    spec = CampaignSpec(members, serial_schedule(tasks, repetitions=2, conditions=DEVELOPMENT_CONDITIONS),
        grant_usd=2, reservation_usd=0.1, study_mode="development")
    grant = LiveRunGrant(spec.identity, "synthetic-live-model", None, "disabled", "development",
        tasks, DEVELOPMENT_CONDITIONS, (0, 1), 10, 30, 0.1, 2, 8, False, sha256_text("prior"))
    grant.assert_scope(spec)
    assert CampaignSpec.from_dict(record_dict(spec)).identity == spec.identity
    for phase in ("core_study", "public_pilot", "prompt_comparison"):
        with pytest.raises(RecordIntegrityError, match="development"):
            replace(grant, phase=phase)
    for changes in ({"max_attempts": 7}, {"repetitions": (1, 0)}):
        with pytest.raises(RecordIntegrityError, match="development grant"):
            replace(grant, **changes).assert_scope(spec)
    with pytest.raises(RecordIntegrityError, match="development"):
        replace(spec, study_mode=None)
    with pytest.raises(RecordIntegrityError, match="development"):
        replace(spec, prefix_length=2)


def test_prior_campaign_serialization_omits_development_mode() -> None:
    from bench.manifest import CampaignSpec, serial_schedule
    from bench.trial_records import CONDITIONS
    spec = CampaignSpec({f"T1/{name}": synthetic_spec() for name in CONDITIONS},
                        serial_schedule(("T1",), repetitions=1))
    raw = record_dict(spec)
    assert "study_mode" not in raw
    assert CampaignSpec.from_dict(raw).identity == spec.identity
    assert dict(spec.producer_commits) == {}


def test_condition_and_toolkit_content_bind_synthetic_identity() -> None:
    spec = synthetic_spec()
    bound = replace(spec, condition_sha256=sha256_text("condition"), toolkit_sha256={"cat": sha256_text("cat-bytes")})
    assert spec.identity != bound.identity
    assert bound.task_sha256 == spec.task_sha256
    assert bound.harness_sha256 == spec.harness_sha256
    assert bound.grader_sha256 == spec.grader_sha256
    assert replace(bound, toolkit_sha256={"cat": sha256_text("changed")}).identity != bound.identity


def test_producer_build_identity_is_frozen_without_relabeling_older_specs() -> None:
    spec = synthetic_spec()
    previous = record_dict(spec)
    assert "condition_source_commit" not in previous
    assert "condition_binary_sha256" not in previous
    assert ExperimentSpec.from_dict(previous).identity == spec.identity
    bound = replace(spec, condition_sha256=sha256_text("condition"), condition_source_commit="1" * 40,
                    condition_binary_sha256=sha256_text("md"))
    assert ExperimentSpec.from_dict(record_dict(bound)) == bound
    assert replace(bound, condition_source_commit="2" * 40).identity != bound.identity
    assert replace(bound, condition_binary_sha256=sha256_text("other-md")).identity != bound.identity


def test_identity_is_content_not_path() -> None:
    spec = synthetic_spec()
    moved = replace(spec, command=("/relocated/python", *spec.command[1:]), locators={"runner": "/relocated/python"})
    spec.assert_same_identity(moved)
    assert ExperimentSpec.from_dict(record_dict(moved)) == moved
    with pytest.raises(RecordIntegrityError, match="changed experiment"):
        spec.assert_same_identity(replace(moved, executable_sha256=sha256_text("changed")))


@pytest.mark.parametrize("field", ["task_sha256", "prompt_sha256", "harness_sha256", "grader_sha256", "expected_sha256", "dependency_lock_sha256", "answer_policy_sha256", "runner_configuration_sha256"])
def test_changed_content_refuses_resume(field: str) -> None:
    spec = synthetic_spec()
    with pytest.raises(RecordIntegrityError, match="changed experiment"):
        spec.assert_same_identity(replace(spec, **{field: sha256_text("different")}))


@pytest.mark.parametrize("updates", [{"schema": "old"}, {"task_sha256": "task"}, {"retry_allowance": True},
    {"limits": {"timeout_seconds": -1, "max_turns": 30}}, {"limits": {"timeout_seconds": 10, "max_turns": True}},
    {"input_sha256": {}}, {"answer_policy_sha256": None}, {"backend": "claude_cli"}])
def test_incomplete_or_malformed_identity_is_rejected(updates: dict[str, object]) -> None:
    with pytest.raises(RecordIntegrityError):
        replace(synthetic_spec(), **updates)


def test_one_model_identity_binds_explicit_thinking_policy_without_required_effort() -> None:
    # Identity mechanics only: no configuration viability or paid admission.
    digest = sha256_text("synthetic-live-configuration-identity")
    haiku = replace(synthetic_spec(), backend="claude_cli", requested_model="claude-haiku-4-5-20251001",
        effort=None, thinking_policy="manual-thinking-policy-explicitly-frozen-by-controller",
        runner_source_sha256=digest, runner_pin_sha256=digest, runner_configuration_sha256=digest,
        launcher_sha256=digest, profile_sha256=digest, condition_sha256=digest)
    assert haiku.effort is None
    assert ExperimentSpec.from_dict(record_dict(haiku)) == haiku
    sonnet = replace(haiku, requested_model="claude-sonnet-5", effort="high", thinking_policy="adaptive-effort")
    assert sonnet.identity != haiku.identity
    assert replace(haiku, thinking_policy="thinking-disabled").identity != haiku.identity
    with pytest.raises(RecordIntegrityError):
        replace(haiku, thinking_policy=None)


def test_selected_condition_grid() -> None:
    from bench.manifest import CORE_TASK_IDS, CampaignSpec, serial_schedule
    conditions = ("no-md", "original-md")
    schedule = serial_schedule(CORE_TASK_IDS, core_study=True, conditions=conditions)
    members = {f"{task}/{condition}": replace(synthetic_spec(), task_sha256=sha256_text(task))
               for task in CORE_TASK_IDS for condition in conditions}
    spec = CampaignSpec(members, schedule, prefix_length=4, core_study=True)
    assert spec.conditions == conditions and len(schedule) == 240
    assert set(schedule[:4]) == {(task, condition, 0) for task in ("T14", "T23") for condition in conditions}
    assert all(len({(task, repetition) for task, _, repetition in schedule[index:index+2]}) == 1
               for index in range(0, len(schedule), 2))
    assert CampaignSpec.from_dict(record_dict(spec)).identity == spec.identity
    for change in ({"schedule": schedule[:-1]}, {"prefix_length": 6}):
        with pytest.raises(RecordIntegrityError):
            replace(spec, **change)
    with pytest.raises(RecordIntegrityError):
        serial_schedule(CORE_TASK_IDS, core_study=True, conditions=("no-md", "original-md", "legacy"))


@pytest.mark.parametrize("field,changed", [
    ("task_sha256", sha256_text("changed")),
    ("expected_sha256", sha256_text("changed")),
    ("input_sha256", {"input.md": sha256_text("changed")}),
    ("support_sha256", {"support.md": sha256_text("changed")}),
    ("answer_policy_sha256", sha256_text("changed")),
    ("grader_sha256", sha256_text("changed")),
    ("toolkit_sha256", {"cat": sha256_text("changed")}),
    ("limits", {"timeout_seconds": 15, "max_turns": 30}),
    ("runner_configuration_sha256", sha256_text("changed")),
])
def test_baseline_rejects_cross_arm_contract_or_runtime_drift(field: str, changed: object) -> None:
    from bench.manifest import CampaignSpec
    first = synthetic_spec()
    other = replace(first, **{field: changed})
    for conditions in (("no-md", "legacy", "current-compact"), ("no-md", "original-md")):
        members = {f"task/{condition}": first for condition in conditions}
        members[f"task/{conditions[-1]}"] = other
        with pytest.raises(RecordIntegrityError, match="shared"):
            CampaignSpec(members, tuple(("task", condition, 0) for condition in conditions))


def test_baseline_allows_only_declared_producer_and_prompt_differences() -> None:
    from bench.manifest import CampaignSpec
    first = synthetic_spec()
    other = replace(first, prompt_sha256=sha256_text("original reference"),
                    condition_sha256=sha256_text("original producer"))
    spec = CampaignSpec({"task/no-md": first, "task/original-md": other},
                        (("task", "original-md", 0), ("task", "no-md", 0)))
    assert spec.conditions == ("no-md", "original-md")


def test_original_compact_core_grid_and_inventory_boundaries() -> None:
    from itertools import permutations
    from bench.manifest import CORE_TASK_IDS, CampaignSpec, selected_conditions, serial_schedule
    from bench.trial_records import CONDITIONS
    conditions = ("no-md", "original-md", "current-compact")
    for requested in permutations(conditions):
        assert selected_conditions(requested) == conditions
    schedule = serial_schedule(CORE_TASK_IDS, core_study=True, conditions=conditions)
    members = {f"{task}/{condition}": replace(synthetic_spec(), task_sha256=sha256_text(task))
               for task in CORE_TASK_IDS for condition in conditions}
    spec = CampaignSpec(members, schedule, prefix_length=6, core_study=True)
    assert len(members) == 72 and len(schedule) == len(set(schedule)) == 360
    assert set(schedule) == {(task, condition, repetition) for task in CORE_TASK_IDS
                             for condition in conditions for repetition in range(5)}
    assert set(schedule[:6]) == {(task, condition, 0) for task in ("T14", "T23") for condition in conditions}
    assert all(len({(task, repetition) for task, _, repetition in schedule[index:index + 3]}) == 1
               for index in range(0, len(schedule), 3))
    assert serial_schedule(CORE_TASK_IDS, core_study=True, conditions=conditions) == schedule
    assert CampaignSpec.from_dict(record_dict(spec)).identity == spec.identity
    for invalid in ((), (*conditions, "legacy"), (*conditions, "no-md"),
                    ("original-md", "current-compact"), ("no-md", "unknown")):
        with pytest.raises(RecordIntegrityError, match="conditions"):
            selected_conditions(invalid)
    for change in ({"schedule": schedule[:-1]}, {"prefix_length": 4}):
        with pytest.raises(RecordIntegrityError):
            replace(spec, **change)
    for field in ("task_sha256", "grader_sha256", "expected_sha256", "runner_configuration_sha256"):
        changed = dict(members)
        changed["T1/current-compact"] = replace(changed["T1/current-compact"], **{field: sha256_text("changed")})
        with pytest.raises(RecordIntegrityError, match="shared"):
            replace(spec, members=changed)
    assert CONDITIONS == ("no-md", "legacy", "current-compact")
    assert selected_conditions(CONDITIONS) == CONDITIONS
    assert selected_conditions(("no-md", "original-md")) == ("no-md", "original-md")


def test_interface_diagnostic_grid_is_separate_from_core_and_existing_defaults() -> None:
    from bench.manifest import CampaignSpec, selected_conditions, serial_schedule
    from bench.trial_records import CONDITIONS
    conditions = ("original-md", "current-compact", "redesigned")
    tasks = ("public-tasks", "public-links", "public-frontmatter", "public-checkbox",
             "public-section-replacement", "public-toml-field")
    assert selected_conditions(tuple(reversed(conditions))) == conditions
    schedule = serial_schedule(tasks, repetitions=1, seed=1729, conditions=conditions)
    members = {f"{task}/{condition}": replace(synthetic_spec(), task_sha256=sha256_text(task))
               for task in tasks for condition in conditions}
    spec = CampaignSpec(members, schedule)
    assert len(spec.schedule) == len(set(spec.schedule)) == 18
    assert spec.conditions == conditions and not spec.core_study and spec.prefix_length == 0
    assert set(spec.schedule) == {(task, condition, 0) for task in tasks for condition in conditions}
    assert CONDITIONS == ("no-md", "legacy", "current-compact")
    with pytest.raises(RecordIntegrityError, match="conditions"):
        selected_conditions((*conditions, "no-md"))


def test_flag_guidance_grid_has_two_conditions_and_matched_pairs() -> None:
    from bench.manifest import serial_schedule
    conditions = ("long-flags", "short-flags")
    tasks = ("grammar-filters", "grammar-section", "grammar-checkbox", "grammar-replace", "grammar-frontmatter", "grammar-table-row")
    schedule = serial_schedule(tasks, repetitions=2, conditions=conditions)
    assert len(schedule) == len(set(schedule)) == 24
    assert {(task, condition, rep) for task in tasks for condition in conditions for rep in range(2)} == set(schedule)
    for index in range(0, 24, 2):
        assert schedule[index][0] == schedule[index + 1][0]
        assert schedule[index][2] == schedule[index + 1][2]


def test_keyword_grid_preserves_pairs_repetitions_and_existing_defaults() -> None:
    from bench.manifest import CampaignSpec, selected_conditions, serial_schedule
    from bench.trial_records import CONDITIONS
    conditions = ("redesigned", "keyword")
    tasks = ("grammar-filters", "grammar-section", "grammar-checkbox", "grammar-replace",
             "grammar-frontmatter", "grammar-table-row")
    assert selected_conditions(tuple(reversed(conditions))) == conditions
    schedule = serial_schedule(tasks, repetitions=2, seed=1729, conditions=conditions)
    members = {f"{task}/{condition}": replace(synthetic_spec(), task_sha256=sha256_text(task))
               for task in tasks for condition in conditions}
    spec = CampaignSpec(members, schedule)
    assert len(spec.schedule) == len(set(spec.schedule)) == 24
    assert set(spec.schedule) == {(task, condition, repetition) for task in tasks
                                 for condition in conditions for repetition in range(2)}
    assert spec.conditions == conditions and not spec.core_study
    assert CONDITIONS == ("no-md", "legacy", "current-compact")
    with pytest.raises(RecordIntegrityError):
        selected_conditions((*conditions, "original-md"))


def test_a_file_digest_reads_in_one_mebibyte_blocks_and_equals_the_whole_file_digest(tmp_path, monkeypatch) -> None:
    import hashlib
    from pathlib import Path
    from bench import manifest
    requests: list = []

    class Spy:
        def __init__(self, handle) -> None:
            self.handle = handle

        def read(self, size=-1):
            requests.append(size)
            return self.handle.read(size)

        def __enter__(self):
            return self

        def __exit__(self, *exception) -> None:
            self.handle.close()

    monkeypatch.setattr(manifest, "open", lambda path, mode="r": Spy(open(path, mode)), raising=False)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("a file was read whole"))
    block = 1 << 20
    for size in (0, 1, block - 1, block, block + 1, 3 * block + 17):
        path = tmp_path / f"file-{size}"
        data = bytes(index % 251 for index in range(size))
        path.write_bytes(data)
        requests.clear()
        assert manifest.sha256_file(path) == hashlib.sha256(data).hexdigest()
        # A block per megabyte, then the empty read that ends it.
        assert requests and set(requests) == {block} and len(requests) == -(-size // block) + 1


def test_a_file_digest_of_a_missing_file_or_a_directory_is_an_error(tmp_path) -> None:
    from bench import manifest
    with pytest.raises(FileNotFoundError):
        manifest.sha256_file(tmp_path / "missing")
    with pytest.raises(IsADirectoryError):
        manifest.sha256_file(tmp_path)
