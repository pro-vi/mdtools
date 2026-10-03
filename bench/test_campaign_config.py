"""Maintained operator entry points, using public fixtures and synthetic argv only."""
from __future__ import annotations

from dataclasses import asdict, replace
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys

import pytest

from bench import harness
from bench.command_policy import CliCondition
from bench.manifest import CORE_TASK_IDS, CORPUS_PATHS, CampaignConfig, CorePreparationConsent
from bench.trial_records import RecordIntegrityError, decode_record_json, record_dict


def commit_synthetic_corpus(source: Path) -> str:
    """Construct test Git objects without requiring a runner's author config."""
    def git(*argv: str, payload: bytes | None = None) -> str:
        return subprocess.run(["git", *argv], cwd=source, input=payload,
            capture_output=True, check=True).stdout.decode().strip()
    git("add", "bench")
    tree = git("write-tree")
    # These identities are fixture data, not authorship of a project commit.
    commit = (f"tree {tree}\nauthor Fixture <fixture@example.invalid> 0 +0000\n"
        "committer Fixture <fixture@example.invalid> 0 +0000\n\nSynthetic corpus\n").encode()
    revision = git("hash-object", "-t", "commit", "-w", "--stdin", payload=commit)
    git("update-ref", "HEAD", revision)
    return revision


@pytest.fixture
def config(tmp_path: Path, cli_pins: dict) -> CampaignConfig:
    pin_root = tmp_path.resolve() / "condition-receipts"
    for name, condition in (("legacy", CliCondition.LEGACY), ("current", CliCondition.CURRENT_COMPACT)):
        directory = pin_root / name
        directory.mkdir(parents=True)
        (directory / "pin.json").write_text(json.dumps(record_dict(cli_pins[condition])))
    return CampaignConfig(task_ids=("T1",), pin_root=str(pin_root),
        source_root=str(Path(harness.__file__).resolve().parent.parent),
        output_root=str(tmp_path.resolve() / "operator"),
        command=(str(Path(sys.executable).resolve()), "-I", "-c", "print('[]')"),
        claude_executable=None, endpoint=None, model=None, effort=None, thinking_policy=None,
        guidance="full_help", repetitions=1, seed=1729, timeout_seconds=10,
        max_turns=12, retry_allowance=0, attempt_usd=0.25, campaign_usd=2.25)


def test_development_config_requires_explicit_roles_and_bindings(config: CampaignConfig) -> None:
    selected = replace(config, task_ids=("T9", "T22"), conditions=("baseline", "candidate"),
        study_mode="development", producer_commits={"baseline": "1"*40, "candidate": "2"*40},
        guidance="reference", repetitions=4)
    assert selected.phase == "development" and not selected.core_study
    assert CampaignConfig.from_dict(record_dict(selected)) == selected
    for changes in ({"study_mode": None}, {"producer_commits": None},
                    {"producer_commits": {"baseline": "1"*40}}, {"conditions": ("no-md", "original-md")},
                    {"compact_source_commit": "3"*40}, {"guidance": "full_help"}, {"retry_allowance": 1}):
        with pytest.raises(RecordIntegrityError, match="development"):
            replace(selected, **changes)
    with pytest.raises(TypeError):
        selected.producer_commits["baseline"] = "3"*40
    core_sized = replace(selected, task_ids=CORE_TASK_IDS)
    assert not core_sized.core_study and core_sized.phase == "development"
    assert replace(selected, task_ids=("cli-canary",), repetitions=1).phase == "canary"


def test_development_consent_is_separate_and_exact(core_case: tuple) -> None:
    from bench.manifest import DevelopmentPreparationConsent
    core, original = core_case
    selected = replace(core, task_ids=("T9", "T22"), conditions=("baseline", "candidate"),
        study_mode="development", producer_commits={"baseline": "1"*40, "candidate": "2"*40},
        guidance="reference", repetitions=4)
    consent = DevelopmentPreparationConsent(original.approval_quote, original.source_root,
        original.source_commit, original.corpus_objects, selected.task_ids,
        original.output_roots, True)
    assert DevelopmentPreparationConsent.from_dict(record_dict(consent)) == consent
    consent.assert_scope(selected)
    with pytest.raises(RecordIntegrityError, match="consent"):
        original.assert_scope(selected)
    with pytest.raises(RecordIntegrityError, match="consent"):
        consent.assert_scope(core)
    with pytest.raises(RecordIntegrityError, match="consent"):
        consent.assert_scope(replace(selected, task_ids=("T9",)))
    with pytest.raises(RecordIntegrityError, match="consent"):
        consent.assert_scope(replace(selected, output_root=str(Path(selected.output_root).parent / "elsewhere")))


@pytest.fixture
def development_case(core_case: tuple, development_pins: dict, tmp_path: Path) -> tuple:
    from bench.manifest import DevelopmentPreparationConsent
    core, original = core_case
    pins = tmp_path / "development-pins"
    for role, pin in development_pins.items():
        directory = pins / role
        directory.mkdir(parents=True)
        (directory / "pin.json").write_text(json.dumps(record_dict(pin)))
    config = replace(core, task_ids=("T9", "T22"), conditions=("baseline", "candidate"),
        study_mode="development", producer_commits={role: pin.source_commit for role, pin in development_pins.items()},
        pin_root=str(pins), guidance="reference", repetitions=2,
        command=(str(Path(sys.executable).resolve()), "-I", "-c",
            "import hashlib,subprocess; from pathlib import Path; "
            "print(hashlib.sha256(subprocess.check_output(['md','--json','schema'])).hexdigest()); "
            "Path('bench/inputs/input.md').write_bytes(b'after\\n')"))
    consent = DevelopmentPreparationConsent(original.approval_quote, original.source_root,
        original.source_commit, original.corpus_objects, config.task_ids, original.output_roots, True)
    return config, consent


def test_development_preparation_refuses_before_unconsented_read(development_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = development_case
    def forbidden(*args, **kwargs):
        pytest.fail("development corpus read without consent")
    monkeypatch.setattr(harness, "_read_source", forbidden)
    with pytest.raises(RecordIntegrityError, match="explicit controller-read consent"):
        harness.configured_campaign(config, prepare_only=True)
    assert not Path(config.output_root).exists()


def test_development_campaign_runs_exact_pair_and_replays(development_case: tuple, development_pins: dict) -> None:
    from bench.report import report_campaign
    config, consent = development_case
    proposal = harness.configured_campaign(config, prepare_only=True, preparation_consent=consent)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    assert proposal["authorization"] == "not granted"
    assert spec.development_study and not spec.core_study
    assert dict(spec.producer_commits) == dict(config.producer_commits)
    assert len(spec.schedule) == 8 and {t for t, _, _ in spec.schedule} == {"T9", "T22"}
    assert harness.configured_campaign(config, preparation_consent=consent, stop_after=3)["admission_hold"] == "operator_stop"
    root = Path(config.output_root) / "campaign"
    _, starts, results, faults = harness.load_campaign_bundles((root,))
    assert len(starts) == len(results) == 3 and not faults
    prior = {path: path.read_bytes() for path in (root / "attempts").glob("*/started.json")}
    assert len(prior) == 3
    completed = harness.configured_campaign(config, preparation_consent=consent)
    assert completed["complete"] and completed["grade_counts"] == {"pass": 8}
    assert completed["study_mode"] == "development" and not completed["fresh_validation"]
    assert not completed["core_study_complete"] and len(completed["comparisons"]) == 1
    assert completed == report_campaign((root,))
    assert completed == harness.configured_campaign(config, preparation_consent=consent)
    assert all(path.read_bytes() == payload for path, payload in prior.items())
    assert len(list((root / "attempts").glob("*/started.json"))) == 8
    _, _, results, faults = harness.load_campaign_bundles((root,))
    assert not faults
    for result in results:
        actual = (root / "attempts" / harness.campaign_attempt_name(result.key) / "artifacts/stdout.bin").read_text().strip()
        assert actual == development_pins[result.key.condition].schema_sha256
    for change in ({"study_mode": None}, {"core_study": True}):
        with pytest.raises(RecordIntegrityError, match="development"):
            replace(spec, **change)
    member = spec.member_name("T9", "baseline")
    for field, value in (("condition_source_commit", "f"*40), ("condition_binary_sha256", "f"*64),
                         ("condition_sha256", "f"*64)):
        with pytest.raises(RecordIntegrityError, match="one explicit producer"):
            replace(spec, members={**spec.members, member: replace(spec.members[member], **{field: value})})


def test_development_full_inventory_is_not_a_core_study(development_case: tuple) -> None:
    config, consent = development_case
    selected = replace(config, task_ids=CORE_TASK_IDS, repetitions=4)
    consent = replace(consent, task_ids=CORE_TASK_IDS)
    proposal = harness.configured_campaign(selected, prepare_only=True, preparation_consent=consent)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    assert spec.development_study and not spec.core_study
    assert len(spec.schedule) == 192 and spec.prefix_length == 0


def test_development_only_validates_selected_registry_rows(development_case: tuple) -> None:
    config, consent = development_case
    source = Path(config.source_root)
    registry = source / "bench/tasks/tasks.json"
    rows = json.loads(registry.read_bytes())
    rows = [row if row["id"] in config.task_ids else {"id": row["id"], "expected_artifact": "unselected-unknown-contract"} for row in rows]
    registry.write_text(json.dumps(rows))
    revision = commit_synthetic_corpus(source)
    objects = {path: subprocess.check_output(["git", "rev-parse", f"{revision}:{path}"], cwd=source).decode().strip()
               for path in CORPUS_PATHS}
    consent = replace(consent, source_commit=revision, corpus_objects=objects)
    prepared = harness.configured_campaign(config, prepare_only=True, preparation_consent=consent)
    assert {entry[0] for entry in prepared["spec"]["schedule"]} == set(config.task_ids)


def test_config_roundtrip_and_subprocess_prepare_run(config: CampaignConfig, tmp_path: Path) -> None:
    raw = record_dict(config)
    assert CampaignConfig.from_dict(raw) == config
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw))
    entry = [sys.executable, "-I", harness.__file__]
    prepared = subprocess.run([*entry, "--prepare-config", str(path)], capture_output=True, timeout=40)
    assert prepared.returncode == 0, prepared.stderr.decode() + prepared.stdout.decode()
    proposal = decode_record_json(prepared.stdout)
    assert proposal["authorization"] == "not granted"
    assert not (Path(config.output_root) / "campaign" / "attempts").exists()
    run = subprocess.run([*entry, "--run-config", str(path)], capture_output=True, timeout=40)
    assert run.returncode == 0, run.stderr.decode() + run.stdout.decode()
    summary = decode_record_json(run.stdout)
    assert summary["complete"] and summary["grade_counts"] == {"fail": 3}
    resumed = subprocess.run([*entry, "--run-config", str(path)], capture_output=True, timeout=40)
    assert resumed.returncode == 0 and decode_record_json(resumed.stdout) == summary


def test_interface_diagnostic_configuration_runs_complete_grid_and_resumes(config: CampaignConfig,
        original_pin, candidate_pin, redesigned_pin, tmp_path: Path) -> None:
    from bench.manifest import INTERFACE_CONDITIONS, INTERFACE_TASK_IDS
    from bench.report import report_campaign
    pins = tmp_path / "interface-pins"
    for name, pin in (("original", original_pin), ("current", candidate_pin), ("redesigned", redesigned_pin)):
        path = pins / name
        path.mkdir(parents=True)
        (path / "pin.json").write_text(json.dumps(record_dict(pin)))
    selected = replace(config, task_ids=INTERFACE_TASK_IDS, pin_root=str(pins), conditions=INTERFACE_CONDITIONS,
        compact_source_commit=candidate_pin.source_commit, guidance="reference")
    assert selected.interface_diagnostic and selected.phase == "interface_diagnostic" and not selected.core_study
    assert CampaignConfig.from_dict(record_dict(selected)) == selected
    proposal = harness.configured_campaign(selected, prepare_only=True)
    assert len(proposal["spec"]["members"]) == len(proposal["spec"]["schedule"]) == 18
    assert not (Path(selected.output_root) / "stub").exists()
    stopped = harness.configured_campaign(selected, stop_after=3)
    assert stopped["admission_hold"] == "operator_stop" and not stopped["complete"]
    root = Path(selected.output_root) / "campaign"
    first = {path: path.read_bytes() for path in (root / "attempts").glob("*/result.json")}
    assert len(first) == 3
    summary = harness.configured_campaign(selected)
    assert summary["complete"] and not summary["core_study_complete"]
    assert summary["grade_counts"] == {"fail": 18}
    assert all(cell["requested_trials"] == 6 for cell in summary["cells"].values())
    assert len(summary["comparisons"]) == 3
    assert all(path.read_bytes() == before for path, before in first.items())
    assert summary == report_campaign((root,))


def test_interface_diagnostic_config_rejects_partial_mixed_and_repeated_scope(config: CampaignConfig) -> None:
    from bench.manifest import INTERFACE_CONDITIONS, INTERFACE_TASK_IDS
    selected = replace(config, task_ids=INTERFACE_TASK_IDS, conditions=INTERFACE_CONDITIONS)
    for changes in ({"task_ids": INTERFACE_TASK_IDS[:-1]}, {"task_ids": (*INTERFACE_TASK_IDS, "T1")},
            {"conditions": ("no-md", "original-md", "current-compact")}, {"repetitions": 2}, {"retry_allowance": 1}):
        with pytest.raises(RecordIntegrityError, match="interface diagnostic"):
            replace(selected, **changes)
    assert not Path(config.output_root).exists()


def test_flag_guidance_comparison_runs_exact_grid_and_resumes(config: CampaignConfig,
        flag_pins, tmp_path: Path) -> None:
    from bench.manifest import FLAG_GUIDANCE_CONDITIONS, KEYWORD_TASK_IDS, CampaignSpec
    from bench.report import report_campaign
    pins = tmp_path / "flag-pins"
    for name, pin in flag_pins.items():
        directory = pins / name
        directory.mkdir(parents=True)
        (directory / "pin.json").write_text(json.dumps(record_dict(pin)))
    selected = replace(config, task_ids=KEYWORD_TASK_IDS, pin_root=str(pins),
        conditions=FLAG_GUIDANCE_CONDITIONS, repetitions=2, guidance="reference")
    assert selected.phase == "flag_guidance_diagnostic" and not selected.core_study
    proposal = harness.configured_campaign(selected, prepare_only=True)
    spec = CampaignSpec.from_dict(proposal["spec"])
    assert len(spec.schedule) == 24
    first_name = spec.member_name(KEYWORD_TASK_IDS[0], "long-flags")
    for changes in ({"condition_binary_sha256": "f" * 64}, {"condition_source_commit": "f" * 40},
            {"prompt_sha256": spec.members[first_name.replace("long-flags", "short-flags")].prompt_sha256}):
        with pytest.raises(RecordIntegrityError, match="one producer and distinct"):
            replace(spec, members={**spec.members, first_name: replace(spec.members[first_name], **changes)})
    stopped = harness.configured_campaign(selected, stop_after=2)
    assert stopped["admission_hold"] == "operator_stop"
    root = Path(selected.output_root) / "campaign"
    first = {path: path.read_bytes() for path in (root / "attempts").glob("*/result.json")}
    assert len(first) == 2
    summary = harness.configured_campaign(selected)
    assert summary["complete"] and summary["grade_counts"] == {"fail": 24}
    assert len(summary["comparisons"]) == 1
    assert summary == report_campaign((root,))
    assert all(path.read_bytes() == before for path, before in first.items())


def test_flag_guidance_config_rejects_other_scope_or_guidance(config: CampaignConfig,
        monkeypatch: pytest.MonkeyPatch) -> None:
    from bench.manifest import FLAG_GUIDANCE_CONDITIONS, KEYWORD_TASK_IDS
    selected = replace(config, task_ids=KEYWORD_TASK_IDS, conditions=FLAG_GUIDANCE_CONDITIONS,
        repetitions=2, guidance="reference")
    for changes in ({"task_ids": KEYWORD_TASK_IDS[:-1]}, {"task_ids": ("T1",)}, {"repetitions": 1},
            {"retry_allowance": 1}, {"guidance": "full_help"}):
        with pytest.raises(RecordIntegrityError, match="flag guidance"):
            replace(selected, **changes)
    live = replace(selected, command=(), claude_executable="/usr/bin/false", model="claude-haiku-4-5-20251001",
        effort=None, thinking_policy="disabled")
    calls = []
    monkeypatch.setattr(harness, "prepare_campaign_config", lambda *args, **kwargs: calls.append("prepare"))
    with pytest.raises(RecordIntegrityError, match="explicitly supplied grant"):
        harness.configured_campaign(live)
    assert calls == []


def test_flag_guidance_rejects_mismatched_schema_receipts(config: CampaignConfig,
        flag_pins, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench.manifest import FLAG_GUIDANCE_CONDITIONS
    pins = tmp_path / "mismatched-flag-pins"
    for name, pin in flag_pins.items():
        directory = pins / name
        directory.mkdir(parents=True)
        if name == "short-flags":
            pin = replace(pin, schema_sha256="f" * 64)
        (directory / "pin.json").write_text(json.dumps(record_dict(pin)))
    monkeypatch.setattr(harness, "verify_condition", lambda *args, **kwargs: ())
    with pytest.raises(RecordIntegrityError, match="identical producer"):
        harness.load_condition_pins(pins, conditions=FLAG_GUIDANCE_CONDITIONS)


def test_keyword_comparison_runs_exact_grid_and_resumes(config: CampaignConfig,
        redesigned_pin, keyword_pin, tmp_path: Path) -> None:
    from bench.manifest import KEYWORD_CONDITIONS, KEYWORD_TASK_IDS
    from bench.report import report_campaign
    pins = tmp_path / "keyword-pins"
    for name, pin in (("redesigned", redesigned_pin), ("keyword", keyword_pin)):
        directory = pins / name
        directory.mkdir(parents=True)
        (directory / "pin.json").write_text(json.dumps(record_dict(pin)))
    selected = replace(config, task_ids=KEYWORD_TASK_IDS, pin_root=str(pins),
        conditions=KEYWORD_CONDITIONS, repetitions=2, guidance="reference")
    assert selected.phase == "keyword_diagnostic" and not selected.core_study
    proposal = harness.configured_campaign(selected, prepare_only=True)
    assert len(proposal["spec"]["schedule"]) == 24
    stopped = harness.configured_campaign(selected, stop_after=2)
    assert stopped["admission_hold"] == "operator_stop"
    root = Path(selected.output_root) / "campaign"
    first = {path: path.read_bytes() for path in (root / "attempts").glob("*/result.json")}
    assert len(first) == 2
    summary = harness.configured_campaign(selected)
    assert summary["complete"] and not summary["core_study_complete"]
    assert summary["grade_counts"] == {"fail": 24}
    assert all(cell["requested_trials"] == 12 for cell in summary["cells"].values())
    assert len(summary["comparisons"]) == 1
    assert summary == report_campaign((root,))
    assert all(path.read_bytes() == before for path, before in first.items())


def test_keyword_config_requires_all_tasks_two_repetitions_and_no_retries(config: CampaignConfig,
        monkeypatch: pytest.MonkeyPatch) -> None:
    from bench.manifest import KEYWORD_CONDITIONS, KEYWORD_TASK_IDS
    selected = replace(config, task_ids=KEYWORD_TASK_IDS, conditions=KEYWORD_CONDITIONS, repetitions=2)
    for changes in ({"task_ids": KEYWORD_TASK_IDS[:-1]}, {"task_ids": (*KEYWORD_TASK_IDS, "T1")},
            {"conditions": ("no-md", "original-md")}, {"repetitions": 1}, {"retry_allowance": 1}):
        with pytest.raises(RecordIntegrityError, match="keyword diagnostic"):
            replace(selected, **changes)
    live = replace(selected, command=(), claude_executable="/usr/bin/false", model="claude-haiku-4-5-20251001",
        effort=None, thinking_policy="disabled")
    calls = []
    monkeypatch.setattr(harness, "prepare_campaign_config", lambda *args, **kwargs: calls.append("prepare"))
    with pytest.raises(RecordIntegrityError, match="explicitly supplied grant"):
        harness.configured_campaign(live)
    assert calls == [] and not Path(config.output_root).exists()


@pytest.mark.parametrize("task_id", ["grammar-filters", "grammar-section", "grammar-checkbox",
    "grammar-replace", "grammar-frontmatter", "grammar-table-row"])
def test_keyword_and_flag_recipes_match_independent_expected_answers(task_id: str,
        redesigned_pin, keyword_pin, flag_pins, tmp_path: Path) -> None:
    from bench.neutral_scorer import grade_submission
    task = harness.public_task(task_id)
    source = Path(harness.__file__).resolve().parent.parent
    outputs = []
    for grammar, pin in (("flags", redesigned_pin), ("keyword", keyword_pin), ("short", flag_pins["short-flags"])):
        keyword, short = grammar == "keyword", grammar == "short"
        directory = tmp_path / pin.condition.value
        directory.mkdir()
        document = directory / "input.md"
        document.write_bytes((source / task.input_files[0]).read_bytes())
        def md(*args: str) -> bytes:
            return subprocess.run([pin.executable, *args], capture_output=True, check=True, timeout=10).stdout
        final_text = b""
        if task_id == "grammar-filters":
            args = (["-s", "pending", "-c", "ship", "-S", "status"] if short else
                    ["status", "pending", "text", "ship", "section", "status"] if keyword else
                    ["--status", "pending", "--contains", "ship", "--section", "status"])
            final_text = md("tasks", str(document), *args)
        elif task_id == "grammar-section":
            final_text = md("read", str(document), "-S" if short else "section" if keyword else "--section", "help").removesuffix(b"\n")
        else:
            if task_id == "grammar-checkbox":
                args = (["-S", "Details", "-R"] if short else ["section", "Details", "refs"] if keyword else ["--section", "Details", "--refs"])
                rows = json.loads(md("tasks", str(document), *args))
                assert len(rows) == 1
                reference = rows[0]["ref"]
                action = ["set-task-status", "-s", "done"] if short else ["set", "task", "status", "done"] if keyword else ["set-task-status", "--status", "done"]
            elif task_id == "grammar-replace":
                args = ["-S", "write", "-R"] if short else ["section", "write", "refs"] if keyword else ["--section", "write", "--refs"]
                reference = json.loads(md("read", str(document), *args))["ref"]
                payload = str(source / task.support_files[0])
                action = ["replace-section", "-f", payload, "-l"] if short else ["replace", "section", "from", payload, "literal"] if keyword else ["replace-section", "--from", payload, "--literal"]
            elif task_id == "grammar-frontmatter":
                reference = json.loads(md("frontmatter", str(document), "-R" if short else "refs" if keyword else "--refs"))["ref"]
                action = (["set-frontmatter", "-P", '["literal.key"]', "-v", '"write"'] if short else
                    ["set", "frontmatter", "keypath", '["literal.key"]', "value", '"write"'] if keyword else
                    ["set-frontmatter", "--key-path", '["literal.key"]', "--value", '"write"'])
            else:
                args = ["-k", "table_row", "-R"] if short else ["kind", "table_row", "refs"] if keyword else ["--kind", "table_row", "--refs"]
                rows = json.loads(md("query", str(document), *args))
                selected = [row for row in rows if row["target"]["address"]["table"]["section"]["path"][-1]["text"] == "Settings"
                    and row["target"]["summary"]["row"] == 1]
                assert len(selected) == 1
                reference = selected[0]["target"]["ref"]
                payload = str(source / task.support_files[0])
                action = ["replace-table-row", "-f", payload] if short else ["replace", "table", "row", "from", payload] if keyword else ["replace-table-row", "--from", payload]
            target, write = ("-t", "-i") if short else ("target", "write") if keyword else ("--target", "-i")
            preview = md("patch", str(document), *action, target, reference)
            assert document.read_bytes() == (source / task.input_files[0]).read_bytes()
            md("patch", str(document), *action, target, reference, write)
            assert document.read_bytes() == preview
        actual = document.read_bytes()
        expected = (source / task.expected_output).read_bytes()
        grade = grade_submission(task.scorer, artifact=task.expected_artifact,
            final_text=final_text, actual_file=actual, expected=expected)
        assert grade.kind == "pass", (task_id, pin.condition, grade.reason)
        if task.expected_artifact == "json_envelope":
            wrong_text, wrong_file = b"[]", actual
        elif task.expected_artifact == "stdout_text":
            wrong_text, wrong_file = final_text.replace(b"pending", b"done"), actual
        else:
            wrong_text, wrong_file = final_text, (source / task.input_files[0]).read_bytes()
        wrong = grade_submission(task.scorer, artifact=task.expected_artifact,
            final_text=wrong_text, actual_file=wrong_file, expected=expected)
        assert wrong.kind == "fail", (task_id, wrong.reason)
        outputs.append((final_text, actual))
    assert outputs[0] == outputs[1] == outputs[2]


def test_interface_public_task_packaging_rejects_core_identifiers() -> None:
    from bench.manifest import INTERFACE_TASK_IDS
    from bench.neutral_scorer import validate_expected
    root = Path(harness.__file__).resolve().parent.parent
    for task_id in INTERFACE_TASK_IDS:
        task = harness.public_task(task_id)
        assert task.expected_output.startswith("bench/redesign/expected/")
        assert all(path.startswith("bench/redesign/inputs/") for path in task.input_files)
        validate_expected(task.scorer, (root / task.expected_output).read_bytes(), artifact=task.expected_artifact)
    with pytest.raises(ValueError, match="allowlisted"):
        harness.public_task("T14")


def test_interface_live_run_requires_grant_before_preparation(config: CampaignConfig,
        monkeypatch: pytest.MonkeyPatch) -> None:
    from bench.manifest import INTERFACE_CONDITIONS, INTERFACE_TASK_IDS
    live = replace(config, task_ids=INTERFACE_TASK_IDS, conditions=INTERFACE_CONDITIONS,
        command=(), claude_executable="/usr/bin/false", model="claude-haiku-4-5-20251001",
        effort=None, thinking_policy="disabled")
    calls = []
    monkeypatch.setattr(harness, "prepare_campaign_config", lambda *args, **kwargs: calls.append("prepare"))
    with pytest.raises(RecordIntegrityError, match="explicitly supplied grant"):
        harness.configured_campaign(live)
    assert calls == [] and not Path(config.output_root).exists()


@pytest.mark.parametrize("task_id", ["public-tasks", "public-links", "public-frontmatter",
    "public-checkbox", "public-section-replacement", "public-toml-field"])
def test_interface_public_fixture_has_executable_answer_and_rejects_wrong_answer(
        task_id: str, redesigned_pin, tmp_path: Path) -> None:
    from bench.neutral_scorer import grade_submission
    task = harness.public_task(task_id)
    source = Path(harness.__file__).resolve().parent.parent
    document = tmp_path / "input.md"
    document.write_bytes((source / task.input_files[0]).read_bytes())

    def md(*arguments: str) -> bytes:
        return subprocess.run([redesigned_pin.executable, *arguments],
            capture_output=True, check=True, timeout=10).stdout

    final_text = b""
    if task_id == "public-tasks":
        rows = json.loads(md("tasks", str(document), "--status", "pending"))
        final_text = json.dumps([{"line": row["line"], "heading": row["nearest_heading"],
            "text": row["text"]} for row in rows]).encode()
    elif task_id in ("public-links", "public-frontmatter"):
        final_text = md(task_id.removeprefix("public-"), str(document))
    else:
        if task_id == "public-checkbox":
            rows = json.loads(md("tasks", str(document), "--section", "Desktop",
                "--contains", "Archive signed bundle", "--refs"))
            assert len(rows) == 1
            reference, action = rows[0]["ref"], ["set-task-status", "--status", "done"]
        elif task_id == "public-section-replacement":
            observed = json.loads(md("read", str(document), "--section", "Build environment", "--refs"))
            reference = observed["ref"]
            action = ["replace-section", "--from", str(source / task.support_files[0]), "--literal"]
        else:
            reference = json.loads(md("frontmatter", str(document), "--refs"))["ref"]
            action = ["set-frontmatter", "--key", "publish.track", "--value", '"stable"']
        md("patch", str(document), *action, "--target", reference, "-i")
    expected = (source / task.expected_output).read_bytes()
    actual = document.read_bytes()
    grade = grade_submission(task.scorer, artifact=task.expected_artifact,
        final_text=final_text, actual_file=actual, expected=expected)
    assert grade.kind == "pass", grade.reason

    if task.expected_artifact == "json_envelope":
        answer = json.loads(final_text)
        if isinstance(answer, list):
            answer.pop()
        else:
            answer["value"]["release"]["enabled"] = True
        final_text = json.dumps(answer).encode()
    elif task_id == "public-checkbox":
        actual = actual.replace(b"[x] Archive signed bundle", b"[ ] Archive signed bundle", 1)
    elif task_id == "public-section-replacement":
        actual = actual.replace(b"## Rollback", b"\n## Rollback", 1)
    else:
        actual = actual.replace(b'"stable"', b'"canary"', 1)
    grade = grade_submission(task.scorer, artifact=task.expected_artifact,
        final_text=final_text, actual_file=actual, expected=expected)
    assert grade.kind == "fail", grade.reason


@pytest.mark.parametrize("field,value", [("task_ids", ["T14"]), ("guidance", "other"),
    ("repetitions", True), ("timeout_seconds", 0), ("unknown", 1)])
def test_config_rejects_invalid_input_before_reads(config: CampaignConfig, field: str, value: object) -> None:
    raw = record_dict(config)
    raw[field] = value
    with pytest.raises((ValueError, RecordIntegrityError)):
        CampaignConfig.from_dict(raw)
    assert not Path(config.output_root).exists()


def test_config_accepts_explicit_compact_source_and_preserves_old_shape(config: CampaignConfig) -> None:
    raw = record_dict(config)
    raw.pop("compact_source_commit", None)
    assert CampaignConfig.from_dict(raw).compact_source_commit is None
    raw["compact_source_commit"] = "b8f691c" + "0" * 33
    assert CampaignConfig.from_dict(raw).compact_source_commit == raw["compact_source_commit"]
    for invalid in ("HEAD", "short", True, [], "A" * 40):
        raw["compact_source_commit"] = invalid
        with pytest.raises((ValueError, RecordIntegrityError)):
            CampaignConfig.from_dict(raw)


def test_paired_build_configs_run_and_resume_without_model_calls(config: CampaignConfig, cli_pins: dict,
                                                               candidate_pin, tmp_path: Path) -> None:
    from bench.command_policy import ToolGuidance, tool_reference, prepare_native_boundary, resolve_toolkit
    from bench.report import report_campaign
    records = []
    for label, pin in (("before", cli_pins[CliCondition.CURRENT_COMPACT]), ("after", candidate_pin)):
        root = tmp_path / label
        pins = root / "pins"
        for name, producer in (("legacy", cli_pins[CliCondition.LEGACY]), ("current", pin)):
            directory = pins / name
            directory.mkdir(parents=True)
            (directory / "pin.json").write_text(json.dumps(record_dict(producer)))
        selected = replace(config, task_ids=("cli-canary",), pin_root=str(pins), output_root=str(root / "run"),
            compact_source_commit=pin.source_commit, guidance=ToolGuidance.DISCOVERY.value,
            command=(str(Path(sys.executable).resolve()), "-I", "-c", "from pathlib import Path; Path('input.md').write_bytes(b'ready\\n'); print('finished')"))
        proposal = harness.configured_campaign(selected, prepare_only=True)
        stopped = harness.configured_campaign(selected, stop_after=1)
        assert stopped["admission_hold"] == "operator_stop"
        campaign = Path(selected.output_root) / "campaign"
        summary = harness.configured_campaign(selected)
        assert summary["grade_counts"] == {"pass": 3}
        assert summary == report_campaign((campaign,))
        assert summary == harness.configured_campaign(selected)
        assert summary["cells"]["current-compact"]["producer_identities"] == [
            {"source_commit": pin.source_commit, "binary_sha256": pin.binary_sha256}]
        records.append(proposal["spec"])
        assert "Discover" in tool_reference(pin, guidance=ToolGuidance.DISCOVERY, compact_source_commit=pin.source_commit)
        if sys.platform == "darwin":
            workspace = root / "native"
            workspace.mkdir(mode=0o700)
            for name in ("scratch", "fixtures"):
                (workspace / name).mkdir(mode=0o700)
            prepare_native_boundary(workspace, pin, toolkit=resolve_toolkit(), compact_source_commit=pin.source_commit).verify()
    before, after = records
    for name in before["members"]:
        left, right = before["members"][name], after["members"][name]
        for field in ("task_sha256", "prompt_sha256", "input_sha256", "expected_sha256", "answer_policy_sha256", "grader_sha256", "harness_sha256", "toolkit_sha256"):
            assert left[field] == right[field], (name, field)
        if name.endswith("/current-compact"):
            assert left["condition_sha256"] != right["condition_sha256"]
        else:
            assert left["condition_sha256"] == right["condition_sha256"]


def test_core_config_accepts_only_complete_scope(config: CampaignConfig) -> None:
    core = replace(config, task_ids=tuple(f"T{n}" for n in range(1, 25)), repetitions=5)
    assert core.core_study
    assert CampaignConfig.from_dict(record_dict(core)) == core
    with pytest.raises(RecordIntegrityError):
        replace(core, task_ids=core.task_ids[:-1])
    with pytest.raises(RecordIntegrityError):
        replace(core, repetitions=1)


def test_selected_original_configuration(config: CampaignConfig, original_pin, tmp_path: Path) -> None:
    pin_root = tmp_path.resolve() / "baseline-pins"
    (pin_root / "original").mkdir(parents=True)
    (pin_root / "original/pin.json").write_text(json.dumps(record_dict(original_pin)))
    config = replace(config, conditions=("no-md", "original-md"), pin_root=str(pin_root), guidance="reference")
    assert CampaignConfig.from_dict(record_dict(config)) == config
    proposal = harness.configured_campaign(config, prepare_only=True)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    assert spec.conditions == ("no-md", "original-md")
    assert set(spec.members) == {"T1/no-md", "T1/original-md"}
    assert len(spec.schedule) == 2
    for invalid in (("original-md",), ("no-md", "original-md", "legacy"), ("no-md", "unknown")):
        with pytest.raises(RecordIntegrityError, match="selected conditions"):
            replace(config, conditions=invalid)


@pytest.fixture
def core_case(config: CampaignConfig, tmp_path: Path) -> tuple[CampaignConfig, CorePreparationConsent]:
    source = tmp_path.resolve() / "synthetic-source"
    for name in CORPUS_PATHS:
        (source / name).mkdir(parents=True)
    policy = harness.StructuralDiffPolicy("raw_bytes", False, False, False, False, False, False, False)
    rows = []
    for task_id in CORE_TASK_IDS:
        artifact = "stdout_and_file" if task_id == "T14" else "stdout_text" if task_id == "T23" else "file_contents"
        task = harness.BenchTask(task_id, "Write after and submit [].", ["bench/inputs/input.md"],
            "bench/expected/text.md" if artifact == "stdout_text" else "bench/expected/file.md",
            artifact, "synthetic", policy, expected_stdout="[]\n" if artifact == "stdout_and_file" else None)
        # Registry provenance is audit metadata, not part of the agent task.
        rows.append({**asdict(task), "provenance": {"source": "synthetic fixture"}})
    (source / "bench/tasks/tasks.json").write_text(json.dumps(rows))
    (source / "bench/inputs/input.md").write_bytes(b"before\n")
    (source / "bench/expected/file.md").write_bytes(b"after\n")
    (source / "bench/expected/text.md").write_bytes(b"[]\n")
    (source / "bench/holdout/task_ids.json").write_text('["T14", "T23"]')
    def git(*argv: str) -> str:
        return subprocess.run(["git", *argv], cwd=source, capture_output=True, check=True).stdout.decode().strip()
    git("init", "-q")
    revision = commit_synthetic_corpus(source)
    core = replace(config, task_ids=CORE_TASK_IDS, repetitions=5, source_root=str(source),
        command=(str(Path(sys.executable).resolve()), "-I", "-c",
            "from pathlib import Path; Path('bench/inputs/input.md').write_bytes(b'after\\n'); print('[]')"))
    consent = CorePreparationConsent("Synthetic permission fixture; no real corpus authorized.", str(source), revision,
        {path: git("rev-parse", f"{revision}:{path}") for path in CORPUS_PATHS},
        CORE_TASK_IDS, (core.output_root,), True)
    return core, consent


def test_core_preparation_denied_before_source_read(core_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    core, consent = core_case
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("source read occurred without matching consent")
    monkeypatch.setattr(harness, "_read_source", forbidden)
    for authority in (None, replace(consent, output_roots=(str(Path(core.output_root).parent / "other"),))):
        with pytest.raises(RecordIntegrityError, match="consent"):
            harness.configured_campaign(core, prepare_only=True, preparation_consent=authority)
    assert not Path(core.output_root).exists()


def test_core_preparation_preserves_full_schedule_and_prefix(core_case: tuple) -> None:
    core, consent = core_case
    assert CorePreparationConsent.from_dict(record_dict(consent)) == consent
    proposal = harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    assert spec.core_study and len(set(spec.schedule)) == 360 and spec.prefix_length == 6
    assert {entry[0] for entry in spec.schedule[:6]} == {"T14", "T23"}
    assert not (Path(core.output_root) / "campaign/attempts").exists()
    assert harness.configured_campaign(core, prepare_only=True, preparation_consent=consent) == proposal
    with pytest.raises(RecordIntegrityError, match="explicit controller-read consent"):
        harness.configured_campaign(core, prepare_only=True)


def test_two_condition_core_campaign_covers_complete_grid(core_case: tuple, original_pin, tmp_path: Path) -> None:
    core, consent = core_case
    pin_root = tmp_path.resolve() / "baseline-pins"
    (pin_root / "original").mkdir(parents=True)
    (pin_root / "original/pin.json").write_text(json.dumps(record_dict(original_pin)))
    core = replace(core, conditions=("no-md", "original-md"), pin_root=str(pin_root), guidance="reference")
    proposal = harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    assert len(spec.schedule) == 240 and spec.prefix_length == 4
    summary = harness.configured_campaign(core, preparation_consent=consent)
    assert summary["complete"] and summary["backend"] == "synthetic"
    assert not summary["core_study_complete"]
    assert summary["grade_counts"] == {"pass": 240}
    assert {name: cell["requested_trials"] for name, cell in summary["cells"].items()} == {"no-md": 120, "original-md": 120}
    assert len(summary["comparisons"]) == 1
    from bench.report import report_campaign
    assert summary == report_campaign((Path(core.output_root) / "campaign",))


def test_original_compact_core_configuration_run_resume_and_report(core_case: tuple, original_pin,
        candidate_pin, tmp_path: Path) -> None:
    from bench.report import report_campaign
    core, consent = core_case
    pin_root = tmp_path.resolve() / "selected-pins"
    for name, pin in (("original", original_pin), ("current", candidate_pin)):
        directory = pin_root / name
        directory.mkdir(parents=True)
        (directory / "pin.json").write_text(json.dumps(record_dict(pin)))
    assert not (pin_root / "legacy").exists()
    core = replace(core, conditions=("no-md", "original-md", "current-compact"),
        pin_root=str(pin_root), guidance="reference", compact_source_commit=candidate_pin.source_commit)
    assert CampaignConfig.from_dict(record_dict(core)) == core
    proposal = harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    assert len(spec.members) == 72 and len(spec.schedule) == 360 and spec.prefix_length == 6
    assert spec.members["T1/current-compact"].condition_source_commit == candidate_pin.source_commit
    assert spec.members["T1/current-compact"].condition_binary_sha256 == candidate_pin.binary_sha256
    assert spec.members["T1/original-md"].condition_binary_sha256 == original_pin.binary_sha256
    with pytest.raises(ValueError, match="condition source pin mismatch"):
        harness.configured_campaign(replace(core, compact_source_commit=None), prepare_only=True,
                                    preparation_consent=consent)
    stopped = harness.configured_campaign(core, preparation_consent=consent, stop_after=6)
    assert stopped["admission_hold"] == "operator_stop"
    assert not stopped["comparative_performance_eligible"] and stopped["comparisons"] == []
    campaign = Path(core.output_root) / "campaign"
    first = {p: p.read_bytes() for p in (campaign / "attempts").glob("*/result.json")}
    assert len(first) == 6
    summary = harness.configured_campaign(core, preparation_consent=consent)
    assert summary["complete"] and summary["backend"] == "synthetic"
    assert not summary["core_study_complete"]
    assert summary["grade_counts"] == {"pass": 360}
    assert {name: cell["requested_trials"] for name, cell in summary["cells"].items()} == {
        "no-md": 120, "original-md": 120, "current-compact": 120}
    assert [(r["condition_a"], r["condition_b"]) for r in summary["comparisons"]] == [
        ("original-md", "no-md"), ("current-compact", "no-md"), ("current-compact", "original-md")]
    assert all(p.read_bytes() == data for p, data in first.items())
    assert summary == report_campaign((campaign,))
    replayed = subprocess.run([sys.executable, "-I", str(Path(harness.__file__).with_name("report.py")),
                              str(campaign)], capture_output=True, timeout=30)
    assert replayed.returncode == 0 and json.loads(replayed.stdout) == summary


def test_core_preparation_rejects_changed_corpus_before_output(core_case: tuple) -> None:
    core, consent = core_case
    (Path(core.source_root) / "bench/expected/file.md").write_text("changed")
    with pytest.raises(RecordIntegrityError, match="identity check failed"):
        harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    assert not Path(core.output_root).exists()


def test_core_consent_rejects_tree_as_source_commit(core_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    core, consent = core_case
    tree = subprocess.run(["git", "rev-parse", consent.source_commit + "^{tree}"],
        cwd=core.source_root, capture_output=True, check=True).stdout.decode().strip()
    consent = replace(consent, source_commit=tree)
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("tree identity reached a corpus read")
    monkeypatch.setattr(harness, "_read_source", forbidden)
    with pytest.raises(RecordIntegrityError, match="Git identity check failed"):
        harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)


def test_preparation_consent_never_authorizes_launch(core_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    core, consent = core_case
    live = replace(core, command=(), claude_executable="/missing/claude",
        model="claude-haiku-4-5-20251001", thinking_policy="disabled")
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("preparation or spawn occurred without launch grant")
    monkeypatch.setattr(harness, "prepare_campaign_config", forbidden)
    with pytest.raises(RecordIntegrityError, match="explicitly supplied grant"):
        harness.configured_campaign(live, preparation_consent=consent)


def test_live_core_preparation_requires_pilot_before_reads(core_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    core, consent = core_case
    live = replace(core, command=(), claude_executable="/missing/claude",
        model="claude-haiku-4-5-20251001", thinking_policy="disabled")
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("core read occurred before pilot validation")
    monkeypatch.setattr(harness, "_read_source", forbidden)
    with pytest.raises(RecordIntegrityError, match="public pilot prerequisite"):
        harness.configured_campaign(live, prepare_only=True, preparation_consent=consent)


def test_core_worker_cannot_receive_another_tasks_expected_file(core_case: tuple) -> None:
    core, consent = core_case
    source = Path(core.source_root)
    registry = source / "bench/tasks/tasks.json"
    rows = json.loads(registry.read_bytes())
    rows[0]["support_files"] = ["bench/expected/text.md"]
    registry.write_text(json.dumps(rows))
    def git(*argv: str) -> str:
        return subprocess.run(["git", *argv], cwd=source, capture_output=True, check=True).stdout.decode().strip()
    revision = commit_synthetic_corpus(source)
    consent = replace(consent, source_commit=revision,
        corpus_objects={path: git("rev-parse", f"{revision}:{path}") for path in CORPUS_PATHS})
    with pytest.raises(RecordIntegrityError, match="unsupported core task contract"):
        harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    assert not Path(core.output_root).exists()


def test_no_change_core_packaging(core_case: tuple) -> None:
    core, consent = core_case
    source = Path(core.source_root)
    reference = "bench/inputs/no-change.md"
    (source / reference).write_bytes(b"leave exactly this\n")
    registry = source / "bench/tasks/tasks.json"
    rows = json.loads(registry.read_bytes())
    task = next(row for row in rows if row["id"] == "T14")
    task["input_files"] = [reference]
    task["expected_output"] = reference
    registry.write_text(json.dumps(rows))
    revision = commit_synthetic_corpus(source)
    objects = {path: subprocess.run(["git", "rev-parse", f"{revision}:{path}"],
        cwd=source, check=True, capture_output=True).stdout.decode().strip() for path in CORPUS_PATHS}
    consent = replace(consent, source_commit=revision, corpus_objects=objects)
    proposal = harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    actual = Path(core.output_root) / "inputs" / reference
    expected = Path(core.output_root) / "expected" / reference
    assert actual.read_bytes() == expected.read_bytes() == b"leave exactly this\n"
    assert not actual.samefile(expected)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    assert spec.members["T14/no-md"].input_sha256[reference] == spec.members["T14/no-md"].expected_sha256


def test_invalid_core_policy_identifies_task_without_content(core_case: tuple) -> None:
    core, consent = core_case
    source = Path(core.source_root)
    registry = source / "bench/tasks/tasks.json"
    rows = json.loads(registry.read_bytes())
    rows[0]["description"] = "PRIVATE_SYNTHETIC_TASK_TEXT"
    rows[0]["scorer"]["kind"] = "PRIVATE_SYNTHETIC_POLICY_VALUE"
    registry.write_text(json.dumps(rows))
    revision = commit_synthetic_corpus(source)
    objects = {path: subprocess.run(["git", "rev-parse", f"{revision}:{path}"],
        cwd=source, capture_output=True, check=True).stdout.decode().strip() for path in CORPUS_PATHS}
    consent = replace(consent, source_commit=revision, corpus_objects=objects)
    with pytest.raises(RecordIntegrityError) as failure:
        harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    assert "T1" in str(failure.value) and "answer_policy" in str(failure.value)
    assert "PRIVATE_SYNTHETIC" not in str(failure.value)


def test_core_prepare_validates_public_pilot_phase(core_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    core, consent = core_case
    proposal = harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    spec = harness.CampaignSpec.from_dict(proposal["spec"])
    monkeypatch.setattr(harness, "_load_campaign", lambda root: spec)
    phases = []
    monkeypatch.setattr(harness, "assert_prerequisite", lambda spec, **kwargs: phases.append(kwargs["phase"]))
    harness.configured_campaign(core, prepare_only=True, preparation_consent=consent,
        prerequisite_bundle=Path(core.output_root))
    assert phases == ["core_study"]


def local_test_core_config_resume_and_independent_report(core_case: tuple, tmp_path: Path) -> None:
    core, consent = core_case
    config_path, consent_path = tmp_path / "core-config.json", tmp_path / "read-consent.json"
    config_path.write_text(json.dumps(record_dict(core)))
    consent_path.write_text(json.dumps(record_dict(consent)))
    entry = [sys.executable, "-I", harness.__file__]
    def call(mode: str, *extra: str) -> dict:
        completed = subprocess.run([*entry, mode, str(config_path), "--preparation-consent", str(consent_path), *extra],
            capture_output=True, timeout=1200)
        assert completed.returncode in (0, 1), completed.stdout.decode() + completed.stderr.decode()
        return decode_record_json(completed.stdout)
    proposal = call("--prepare-config")
    assert len(proposal["spec"]["schedule"]) == 360
    partial = call("--run-config", "--stop-after", "6")
    assert not partial["complete"]
    finished = call("--run-config")
    assert finished["complete"] and not finished["core_study_complete"]  # Synthetic evidence only.
    assert finished["grade_counts"] == {"pass": 360}
    attempts = Path(core.output_root) / "campaign/attempts"
    assert len(list(attempts.iterdir())) == 360
    assert call("--run-config") == finished
    regenerated = subprocess.run([*entry, "--report-bundle", str(Path(core.output_root) / "campaign")],
        capture_output=True, timeout=60)
    assert regenerated.returncode == 0, regenerated.stdout.decode() + regenerated.stderr.decode()
    assert decode_record_json(regenerated.stdout) == finished


def test_core_config_resume_preserves_prefix(core_case: tuple) -> None:
    core, consent = core_case
    harness.configured_campaign(core, prepare_only=True, preparation_consent=consent)
    partial = harness.configured_campaign(core, preparation_consent=consent, stop_after=6)
    assert not partial["complete"] and partial["grade_counts"] == {"pass": 6}
    continued = harness.configured_campaign(core, preparation_consent=consent, stop_after=1)
    assert continued["grade_counts"] == {"pass": 7}
    spec, starts, results, faults = harness.load_campaign_bundles((Path(core.output_root) / "campaign",))
    assert len(starts) == len(results) == 7 and not faults
    assert len({start.key for start in starts}) == 7
    assert {entry[0] for entry in spec.schedule[:6]} == {"T14", "T23"}


@pytest.mark.parametrize("field,value", [("prior_exposure_acknowledged", False), ("action", "launch"),
    ("source_commit", "HEAD"), ("task_ids", ("T14",)), ("approval_quote", ""), ("corpus_objects", {})])
def test_preparation_consent_rejects_incomplete_authority(core_case: tuple, field: str, value: object) -> None:
    _, consent = core_case
    with pytest.raises(RecordIntegrityError):
        replace(consent, **{field: value})


def test_config_cannot_supply_or_recover_consent(config: CampaignConfig) -> None:
    raw = record_dict(config)
    raw["grant"] = {}
    with pytest.raises(RecordIntegrityError):
        CampaignConfig.from_dict(raw)
    with pytest.raises(RecordIntegrityError):
        decode_record_json(b'{"guidance":"full_help","guidance":"discovery"}')


def test_live_config_without_grant_does_not_read_or_create(config: CampaignConfig) -> None:
    live = replace(config, command=(), claude_executable="/missing/claude",
        model="claude-haiku-4-5-20251001", thinking_policy="disabled")
    with pytest.raises(RecordIntegrityError, match="explicitly supplied grant"):
        harness.configured_campaign(live)
    assert not Path(config.output_root).exists()


def test_config_fixture_does_not_assume_producer_directory_names(tmp_path: Path, cli_pins: dict) -> None:
    replicas = {}
    for condition, pin in cli_pins.items():
        directory = tmp_path / "fresh-builds" / condition.value
        directory.mkdir(parents=True)
        executable = directory / "md"
        shutil.copy2(pin.executable, executable)
        replica = replace(pin, executable=str(executable))
        (directory / "pin.json").write_text(json.dumps(record_dict(replica)))
        replicas[condition] = replica
    configured = config.__wrapped__(tmp_path / "consumer", replicas)
    proposal = harness.configured_campaign(configured, prepare_only=True)
    assert proposal["authorization"] == "not granted"


def local_test_configured_native_canary(config: CampaignConfig, tmp_path: Path) -> None:
    from bench.test_claude_containment import scripted_provider
    executable = os.environ["MDTOOLS_U5_RUNNER"]
    with scripted_provider("printf 'ready\\n' > input.md") as (endpoint, observations):
        native = replace(config, task_ids=("cli-canary",), command=(),
            claude_executable=executable, endpoint=endpoint, model="claude-haiku-4-5-20251001",
            thinking_policy="disabled", timeout_seconds=20, guidance="discovery")
        path = tmp_path / "native-config.json"
        path.write_text(json.dumps(record_dict(native)))
        entry = [sys.executable, "-I", harness.__file__]
        for mode in ("--prepare-config", "--run-config"):
            run = subprocess.run([*entry, mode, str(path)], capture_output=True, timeout=60)
            assert run.returncode == 0, run.stdout.decode() + run.stderr.decode()
        report = decode_record_json(run.stdout)
        assert report["complete"] and report["grade_counts"] == {"pass": 3}
        assert observations
