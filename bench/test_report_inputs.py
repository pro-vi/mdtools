"""Synthetic subprocess/disk campaigns; never reads the task corpus or providers."""
from __future__ import annotations

from dataclasses import replace
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from bench import harness
from bench.command_policy import ClaudeRunner, CliCondition, stage_condition, resolve_toolkit
from bench.harness import (AttemptStore, BenchTask, StructuralDiffPolicy, campaign_attempt_name,
                           freeze_campaign, run_campaign)
from bench.manifest import CampaignSpec, LiveRunGrant, canonical_json, serial_schedule, sha256_file
from bench.report import attempt_report, report_campaign, summarize
from bench.test_trial_records import synthetic_cli_events, result as synthetic_result
from bench.trial_records import (AttemptKey, AttemptStart, ExecutionOutcome, Grade, Usage,
                                 RecordIntegrityError, record_dict)


def test_condition_measurement_totals_include_failures_and_retries() -> None:
    first = synthetic_result(execution=ExecutionOutcome("infrastructure_error", "transient_transport"),
        usage=Usage(input_tokens=2, output_tokens=3, cache_read_tokens=4, cache_creation_tokens=5,
            estimated_usd=0.1, elapsed_seconds=1, tool_output_bytes=2, source="synthetic_receipt", completeness="complete"))
    retried = synthetic_result(ordinal=1, grade=Grade("fail", "wrong"), usage=replace(first.usage, estimated_usd=0.2))
    legacy = replace(synthetic_result(usage=replace(first.usage, estimated_usd=0.4)),
        key=replace(first.key, condition="legacy"))
    results = [first, retried, legacy]
    summary = summarize((first.key.trial, legacy.key.trial),
        [AttemptStart(result.key, result.backend) for result in results], results)
    no_md = summary["cells"]["no-md"]
    assert no_md["coverage"]["estimated_usd"]["total"] == 0.3
    assert no_md["coverage"]["input_tokens"]["total"] == 4
    assert no_md["total_tokens"] == 28
    assert no_md["semantic_pass_rate"] == 0 and no_md["graded_trials"] == 1
    assert summary["cells"]["legacy"]["coverage"]["estimated_usd"]["total"] == 0.4


def test_unknown_condition_measurement_remains_unknown() -> None:
    result = synthetic_result(usage=Usage(input_tokens=0, source="synthetic_receipt", completeness="partial"))
    summary = summarize((result.key.trial,), [AttemptStart(result.key, result.backend)], [result])
    cell = summary["cells"]["no-md"]
    assert cell["coverage"]["input_tokens"]["total"] == 0
    assert cell["coverage"]["output_tokens"]["total"] is None
    assert cell["total_tokens"] is None


@pytest.fixture
def campaign_case(tmp_path: Path, cli_pins: dict) -> tuple:
    root = tmp_path.resolve()
    fixtures, expected = root / "fixtures", root / "expected"
    fixtures.mkdir()
    expected.mkdir()
    (fixtures / "input.md").write_bytes(b"before\n")
    (expected / "answer.md").write_bytes(b"after\n")
    policy = StructuralDiffPolicy("raw_bytes", False, False, False, False, False, False, False)
    # These IDs are synthetic, not corpus descriptions/inputs/expectations.
    tasks = [BenchTask(name, "Synthetic: write after.", ["input.md"], "answer.md", "file_contents", "synthetic", policy)
             for name in ("T14", "T23")]
    stub = stage_condition(None, root / "stub", toolkit=resolve_toolkit())
    conditions = {"no-md": stub, "legacy": cli_pins[CliCondition.LEGACY],
                  "current-compact": cli_pins[CliCondition.CURRENT_COMPACT]}
    events = synthetic_cli_events(final_text="synthetic finish")
    script = "from pathlib import Path; Path('input.md').write_bytes(b'after\\n'); print(" + repr("\n".join(json.dumps(event) for event in events)) + ")"
    command = (str(Path(sys.executable).resolve()), "-I", "-c", script)
    arguments = dict(fixture_root=fixtures, expected_root=expected, command=command,
                     conditions=conditions, event_format="claude_stream")
    spec = freeze_campaign(tasks, results_dir=root / "run", repetitions=2, **arguments)
    return root, tasks, spec, arguments


def publish_synthetic(spec: CampaignSpec, key: AttemptKey, path: Path, *,
                      execution: ExecutionOutcome = ExecutionOutcome("completed"),
                      grade: Grade | None = None, cost: float | None = 0.01,
                      denied: bool = False, crash: bool = False) -> object:
    store = AttemptStore(path)
    store.start(AttemptStart(key, "synthetic", reservation_usd=spec.reservation_usd))
    harness._write_private(path / "experiment.json", (canonical_json(record_dict(
        spec.members[spec.member_name(key.task_id, key.condition)])) + "\n").encode())
    if denied:
        store.append_event({"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": "synthetic-denial"})
    if crash:
        raise RuntimeError("synthetic crash after event")
    artifacts = {}
    for name in ("stdout.bin", "stderr.bin", "final_submission.bin"):
        harness._write_private(path / "artifacts" / name, b"synthetic")
        artifacts["artifacts/" + name] = sha256_file(path / "artifacts" / name)
    effective_grade = grade or (Grade("pass", "synthetic_match") if execution.kind == "completed" else Grade("not_run", execution.reason))
    if effective_grade.kind in ("pass", "fail") and not denied:
        from bench.neutral_scorer import SubmissionFormat, GRADER_VERSION
        member = spec.members[spec.member_name(key.task_id, key.condition)]
        if member.grader_version == GRADER_VERSION:
            policy = StructuralDiffPolicy("raw_bytes", False, False, False, False, False, False, False)
            observation = SubmissionFormat.observe(policy, "file_contents", b"")
            reference = "artifacts/submission_format.json"
            harness._write_private(path / reference, (canonical_json(record_dict(observation)) + "\n").encode())
            artifacts[reference] = sha256_file(path / reference)
    return store.finalize(execution=execution,
        grade=effective_grade,
        usage=Usage(estimated_usd=cost, source="synthetic_receipt" if cost is not None else "unavailable",
                    completeness="partial" if cost is not None else "unknown"),
        artifacts=artifacts, evidence_complete=True)


def test_three_condition_subprocess_campaign_report_parity(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    summary = run_campaign(spec, tasks, results_dir=root / "run", **arguments)
    assert summary["complete"] and summary["exit_code"] == 0
    assert summary["backend"] == "synthetic" and summary["requested_model"] is None
    assert summary["effort"] is None and summary["thinking_policy"] is None
    assert summary["grade_counts"] == {"pass": 12}
    assert all(cell["successes"] == 4 for cell in summary["cells"].values())
    assert summary == report_campaign((root / "run",))
    assert summary == json.loads((root / "run/report.json").read_bytes())
    assert summary["coverage"]["estimated_usd"]["total"] == pytest.approx(0.12)
    assert len(summary["comparisons"]) == 3 and not summary["core_study_complete"]
    assert summary["submission_formats"]["no-md"]["file_contents"] == {"pass": 4}
    command = [sys.executable, "-I", str(Path(harness.__file__).with_name("report.py")), str(root / "run")]
    direct = subprocess.run(command, capture_output=True, timeout=30)
    assert direct.returncode == 0 and json.loads(direct.stdout) == summary
    assert all(result["workflow_success_difference"]["estimate"] == 0 for result in summary["comparisons"])


def test_two_condition_subprocess_campaign_report_parity(campaign_case: tuple, original_pin) -> None:
    root, tasks, _, arguments = campaign_case
    arguments = {**arguments, "conditions": {"no-md": arguments["conditions"]["no-md"],
                                             "original-md": original_pin}}
    spec = freeze_campaign(tasks, results_dir=root / "baseline", repetitions=2, **arguments)
    summary = run_campaign(spec, tasks, results_dir=root / "baseline", **arguments)
    assert summary["complete"] and not summary["core_study_complete"]
    assert summary["grade_counts"] == {"pass": 8}
    assert set(summary["cells"]) == set(summary["submission_formats"]) == {"no-md", "original-md"}
    assert [(row["condition_a"], row["condition_b"]) for row in summary["comparisons"]] == [("original-md", "no-md")]
    assert summary == report_campaign((root / "baseline",))
    direct = subprocess.run([sys.executable, "-I", str(Path(harness.__file__).with_name("report.py")),
                             str(root / "baseline")], capture_output=True, timeout=30)
    assert direct.returncode == 0 and json.loads(direct.stdout) == summary


def test_two_condition_budget_and_missing_trials_remain_ineligible(campaign_case: tuple, original_pin) -> None:
    root, tasks, _, arguments = campaign_case
    arguments = {**arguments, "conditions": {"no-md": arguments["conditions"]["no-md"],
                                             "original-md": original_pin}}
    spec = freeze_campaign(tasks, results_dir=root / "baseline", repetitions=2,
                           grant_usd=0.015, reservation_usd=0.01, **arguments)
    summary = run_campaign(spec, tasks, results_dir=root / "baseline", **arguments)
    assert summary["coverage"]["estimated_usd"]["total"] == 0.01
    assert len(summary["missing_or_unresolved_trials"]) == 7
    assert not summary["complete"] and not summary["comparative_performance_eligible"]
    assert summary["comparisons"] == [] and set(summary["cells"]) == {"no-md", "original-md"}


@pytest.mark.parametrize("candidate", [False, True])
@pytest.mark.parametrize("state", ["completed", "configuration_error", "timed_out", "interrupted", "skipped"])
def test_paired_builds_preserve_attempt_outcomes(campaign_case: tuple, candidate_pin,
                                               candidate: bool, state: str) -> None:
    root, tasks, _, arguments = campaign_case
    arguments = dict(arguments)
    arguments["conditions"] = dict(arguments["conditions"])
    if candidate:
        arguments["conditions"]["current-compact"] = candidate_pin
    pin = arguments["conditions"]["current-compact"]
    arguments["compact_source_commit"] = pin.source_commit
    directory = root / "paired-outcome"
    spec = freeze_campaign(tasks, results_dir=directory, repetitions=1, retry_allowance=0, **arguments)
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        outcome = ExecutionOutcome("completed")
        if len(calls) == 1:
            if state == "configuration_error":
                outcome = ExecutionOutcome("infrastructure_error", "configuration_error")
            elif state == "timed_out":
                outcome = ExecutionOutcome("timed_out", "deadline")
            elif state == "interrupted":
                outcome = ExecutionOutcome("interrupted", "operator_interrupt")
        return publish_synthetic(spec, key, path, execution=outcome)
    summary = run_campaign(spec, tasks, results_dir=directory, _executor=execute,
                           stop_after=0 if state == "skipped" else None, **arguments)
    if state == "skipped":
        assert not calls and summary["grade_counts"] == {}
        assert len(summary["missing_or_unresolved_trials"]) == 6
        summary = run_campaign(spec, tasks, results_dir=directory, _executor=execute, **arguments)
    elif state == "configuration_error":
        assert len(calls) == 1 and summary["grade_counts"] == {"not_run": 1}
        assert summary["comparisons"] == [] and "configuration_error" in summary["faults"]
    elif state in ("timed_out", "interrupted"):
        assert summary["execution_counts"][state] == 1
        assert summary["grade_counts"] == {"not_run": 1, "pass": 5}
    else:
        assert summary["grade_counts"] == {"pass": 6}
    count = len(calls)
    resumed = run_campaign(spec, tasks, results_dir=directory, _executor=execute, **arguments)
    assert len(calls) == count and resumed == summary
    # The controller adds its current admission decision; the report derives
    # the same evidence fault but does not issue a launch/hold decision.
    assert {key: value for key, value in resumed.items() if key != "admission_hold"} == report_campaign((directory,))


def test_attempt_report_scalars_follow_selected_retry_not_input_order() -> None:
    first = synthetic_result(execution=ExecutionOutcome("infrastructure_error", "transient_transport"))
    second = synthetic_result(ordinal=1, grade=Grade("pass", "synthetic_match"))
    starts = [AttemptStart(first.key, "synthetic"), AttemptStart(second.key, "synthetic")]
    ordered = attempt_report(starts, [first, second])
    reversed_records = attempt_report(starts[::-1], [second, first])
    assert reversed_records == ordered
    assert reversed_records["execution"]["kind"] == "completed"
    assert reversed_records["grade"]["kind"] == "pass"
    assert reversed_records["disposition"]["selected"]["ordinal"] == 1
    with pytest.raises(RecordIntegrityError, match="unfinished"):
        attempt_report(starts, [first])


def test_default_cli_existing_result_is_structured_and_non_destructive(tmp_path: Path) -> None:
    output = tmp_path.resolve() / "existing"
    output.mkdir()
    marker = output / "retained"
    marker.write_bytes(b"do not overwrite")
    completed = subprocess.run([sys.executable, "-I", harness.__file__, "--offline-exercise", "--results-dir", str(output)],
        env={"PATH": "/usr/bin:/bin"}, capture_output=True, timeout=10)
    assert completed.returncode == 2
    message = json.loads(completed.stdout)
    assert message["complete"] is False and message["exit_code"] == 2 and message["comparisons"] == []
    assert "exists" in message["fault"].lower() and "results-dir" in message["help"]
    assert b"Traceback" not in completed.stderr
    assert list(output.iterdir()) == [marker] and marker.read_bytes() == b"do not overwrite"


def test_interrupted_resumed_subprocess_campaign_matches_uninterrupted(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    interrupted = run_campaign(spec, tasks, results_dir=root / "run", stop_after=4, **arguments)
    assert interrupted["exit_code"] == 1
    before = {path: path.read_bytes() for path in (root / "run/attempts").glob("*/result.json")}
    resumed = run_campaign(spec, tasks, results_dir=root / "run", **arguments)
    assert all(path.read_bytes() == content for path, content in before.items())
    uninterrupted = run_campaign(spec, tasks, results_dir=root / "uninterrupted", **arguments)
    for summary in (resumed, uninterrupted):
        for cell in summary["cells"].values():
            assert cell["coverage"]["elapsed_seconds"]["total"] > 0
            cell["coverage"].pop("elapsed_seconds")
        for comparison in summary["comparisons"]:
            comparison["successful_intersection_measurements"].pop("elapsed_seconds")
    for key in ("cells", "execution_counts", "grade_counts", "comparisons", "failures", "trials"):
        assert resumed[key] == uninterrupted[key]
    for measurement in ("estimated_usd", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "tool_output_bytes"):
        assert resumed["coverage"][measurement] == uninterrupted["coverage"][measurement]


@pytest.mark.parametrize("mutation", ["input", "expected", "prompt", "support", "command", "limit", "statistics", "policy", "runner", "toolkit", "grader", "harness", "configuration"])
def test_resume_rejects_all_changed_content_before_spawn(campaign_case: tuple, mutation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, spec, arguments = campaign_case
    run_campaign(spec, tasks, results_dir=root / "run", stop_after=2, **arguments)
    changed_tasks, changed_spec, changed_arguments = tasks, spec, dict(arguments)
    if mutation == "input":
        (arguments["fixture_root"] / "input.md").write_bytes(b"changed")
    elif mutation == "expected":
        (arguments["expected_root"] / "answer.md").write_bytes(b"changed")
    elif mutation == "prompt":
        changed_tasks = [replace(tasks[0], description="Changed synthetic prompt"), tasks[1]]
    elif mutation == "support":
        (arguments["fixture_root"] / "support.md").write_bytes(b"changed")
        changed_tasks = [replace(tasks[0], support_files=["support.md"]), tasks[1]]
    elif mutation == "command":
        changed_arguments["command"] = (*arguments["command"][:2], "-c", "print('changed')")
    elif mutation == "limit":
        changed_arguments["timeout_seconds"] = 9
    else:
        field = {"statistics": "statistical_settings", "policy": "answer_policy_sha256", "runner": "executable_sha256",
                 "toolkit": "toolkit_sha256", "grader": "grader_sha256", "harness": "harness_sha256", "configuration": "runner_configuration_sha256"}[mutation]
        value = {"seed": 1729, "reps": 9999} if mutation == "statistics" else {"synthetic-tool": "0" * 64} if mutation == "toolkit" else "0" * 64
        members = dict(spec.members)
        # Keep the new campaign internally matched so this case reaches the
        # saved-experiment resume check, not cross-condition validation.
        members = {name: replace(member, **{field: value}) for name, member in members.items()}
        changed_spec = replace(spec, members=members)
    calls = []
    with pytest.raises((RecordIntegrityError, ValueError)):
        run_campaign(changed_spec, changed_tasks, results_dir=root / "run", _executor=lambda *args: calls.append(args), **changed_arguments)
    assert calls == []
    assert len(list((root / "run/attempts").glob("*/result.json"))) == 2


def test_campaign_rejects_inconsistent_statistical_settings(campaign_case: tuple) -> None:
    _, _, spec, _ = campaign_case
    members = dict(spec.members)
    first = next(iter(members))
    members[first] = replace(members[first], statistical_settings={"seed": 0, "reps": 10000})
    with pytest.raises(RecordIntegrityError, match="common statistical"):
        replace(spec, members=members)


def test_campaign_round_trip_relocation_and_frozen_block_validation(campaign_case: tuple) -> None:
    _, _, spec, _ = campaign_case
    decoded = CampaignSpec.from_dict(json.loads(canonical_json(record_dict(spec))))
    assert decoded.identity == spec.identity and decoded.schedule == spec.schedule
    relocated = replace(spec, members={name: replace(member, locators={"runner": "/synthetic/moved"}) for name, member in spec.members.items()})
    assert relocated.identity == spec.identity
    invalid = list(spec.schedule)
    invalid[0], invalid[3] = invalid[3], invalid[0]
    with pytest.raises(RecordIntegrityError, match="serial trial blocks"):
        replace(spec, schedule=tuple(invalid))


def test_report_source_mismatch_retains_recorded_descriptive_counts(campaign_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, spec, arguments = campaign_case
    original = run_campaign(spec, tasks, results_dir=root / "run", **arguments)
    monkeypatch.setattr(harness, "harness_source_identity", lambda: "0" * 64)
    diagnostic = report_campaign((root / "run",))
    assert diagnostic["faults"] == ["changed_reporting_source"] and diagnostic["comparisons"] == []
    assert diagnostic["grade_counts"] == original["grade_counts"] and diagnostic["coverage"] == original["coverage"]
    assert diagnostic["source_mismatches"]["harness_sha256"]["current"] == "0" * 64


def test_actual_cli_controller_stop_resume_and_all_report_paths(campaign_case: tuple) -> None:
    root, _, _, _ = campaign_case
    repo = Path(harness.__file__).resolve().parent.parent
    pin_root = root / "pins"
    # Pins come from explicit verified builds/receipts, never installed md.
    source_pins = campaign_case[3]["conditions"]
    for folder, condition in (("legacy", "legacy"), ("current", "current-compact")):
        (pin_root / folder).mkdir(parents=True)
        (pin_root / folder / "pin.json").write_text(canonical_json({**record_dict(source_pins[condition]), "condition": condition}))
    campaign_root = root / "controller"
    command = [sys.executable, "-I", str(repo / "bench/harness.py"), "--offline-campaign",
               "--pin-root", str(pin_root), "--results-dir", str(campaign_root)]
    partial = subprocess.run([*command, "--stop-after", "3"], capture_output=True, timeout=30)
    assert partial.returncode == 1, partial.stderr.decode()
    before = {path: path.read_bytes() for path in (campaign_root / "attempts").glob("*/result.json")}
    resumed = subprocess.run(command, capture_output=True, timeout=30)
    assert resumed.returncode == 0, resumed.stdout.decode() + resumed.stderr.decode()
    summary = json.loads(resumed.stdout)
    assert len(before) == 3 and all(path.read_bytes() == content for path, content in before.items())
    assert summary == report_campaign((campaign_root,))
    report = subprocess.run([sys.executable, "-I", str(repo / "bench/harness.py"), "--report-bundle", str(campaign_root)], capture_output=True, timeout=30)
    assert report.returncode == 0 and json.loads(report.stdout) == summary


def test_duplicate_bundle_and_missing_trials_are_diagnostic(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    partial = run_campaign(spec, tasks, results_dir=root / "run", stop_after=1, **arguments)
    assert len(partial["missing_or_unresolved_trials"]) == 11 and partial["comparisons"] == []
    shutil.copytree(root / "run", root / "copy")
    with pytest.raises(RecordIntegrityError, match="duplicate"):
        report_campaign((root / "run", root / "copy"))
    cli = subprocess.run([sys.executable, "-I", str(Path(harness.__file__).with_name("report.py")), str(root / "run"), str(root / "copy")], capture_output=True, timeout=10)
    assert cli.returncode == 2 and json.loads(cli.stdout)["comparisons"] == []


def test_campaign_lock_excludes_second_controller(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    run_campaign(spec, tasks, results_dir=root / "run", stop_after=0, **arguments)
    with (root / "run/.campaign.lock").open("r+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            run_campaign(spec, tasks, results_dir=root / "run", **arguments)


def test_nested_campaign_control_directories_are_private(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    directory = root / "new-parent" / "new-control" / "campaign"
    run_campaign(spec, tasks, results_dir=directory, stop_after=1, **arguments)
    assert all(path.stat().st_mode & 0o777 == 0o700 for path in (root / "new-parent", root / "new-parent/new-control", directory))
    assert all(path.stat().st_mode & 0o777 == 0o700 for path in directory.rglob("*") if path.is_dir())
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in directory.rglob("*") if path.is_file())


def test_invalid_grader_holds_actual_subprocess_campaign(campaign_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, spec, arguments = campaign_case
    calls = []
    def invalid_grade(*args, **kwargs):
        calls.append(1)
        return object()
    monkeypatch.setattr(harness, "grade_submission", invalid_grade)
    summary = run_campaign(spec, tasks, results_dir=root / "run", **arguments)
    assert len(calls) == 1 and summary["faults"] == ["grader_unavailable"]
    assert summary["exit_code"] == 1 and summary["grade_counts"] == {"unavailable": 1}
    assert summary["coverage"]["estimated_usd"]["total"] == 0.01


@pytest.mark.parametrize("position", [0, 7])
def test_permission_event_survives_actual_controller_crash(campaign_case: tuple, position: int) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, prefix_length=6, grant_usd=1, reservation_usd=0.1)
    run_campaign(spec, tasks, results_dir=root / "run", stop_after=position, **arguments)
    key = AttemptKey(spec.identity, *spec.schedule[position], 0)
    path = root / "run/attempts" / campaign_attempt_name(key)
    repo = str(Path(harness.__file__).resolve().parent.parent)
    script = "\n".join([
        "import os, sys; from pathlib import Path; sys.path.insert(0, " + repr(repo) + ")",
        "from bench.harness import AttemptStore",
        "from bench.trial_records import AttemptKey, AttemptStart",
        "key = AttemptKey(**" + repr(record_dict(key)) + ")",
        "store = AttemptStore(Path(" + repr(str(path)) + "))",
        "store.start(AttemptStart(key, 'synthetic', reservation_usd=0.1))",
        "store.append_event({'type':'system','subtype':'permission_denied','tool_name':'Bash','tool_use_id':'synthetic-crash'})",
        "os._exit(81)",
    ])
    crashed = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, timeout=10)
    assert crashed.returncode == 81, crashed.stderr.decode()
    assert not (path / "result.json").exists() and not (path / "experiment.json").exists()
    calls = []
    resumed = run_campaign(spec, tasks, results_dir=root / "run", _executor=lambda *args: calls.append(args), **arguments)
    assert calls == [] and resumed["exit_code"] == 1 and "permission_denied" in resumed["faults"]
    assert resumed["coverage"]["budget"]["unresolved_reservation_usd"] == 0.1
    assert resumed["comparisons"] == []


@pytest.mark.parametrize("cost", [None, 0.0, 0.02])
def test_budget_hold_precedes_effect_and_retains_unknown_reservation(campaign_case: tuple, cost: float | None) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, grant_usd=0.02, reservation_usd=0.01)
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        return publish_synthetic(spec, key, path, cost=cost)
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    if cost is None:
        assert len(calls) == 1 and summary["admission_hold"] == "unknown_estimated_cost"
        assert summary["coverage"]["estimated_usd"]["total"] is None
        assert summary["coverage"]["budget"]["unresolved_reservation_usd"] == 0.01
    elif cost == 0:
        assert len(calls) == 12 and summary["exit_code"] == 0
        assert summary["coverage"]["estimated_usd"]["total"] == 0
    else:
        assert len(calls) == 1 and summary["admission_hold"] == "grant_exhausted"
        assert summary["coverage"]["estimated_usd"]["total"] == 0.02


@pytest.mark.parametrize("missing_at", [0, 11])
def test_unknown_cost_withholds_report_even_on_final_trial(campaign_case: tuple, missing_at: int) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, grant_usd=1.0, reservation_usd=0.01)
    calls = []
    def execute(key, prior, path):
        cost = None if len(calls) == missing_at else 0.01
        calls.append(key)
        return publish_synthetic(spec, key, path, cost=cost)
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert not summary["complete"]
    assert summary["admission_hold"] == "unknown_estimated_cost"
    independent = report_campaign((root / "run",))
    assert not independent["complete"] and independent["comparisons"] == []
    assert independent["coverage"]["budget"]["unresolved_attempts"] == 1
    assert independent["coverage"]["estimated_usd"]["known_total"] == pytest.approx(missing_at * 0.01)
    assert len(calls) == missing_at + 1


def test_exact_decimal_budget_admits_last_authorized_reservation(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, grant_usd=0.3, reservation_usd=0.1)
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        return publish_synthetic(spec, key, path, cost=0.1)
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == 3 and summary["admission_hold"] == "grant_exhausted"


def test_retry_is_ordinal_and_retains_all_attempted_costs(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        if len(calls) == 1:
            return publish_synthetic(spec, key, path, execution=ExecutionOutcome("infrastructure_error", "transient_transport"), cost=0.03)
        return publish_synthetic(spec, key, path, cost=0.01)
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == 13 and calls[1].ordinal == 1 and calls[1].trial == calls[0].trial
    assert summary["cells"][calls[0].condition]["successes"] == 4
    assert summary["coverage"]["estimated_usd"]["total"] == pytest.approx(0.15)


@pytest.mark.parametrize("reason", ["authentication_error", "configuration_error", "model_mismatch", "receipt_integrity"])
def test_configuration_fault_stops_campaign_and_withholds_comparisons(campaign_case: tuple, reason: str) -> None:
    root, tasks, spec, arguments = campaign_case
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        return publish_synthetic(spec, key, path, execution=ExecutionOutcome("infrastructure_error", reason), cost=0.03)
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == 1 and summary["exit_code"] == 1 and reason in summary["faults"]
    assert not summary["comparative_performance_eligible"] and summary["comparisons"] == []
    resumed = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == 1 and resumed == summary


@pytest.mark.parametrize("position", [0, 7])
@pytest.mark.parametrize("crash", [False, True])
def test_permission_fault_survives_resume(campaign_case: tuple, position: int, crash: bool) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, prefix_length=6, grant_usd=1, reservation_usd=0.1)
    run_campaign(spec, tasks, results_dir=root / "run", stop_after=position, **arguments)
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        return publish_synthetic(spec, key, path, denied=True, crash=crash, cost=None,
            execution=ExecutionOutcome("infrastructure_error", "permission_denied"))
    if crash:
        with pytest.raises(RuntimeError, match="synthetic crash"):
            run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    else:
        summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
        assert summary["grade_counts"].get("not_run") == 1
    resumed = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == 1 and resumed["exit_code"] == 1
    assert "permission_denied" in resumed["faults"] and resumed["comparisons"] == []
    assert resumed["coverage"]["budget"]["unresolved_reservation_usd"] == 0.1
    regenerated = report_campaign((root / "run",))
    for field in ("faults", "cells", "comparisons", "coverage", "exit_code"):
        assert regenerated[field] == resumed[field]


def test_core_prefix_keys_occur_once() -> None:
    schedule = serial_schedule(tuple(f"T{n}" for n in range(1, 25)), core_study=True)
    keys = {(task, condition, 0) for task in ("T14", "T23") for condition in ("no-md", "legacy", "current-compact")}
    assert len(schedule) == len(set(schedule)) == 360 and set(schedule[:6]) == keys
    assert not (set(schedule[6:]) & keys)
    assert serial_schedule(tuple(f"T{n}" for n in range(1, 25)), core_study=True) == schedule


@pytest.mark.parametrize("failure", ["unavailable", "contract_error", "unresolved_packaging", "incomplete"])
def test_core_prefix_holds_before_next_spawn(campaign_case: tuple, failure: str) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, prefix_length=6)
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        if failure == "incomplete":
            return publish_synthetic(spec, key, path, execution=ExecutionOutcome("timed_out", "deadline"))
        return publish_synthetic(spec, key, path, grade=Grade("unavailable", failure))
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    # An incomplete prefix cannot be moved past, even after the first timeout
    # becomes an ordinary terminal disposition.
    assert len(calls) == 1 and summary["exit_code"] == 1 and summary["comparisons"] == []
    run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == 1


def test_ordinary_campaign_records_turn_limits_without_retry_or_hold(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        return publish_synthetic(spec, key, path, execution=ExecutionOutcome("budget_exhausted", "turn_limit"))
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == len(spec.schedule) and all(key.ordinal == 0 for key in calls)
    assert summary["complete"] and not summary["faults"]
    assert summary["grade_counts"] == {"not_run": len(spec.schedule)}
    assert all(row["disposition"]["kind"] == "operational_failed" for row in summary["trials"])
    assert summary == report_campaign((root / "run",))
    run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == len(spec.schedule)


def test_incomplete_first_prefix_execution_holds_even_with_complete_evidence(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, prefix_length=6)
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        return publish_synthetic(spec, key, path, execution=ExecutionOutcome("budget_exhausted", "turn_limit"))
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert len(calls) == 1 and summary["admission_hold"] == "incomplete_contract_prefix"
    assert report_campaign((root / "run",))["faults"] == ["incomplete_contract_prefix"]


def test_core_prefix_resume_and_zero_retries(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, prefix_length=6)
    first = run_campaign(spec, tasks, results_dir=root / "run", stop_after=3, **arguments)
    before = set((root / "run/attempts").iterdir())
    calls = []
    def execute(key, prior, path):
        calls.append(key)
        return publish_synthetic(spec, key, path, execution=ExecutionOutcome("infrastructure_error", "transient_transport"))
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert before.issubset(set((root / "run/attempts").iterdir())) and len(calls) == 1
    assert all(key.ordinal == 0 for key in calls) and summary["exit_code"] == 1
    assert spec.retry_allowance((spec.identity, *spec.schedule[6])) == 1


def test_supported_wrong_answers_remain_reportable_and_empty_intersection(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    spec = replace(spec, prefix_length=6)
    def execute(key, prior, path):
        return publish_synthetic(spec, key, path, grade=Grade("fail", "synthetic_wrong"), cost=0)
    summary = run_campaign(spec, tasks, results_dir=root / "run", _executor=execute, **arguments)
    assert summary["exit_code"] == 0 and summary["grade_counts"] == {"fail": 12}
    assert all(cell["successes"] == 0 for cell in summary["cells"].values())
    assert all(comparison["successful_intersection_cost"]["delta"] is None for comparison in summary["comparisons"])


def test_family_local_loss_does_not_complete_core_study(campaign_case: tuple) -> None:
    root, tasks, spec, arguments = campaign_case
    # Metadata-only schedule construction; all 24 task bodies are synthetic.
    synthetic = [replace(tasks[0], id=f"T{n}") for n in range(1, 25)]
    core = freeze_campaign(synthetic, results_dir=root / "core", core_study=True, **arguments)
    summary = run_campaign(core, synthetic, results_dir=root / "core", stop_after=6, **arguments)
    assert not summary["core_study_complete"] and len(summary["missing_or_unresolved_trials"]) == 354
    assert summary["comparisons"] == []
    with pytest.raises(RecordIntegrityError, match="360"):
        replace(core, schedule=tuple(entry for entry in core.schedule if entry[0] not in ("T14", "T23")),
                members={name: member for name, member in core.members.items() if not name.startswith(("T14/", "T23/"))}, prefix_length=0)


@pytest.fixture
def live_case(campaign_case: tuple, monkeypatch: pytest.MonkeyPatch) -> tuple:
    root, tasks, _, arguments = campaign_case
    # Invented configuration with launch spies. No Claude/version/auth action.
    runner = ClaudeRunner("/usr/bin/false", None, "claude-sonnet-5", "high", "adaptive", 30, 0.1)
    monkeypatch.setattr(ClaudeRunner, "verify", lambda self: None)
    monkeypatch.setattr(ClaudeRunner, "provenance_locators", lambda self: {"runner": self.executable,
        "runner_source": str(root / "synthetic-pruned-source"), "runner_pin_receipt": str(root / "synthetic-pin.json"),
        "runner_preserved_at": "synthetic timestamp"})
    profile = root / "synthetic-runtime-profile.sb"
    profile.write_bytes(b"synthetic runtime profile")
    monkeypatch.setattr(harness, "DYLD_PROFILE", profile)
    tasks = [replace(tasks[0], id="synthetic-canary")]
    args = {**arguments, "command": (), "claude": runner}
    spec = freeze_campaign(tasks, results_dir=root / "live", repetitions=1, retry_allowance=0,
                           grant_usd=0.3, reservation_usd=0.1, **args)
    grant = LiveRunGrant(spec.identity, runner.model, runner.effort, runner.thinking_policy, "canary",
        ("synthetic-canary",), ("no-md", "legacy", "current-compact"), (0,), 10, 30, 0.1, 0.3, 3, False, None)
    return root, tasks, spec, args, grant


def test_runner_checks_scale_with_inventories_not_task_count(live_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, _, args, _ = live_case
    checks = []
    monkeypatch.setattr(ClaudeRunner, "verify", lambda runner: checks.append(runner))
    sizes = []
    for count in (1, 4):
        checks.clear()
        cases = [replace(tasks[0], id=f"case-{i}", description=f"Write value {i}.") for i in range(count)]
        campaign = freeze_campaign(cases, results_dir=root / "scan", repetitions=1, **args)
        sizes.append(len(checks))
        assert all(runner is args["claude"] for runner in checks)
        for task in cases:
            for name, pin in args["conditions"].items():
                member = campaign.members[campaign.member_name(task.id, name)]
                separate = harness.prepare_agent(task, fixture_root=args["fixture_root"], expected_root=args["expected_root"],
                    results_dir=root / "scan", condition=pin, command=(), claude=args["claude"])
                assert separate.spec == member
    assert sizes[0] > 0 and sizes[0] == sizes[1]


@pytest.mark.parametrize("stage", ["freeze", "locked"])
def test_runner_changed_during_the_last_member_invalidates_the_inventory(campaign_case: tuple,
        monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    root, tasks, _, args = campaign_case
    executable = root / "runner"
    executable.write_bytes(b"#!/bin/sh\nexit 0\n")
    executable.chmod(0o700)
    args = {**args, "command": (str(executable),), "results_dir": root / "checked"}
    spec = freeze_campaign(tasks, **args)
    inspect = harness.harness_source_identity
    inspected = 0

    def replace_after_runner_digest():
        nonlocal inspected
        inspected += 1
        if inspected == len(spec.members):
            executable.write_bytes(b"#!/bin/sh\nexit 1\n")
        return inspect()

    monkeypatch.setattr(harness, "harness_source_identity", replace_after_runner_digest)
    with pytest.raises(RecordIntegrityError, match="runner changed"):
        if stage == "freeze":
            freeze_campaign(tasks, **args)
        else:
            run_campaign(spec, tasks, stop_after=0, **args)
    assert inspected == len(spec.members)
    assert not list((args["results_dir"] / "attempts").glob("*/started.json"))


def test_attempt_verifies_the_runner_again_after_inventory(live_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, spec, args, grant = live_case
    admit = harness.campaign_admission

    def refuse_changed_runner(runner):
        raise ValueError("runner replaced after inventory")

    def change_on_admission(*values, **options):
        action = admit(*values, **options)
        assert action.kind == "launch"
        monkeypatch.setattr(ClaudeRunner, "verify", refuse_changed_runner)
        return action

    monkeypatch.setattr(harness, "campaign_admission", change_on_admission)
    with pytest.raises(ValueError, match="runner replaced after inventory"):
        run_campaign(spec, tasks, results_dir=root / "live", live_grant=grant, **args)
    assert not list((root / "live/attempts").glob("*/started.json"))


@pytest.mark.parametrize("stage", ["prepare", "freeze", "locked"])
def test_invalid_guidance_precedes_runner_inspection(live_case: tuple, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    root, tasks, spec, args, grant = live_case
    inspected = []
    monkeypatch.setattr(ClaudeRunner, "verify", lambda runner: inspected.append(runner))
    with pytest.raises(ValueError, match="not a valid ToolGuidance"):
        if stage == "prepare":
            harness.prepare_agent(tasks[0], fixture_root=args["fixture_root"], expected_root=args["expected_root"],
                command=(), claude=args["claude"], results_dir=root / "single", guidance="unknown")
        elif stage == "freeze":
            freeze_campaign(tasks, results_dir=root / "invalid", guidance="unknown", **args)
        else:
            run_campaign(spec, tasks, results_dir=root / "live", live_grant=grant, guidance="unknown", stop_after=0, **args)
    assert not inspected


def test_runner_replacement_during_the_attempt_prompt_blocks_launch(campaign_case: tuple,
        monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, _, args = campaign_case
    runner = root / "runner"
    runner.write_bytes(b"#!/bin/sh\nexit 0\n")
    runner.chmod(0o700)
    args = {**args, "command": (str(runner),), "results_dir": root / "checked"}
    spec = freeze_campaign(tasks, **args)
    original = harness.build_prompt
    prompts = 0

    def build_prompt(*values, **options):
        nonlocal prompts
        prompt = original(*values, **options)
        prompts += 1
        if prompts == len(spec.members) + 1:  # the selected attempt, after every member of the locked scan
            runner.write_bytes(b"#!/bin/sh\nexit 1\n")
        return prompt

    monkeypatch.setattr(harness, "build_prompt", build_prompt)
    with pytest.raises(RecordIntegrityError, match="changed experiment content|runner changed"):
        run_campaign(spec, tasks, stop_after=1, **args)
    assert prompts == len(spec.members) + 1
    assert not list((args["results_dir"] / "attempts").glob("*/started.json"))


@pytest.mark.parametrize("during", ["build_prompt", "harness_source_identity", "native_profile"])
def test_runner_receipt_is_checked_after_building_the_attempt_profile(tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, during: str) -> None:
    from bench.test_harness_run_artifacts import synthetic_task

    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    binary = root / "runner"
    binary.write_bytes(b"#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    runner = ClaudeRunner(str(binary), "http://127.0.0.1:1", "claude-haiku-4-5-20251001", None, "disabled")
    receipt = root / "pin.json"
    receipt.write_text(json.dumps({"sha256": harness.CLAUDE_SHA256, "version_output": harness.CLAUDE_VERSION + " (Claude Code)",
        "source_path": str(root / "source"), "executable_path": str(binary)}))
    monkeypatch.setattr(ClaudeRunner, "verify", lambda runner: runner.provenance_locators())
    profile = root / "profile.sb"
    profile.write_bytes(b"synthetic profile")
    monkeypatch.setattr(harness, "DYLD_PROFILE", profile)
    args = dict(fixture_root=fixtures, expected_root=expected, results_dir=root / "result", command=(), claude=runner)
    assert harness.prepare_agent(task, **args).spec.locators["runner"] == str(binary)
    original = getattr(harness, during)

    def corrupt_receipt(*values, **options):
        result = original(*values, **options)
        receipt.write_text("{}")
        return result

    monkeypatch.setattr(harness, during, corrupt_receipt)
    with pytest.raises(ValueError, match="runner source/copy provenance mismatch"):
        harness.prepare_agent(task, **args)


def test_attempt_records_platform_after_preparing_its_native_profile(live_case: tuple,
        monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, _, args, _ = live_case
    observations = []
    profile = harness.native_profile

    def record(*values, **options):
        observations.append("profile")
        return profile(*values, **options)

    monkeypatch.setattr(harness, "native_profile", record)
    monkeypatch.setattr(harness, "bounded_platform", lambda: "after" if observations else "before")
    prepared = harness.prepare_agent(tasks[0], fixture_root=args["fixture_root"], expected_root=args["expected_root"],
        command=(), claude=args["claude"], condition=args["conditions"]["no-md"], results_dir=root / "record")
    assert observations and prepared.spec.platform_identity == "after"


@pytest.mark.parametrize("stage", ["freeze", "locked", "all_members"])
def test_a_temporary_runner_change_is_seen_by_the_affected_member(campaign_case: tuple,
        monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    root, tasks, _, args = campaign_case
    executable = root / "runner"
    original = b"#!/bin/sh\nexit 0\n"
    executable.write_bytes(original)
    executable.chmod(0o700)
    args = {**args, "command": (str(executable),), "results_dir": root / "checked"}
    spec = freeze_campaign(tasks, **args)
    prompt, inspect = harness.build_prompt, harness.harness_source_identity
    calls = 0

    def change_for_one_member(*values, **options):
        nonlocal calls
        result = prompt(*values, **options)
        calls += 1
        if calls == 2 or stage == "all_members":
            executable.write_bytes(b"#!/bin/sh\nexit 1\n")
        return result

    def restore_after_digest():
        if calls == 2 or stage == "all_members":
            executable.write_bytes(original)
        return inspect()

    monkeypatch.setattr(harness, "build_prompt", change_for_one_member)
    monkeypatch.setattr(harness, "harness_source_identity", restore_after_digest)
    with pytest.raises(RecordIntegrityError, match="shared runtime mismatch: executable_sha256|changed experiment content"):
        if stage != "locked":
            freeze_campaign(tasks, **args)
        else:
            run_campaign(spec, tasks, stop_after=0, **args)
    assert calls >= (1 if stage == "all_members" else 2) and executable.read_bytes() == original
    assert not list((args["results_dir"] / "attempts").glob("*/started.json"))


def test_invalid_condition_precedes_runner_inspection(live_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, spec, args, grant = live_case
    pins = dict(args["conditions"])
    first = spec.schedule[0][1]
    pins[first] = next(pin for name, pin in pins.items() if name != first)
    inspected = []
    monkeypatch.setattr(ClaudeRunner, "verify", lambda runner: inspected.append(runner))
    with pytest.raises(RecordIntegrityError, match="campaign condition pin changed"):
        run_campaign(spec, tasks, results_dir=root / "live", live_grant=grant, stop_after=0,
                     **{**args, "conditions": pins})
    assert not inspected


@pytest.mark.parametrize("authenticated", [True, False])
def test_valid_live_grant_reserves_before_auth_and_spawn_spy(live_case: tuple, monkeypatch: pytest.MonkeyPatch, authenticated: bool) -> None:
    root, tasks, spec, arguments, grant = live_case
    calls = []
    class SyntheticBoundary:
        def __init__(self, workspace):
            self.workspace = workspace
            for name in ("boundary.json", "profile.sb", "shell.json", "bash-eval-launcher"):
                harness._write_private(workspace / "control" / name, b"synthetic boundary")
        def verify(self):
            calls.append("boundary_verified")
        def parent_environment(self, runner):
            started = AttemptStore(self.workspace.parent).load()[0]
            assert started.reservation_usd == 0.1 and started.backend == "claude_cli"
            calls.append("auth_spy_after_reservation")
            return {"PATH": "/usr/bin:/bin"}
    monkeypatch.setattr(harness, "prepare_native_boundary", lambda workspace, *args, **kwargs: SyntheticBoundary(workspace))
    def check_auth(self, environment):
        assert environment == {"PATH": "/usr/bin:/bin"}
        calls.append("auth_checked_in_launch_environment")
        if not authenticated:
            raise ValueError("synthetic wrong account route")
    monkeypatch.setattr(ClaudeRunner, "verify_subscription", check_auth)
    original_spawn = harness.subprocess.Popen
    def no_provider_spawn(*args, **kwargs):
        if args[0][0] != "/usr/bin/false":
            return original_spawn(*args, **kwargs)
        calls.append("spawn_spy")
        raise OSError("synthetic blocked spawn")
    monkeypatch.setattr(harness.subprocess, "Popen", no_provider_spawn)
    summary = run_campaign(spec, tasks, results_dir=root / "live", live_grant=grant, **arguments)
    assert calls == ["boundary_verified", "auth_spy_after_reservation", "auth_checked_in_launch_environment"] + (["spawn_spy"] if authenticated else [])
    assert summary["exit_code"] == 1 and summary["coverage"]["budget"]["unresolved_reservation_usd"] == 0.1
    if not authenticated:
        _, starts, results, _ = harness.load_campaign_bundles((root / "live",))
        assert len(starts) == len(results) == 1
        assert results[0].execution == ExecutionOutcome("infrastructure_error", "authentication_error")
        assert results[0].grade.kind == "not_run"


@pytest.mark.parametrize("reason", ["cost_limit", "turn_limit"])
def test_accounted_cli_limit_overshoot_is_not_configuration_fault(live_case: tuple, reason: str) -> None:
    """Invented receipt amounts test policy, not a provider cost guarantee."""
    from bench.report import summarize
    _, _, spec, _, grant = live_case
    results = [replace(synthetic_result(), key=AttemptKey(spec.identity, *entry, 0),
        backend="claude_cli", requested_model=grant.model, observed_model=grant.model,
        usage=Usage(1, 1, 0, 0, 0.01, 1, 0, "claude_terminal", "complete")) for entry in spec.schedule]
    results[0] = replace(results[0], execution=ExecutionOutcome("budget_exhausted", reason),
        grade=Grade("not_run", reason), usage=replace(results[0].usage, estimated_usd=0.11))
    starts = [AttemptStart(r.key, r.backend, reservation_usd=grant.attempt_usd,
                           requested_model=r.requested_model) for r in results]
    action = harness.campaign_admission(spec, starts[:1], results[:1], [], live_grant=grant)
    assert action.kind == "launch" and action.key == starts[1].key
    summary = summarize(tuple((spec.identity, *entry) for entry in spec.schedule), starts, results, campaign=spec)
    assert summary["complete"] and summary["faults"] == []
    assert summary["grade_counts"] == {"pass": 2, "not_run": 1}
    assert sum(cell["successes"] for cell in summary["cells"].values()) == 2
    assert summary["coverage"]["estimated_usd"]["total"] == pytest.approx(0.13)
    costly = replace(results[0], usage=replace(results[0].usage, estimated_usd=0.21))
    action = harness.campaign_admission(spec, starts[:1], [costly], [], live_grant=grant)
    assert (action.kind, action.reason) == ("hold", "grant_exhausted")
    over = replace(costly, usage=replace(costly.usage, estimated_usd=0.31))
    summary = summarize(tuple((spec.identity, *entry) for entry in spec.schedule), starts[:1], [over], campaign=spec)
    assert not summary["complete"] and "campaign_cost_limit" in summary["faults"]
    assert summary["comparisons"] == []


@pytest.mark.parametrize("fault", ["completed", "incomplete", "wrong_model", "partial_usage"])
def test_unexplained_or_incomplete_overshoot_still_holds(live_case: tuple, fault: str) -> None:
    from bench.report import summarize
    _, _, spec, _, grant = live_case
    result = replace(synthetic_result(), key=AttemptKey(spec.identity, *spec.schedule[0], 0),
        backend="claude_cli", requested_model=grant.model, observed_model=grant.model,
        execution=ExecutionOutcome("budget_exhausted", "cost_limit"), grade=Grade("not_run", "cost_limit"),
        usage=Usage(1, 1, 0, 0, 0.11, 1, 0, "claude_terminal", "complete"))
    if fault == "completed":
        result = replace(result, execution=ExecutionOutcome("completed"), grade=Grade("pass", "synthetic_match"))
    elif fault == "incomplete":
        result = replace(result, evidence_complete=False)
    elif fault == "wrong_model":
        result = replace(result, observed_model="different-model")
    else:
        result = replace(result, usage=replace(result.usage, cache_read_tokens=None, completeness="partial"))
    starts = [AttemptStart(result.key, result.backend, reservation_usd=grant.attempt_usd,
                           requested_model=result.requested_model)]
    assert harness.campaign_admission(spec, starts, [result], [], live_grant=grant).kind == "hold"
    summary = summarize(tuple((spec.identity, *entry) for entry in spec.schedule), starts, [result], campaign=spec)
    assert not summary["complete"] and "attempt_cost_limit" in summary["faults"]


@pytest.mark.parametrize("fault", ["missing", "identity", "model", "limits", "attempt_budget", "phase"])
def test_live_grant_mismatch_stops_before_auth_or_spawn(live_case: tuple, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    root, tasks, spec, arguments, grant = live_case
    if fault == "missing":
        grant = None
    elif fault == "identity":
        grant = replace(grant, experiment_id="0" * 64)
    elif fault == "model":
        grant = replace(grant, model="invented-other-model")
    elif fault == "limits":
        grant = replace(grant, max_turns=2)
    elif fault == "attempt_budget":
        grant = replace(grant, attempt_usd=0.2)
    elif fault == "phase":
        grant = replace(grant, phase="public_pilot", prerequisite_experiment_id="0" * 64)
    calls = []
    monkeypatch.setattr(harness, "prepare_native_boundary", lambda *args, **kwargs: calls.append("boundary"))
    monkeypatch.setattr(harness.subprocess, "Popen", lambda *args, **kwargs: calls.append("spawn"))
    with pytest.raises(RecordIntegrityError):
        run_campaign(spec, tasks, results_dir=root / "live", live_grant=grant, **arguments)
    assert calls == [] and not (root / "live").exists()


def test_live_single_task_cannot_launch_outside_campaign(live_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, _, arguments, _ = live_case
    calls = []
    monkeypatch.setattr(harness, "prepare_native_boundary", lambda *args, **kwargs: calls.append("boundary"))
    with pytest.raises(RecordIntegrityError, match="campaign-locked"):
        harness.run_agent(tasks[0], fixture_root=arguments["fixture_root"], expected_root=arguments["expected_root"],
            command=(), results_dir=root / "live", claude=arguments["claude"], condition=arguments["conditions"]["no-md"])
    assert calls == []


@pytest.mark.parametrize("fault", [None, "missing", "failed_canary", "synthetic", "wrong_inventory", "source_drift", "partial_usage"])
def test_interface_diagnostic_grants_require_matching_successful_canaries(live_case: tuple,
        original_pin, candidate_pin, redesigned_pin, monkeypatch: pytest.MonkeyPatch, fault: str | None) -> None:
    from bench.manifest import INTERFACE_CONDITIONS, INTERFACE_TASK_IDS
    root, tasks, _, arguments, old_grant = live_case
    arguments = {**arguments, "conditions": {"original-md": original_pin, "current-compact": candidate_pin,
        "redesigned": redesigned_pin}, "compact_source_commit": candidate_pin.source_commit}
    canary = freeze_campaign(tasks, results_dir=root / "fresh-canary", repetitions=1, retry_allowance=0,
        grant_usd=0.3, reservation_usd=0.1, **arguments)
    canary_grant = replace(old_grant, experiment_id=canary.identity, conditions=INTERFACE_CONDITIONS)
    diagnostic_tasks = [replace(tasks[0], id=name) for name in INTERFACE_TASK_IDS]
    diagnostic = freeze_campaign(diagnostic_tasks, results_dir=root / "diagnostic", repetitions=1,
        retry_allowance=0, grant_usd=1.8, reservation_usd=0.1, **arguments)
    grant = replace(canary_grant, experiment_id=diagnostic.identity, phase="interface_diagnostic",
        task_ids=INTERFACE_TASK_IDS, campaign_usd=1.8, max_attempts=18, prerequisite_experiment_id=canary.identity)
    grant.assert_scope(diagnostic)
    replace(grant, conditions=tuple(reversed(INTERFACE_CONDITIONS))).assert_scope(diagnostic)
    for changes in ({"max_attempts": 17}, {"task_ids": INTERFACE_TASK_IDS[:-1]},
            {"repetitions": (0, 1)}, {"phase": "public_pilot"}):
        with pytest.raises(RecordIntegrityError):
            replace(grant, **changes).assert_scope(diagnostic)
    results = [replace(synthetic_result(), key=AttemptKey(canary.identity, *entry, 0),
        backend="claude_cli", requested_model=grant.model, observed_model=grant.model,
        usage=Usage(1, 1, 0, 0, 0.01, 1, 0, "claude_terminal", "complete")) for entry in canary.schedule]
    if fault == "failed_canary":
        results[0] = replace(results[0], grade=Grade("fail", "synthetic_mismatch"))
    elif fault == "synthetic":
        results[0] = replace(results[0], backend="synthetic", usage=replace(results[0].usage, source="synthetic_receipt"))
    elif fault == "partial_usage":
        results[0] = replace(results[0], usage=Usage(input_tokens=1, source="claude_terminal", completeness="partial"))
    elif fault in ("wrong_inventory", "source_drift"):
        if fault == "wrong_inventory":
            members = {name.replace("redesigned", "no-md"): member for name, member in canary.members.items()}
            schedule = tuple((task, "no-md" if condition == "redesigned" else condition, rep)
                             for task, condition, rep in canary.schedule)
            canary = replace(canary, members=members, schedule=schedule)
        else:
            canary = replace(canary, members={name: replace(member, harness_sha256="f" * 64)
                for name, member in canary.members.items()})
        grant = replace(grant, prerequisite_experiment_id=canary.identity)
        results = [replace(result, key=AttemptKey(canary.identity, *entry, 0))
                   for result, entry in zip(results, canary.schedule)]
    starts = [AttemptStart(result.key, result.backend, reservation_usd=0.1, requested_model=result.requested_model)
              for result in results]
    monkeypatch.setattr(harness, "load_campaign_bundles", lambda bundles: (canary, starts, results, []))
    monkeypatch.setattr(harness, "load_authorization_evidence", lambda directory, spec: (canary_grant, None))
    if fault is None:
        harness._assert_live_prerequisite(grant, root, diagnostic)
    else:
        with pytest.raises(RecordIntegrityError):
            harness._assert_live_prerequisite(grant, None if fault == "missing" else root, diagnostic)


@pytest.mark.parametrize("fault", [None, "missing", "failed_canary", "synthetic", "wrong_inventory", "source_drift", "partial_usage"])
@pytest.mark.parametrize("comparison", ["keyword", "flag_guidance"])
def test_keyword_grants_require_exact_scope_and_matching_canaries(live_case: tuple,
        redesigned_pin, keyword_pin, flag_pins, monkeypatch: pytest.MonkeyPatch, fault: str | None,
        comparison: str) -> None:
    from bench.command_policy import ToolGuidance
    from bench.manifest import FLAG_GUIDANCE_CONDITIONS, KEYWORD_CONDITIONS, KEYWORD_TASK_IDS
    root, tasks, _, arguments, old_grant = live_case
    conditions = KEYWORD_CONDITIONS if comparison == "keyword" else FLAG_GUIDANCE_CONDITIONS
    pins = {"redesigned": redesigned_pin, "keyword": keyword_pin} if comparison == "keyword" else flag_pins
    arguments = {**arguments, "conditions": pins, "guidance": ToolGuidance.REFERENCE}
    canary = freeze_campaign(tasks, results_dir=root / "keyword-canary", repetitions=1,
        retry_allowance=0, grant_usd=0.2, reservation_usd=0.1, **arguments)
    canary_grant = replace(old_grant, experiment_id=canary.identity, conditions=conditions,
        campaign_usd=0.2, max_attempts=2)
    canary_grant.assert_scope(canary)
    diagnostic = freeze_campaign([replace(tasks[0], id=name) for name in KEYWORD_TASK_IDS],
        results_dir=root / "keyword-diagnostic", repetitions=2, retry_allowance=0,
        grant_usd=2.4, reservation_usd=0.1, **arguments)
    grant = replace(canary_grant, experiment_id=diagnostic.identity, phase=comparison + "_diagnostic",
        task_ids=KEYWORD_TASK_IDS, repetitions=(0, 1), campaign_usd=2.4, max_attempts=24,
        prerequisite_experiment_id=canary.identity)
    grant.assert_scope(diagnostic)
    replace(grant, conditions=tuple(reversed(conditions))).assert_scope(diagnostic)
    for changes in ({"max_attempts": 23}, {"task_ids": KEYWORD_TASK_IDS[:-1]},
            {"repetitions": (0,)}, {"phase": "interface_diagnostic"}, {"campaign_usd": 3}):
        with pytest.raises(RecordIntegrityError):
            replace(grant, **changes).assert_scope(diagnostic)
    results = [replace(synthetic_result(), key=AttemptKey(canary.identity, *entry, 0),
        backend="claude_cli", requested_model=grant.model, observed_model=grant.model,
        usage=Usage(1, 1, 0, 0, 0.01, 1, 0, "claude_terminal", "complete")) for entry in canary.schedule]
    if fault == "failed_canary":
        results[0] = replace(results[0], grade=Grade("fail", "synthetic_mismatch"))
    elif fault == "synthetic":
        results[0] = replace(results[0], backend="synthetic", usage=replace(results[0].usage, source="synthetic_receipt"))
    elif fault == "partial_usage":
        results[0] = replace(results[0], usage=Usage(input_tokens=1, source="claude_terminal", completeness="partial"))
    elif fault == "wrong_inventory":
        other = dict(zip(conditions, ("no-md", "original-md")))
        canary = replace(canary, members={canary.member_name(name.rsplit("/", 1)[0], other[name.rsplit("/", 1)[1]]): member
            for name, member in canary.members.items()}, schedule=tuple((task, other[condition], repetition)
                for task, condition, repetition in canary.schedule))
    elif fault == "source_drift":
        canary = replace(canary, members={name: replace(member, harness_sha256="f" * 64)
            for name, member in canary.members.items()})
    if fault in ("wrong_inventory", "source_drift"):
        grant = replace(grant, prerequisite_experiment_id=canary.identity)
        results = [replace(result, key=AttemptKey(canary.identity, *entry, 0))
                   for result, entry in zip(results, canary.schedule)]
    starts = [AttemptStart(result.key, result.backend, reservation_usd=0.1, requested_model=result.requested_model)
              for result in results]
    monkeypatch.setattr(harness, "load_campaign_bundles", lambda bundles: (canary, starts, results, []))
    monkeypatch.setattr(harness, "load_authorization_evidence", lambda directory, spec: (canary_grant, None))
    if fault is None:
        harness._assert_live_prerequisite(grant, root, diagnostic)
    else:
        with pytest.raises(RecordIntegrityError):
            harness._assert_live_prerequisite(grant, None if fault == "missing" else root, diagnostic)


def test_live_pilot_cannot_inherit_missing_or_synthetic_canaries(live_case: tuple, campaign_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, _, arguments, grant = live_case
    public = [replace(tasks[0], id=name) for name in ("T1", "T2", "T10")]
    spec = freeze_campaign(public, results_dir=root / "live", repetitions=1, grant_usd=0.3, reservation_usd=0.1, **arguments)
    pilot_grant = replace(grant, experiment_id=spec.identity, phase="public_pilot", task_ids=("T1", "T2", "T10"), max_attempts=9,
                          prerequisite_experiment_id="0" * 64)
    calls = []
    monkeypatch.setattr(harness, "prepare_native_boundary", lambda *args, **kwargs: calls.append("boundary"))
    with pytest.raises(RecordIntegrityError, match="prerequisite"):
        run_campaign(spec, public, results_dir=root / "live", live_grant=pilot_grant, **arguments)
    _, synthetic_tasks, synthetic_spec, synthetic_args = campaign_case
    canaries = [replace(synthetic_tasks[0], id="synthetic-canary")]
    canary_spec = freeze_campaign(canaries, results_dir=root / "canary", repetitions=1, retry_allowance=0, **synthetic_args)
    run_campaign(canary_spec, canaries, results_dir=root / "canary", **synthetic_args)
    pilot_grant = replace(pilot_grant, prerequisite_experiment_id=canary_spec.identity)
    with pytest.raises(RecordIntegrityError, match="synthetic prerequisite"):
        run_campaign(spec, public, results_dir=root / "live", live_grant=pilot_grant, prerequisite_bundle=root / "canary", **arguments)
    assert calls == []


def test_live_grant_closed_core_scope_and_contract_acknowledgment(live_case: tuple) -> None:
    root, tasks, _, arguments, grant = live_case
    core_tasks = [replace(tasks[0], id=f"T{n}") for n in range(1, 25)]
    spec = freeze_campaign(core_tasks, results_dir=root / "core", core_study=True, grant_usd=40, reservation_usd=0.1, **arguments)
    core_grant = replace(grant, experiment_id=spec.identity, phase="core_study", task_ids=tuple(f"T{n}" for n in range(1, 25)),
                         repetitions=tuple(range(5)), campaign_usd=40, max_attempts=360, prerequisite_experiment_id="0" * 64)
    with pytest.raises(RecordIntegrityError, match="acknowledgment"):
        core_grant.assert_scope(spec)
    replace(core_grant, core_contract_risk_acknowledged=True).assert_scope(spec)
    with pytest.raises(RecordIntegrityError, match="scope"):
        replace(core_grant, task_ids=("T1", "T2", "T10"), core_contract_risk_acknowledged=True).assert_scope(spec)


def test_two_condition_grants_keep_exact_scope(live_case: tuple, original_pin) -> None:
    root, tasks, _, arguments, grant = live_case
    arguments = {**arguments, "conditions": {"no-md": arguments["conditions"]["no-md"], "original-md": original_pin}}
    canary = freeze_campaign(tasks, results_dir=root / "pair", repetitions=1, retry_allowance=0,
                             grant_usd=0.2, reservation_usd=0.1, **arguments)
    canary_grant = replace(grant, experiment_id=canary.identity, conditions=canary.conditions,
                           max_attempts=2, campaign_usd=0.2)
    canary_grant.assert_scope(canary)
    with pytest.raises(RecordIntegrityError, match="scope"):
        replace(canary_grant, conditions=("no-md", "legacy", "current-compact")).assert_scope(canary)
    core_tasks = [replace(tasks[0], id=f"T{number}") for number in range(1, 25)]
    core = freeze_campaign(core_tasks, results_dir=root / "pair-core", core_study=True,
                           grant_usd=4, reservation_usd=0.1, **arguments)
    core_grant = replace(canary_grant, experiment_id=core.identity, phase="core_study",
        task_ids=tuple(task.id for task in core_tasks), repetitions=tuple(range(5)),
        max_attempts=240, campaign_usd=4, prerequisite_experiment_id="0" * 64,
        core_contract_risk_acknowledged=True)
    core_grant.assert_scope(core)
    with pytest.raises(RecordIntegrityError, match="scope"):
        replace(core_grant, repetitions=(0,)).assert_scope(core)


def test_prerequisite_inventory_mismatch_rejects_before_attempt_loading(live_case: tuple, original_pin,
        monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, prior, arguments, grant = live_case
    arguments = {**arguments, "conditions": {"no-md": arguments["conditions"]["no-md"], "original-md": original_pin}}
    pilot_tasks = [replace(tasks[0], id=name) for name in ("T1", "T2", "T10")]
    pilot = freeze_campaign(pilot_tasks, results_dir=root / "pair-pilot", repetitions=1, retry_allowance=0,
                             grant_usd=0.6, reservation_usd=0.1, **arguments)
    monkeypatch.setattr(harness, "load_campaign_bundles", lambda bundles: (prior, [], [], []))
    with pytest.raises(RecordIntegrityError, match="selected conditions mismatch"):
        harness.assert_prerequisite(pilot, phase="public_pilot", bundle=root, prerequisite_experiment_id=prior.identity)


def test_original_compact_grants_and_prerequisites_keep_exact_inventory(live_case: tuple, original_pin,
        candidate_pin, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, prior, arguments, grant = live_case
    arguments = {**arguments, "conditions": {"no-md": arguments["conditions"]["no-md"],
        "original-md": original_pin, "current-compact": candidate_pin},
        "compact_source_commit": candidate_pin.source_commit}
    canary = freeze_campaign(tasks, results_dir=root / "selected", repetitions=1,
        retry_allowance=0, grant_usd=0.3, reservation_usd=0.1, **arguments)
    selected_grant = replace(grant, experiment_id=canary.identity, conditions=canary.conditions)
    selected_grant.assert_scope(canary)
    with pytest.raises(RecordIntegrityError, match="scope"):
        replace(selected_grant, conditions=("no-md", "legacy", "current-compact")).assert_scope(canary)
    with pytest.raises(RecordIntegrityError, match="prompt comparison"):
        replace(selected_grant, phase="prompt_comparison", prerequisite_experiment_id="0" * 64)
    pilot_tasks = [replace(tasks[0], id=name) for name in ("T1", "T2", "T10")]
    pilot = freeze_campaign(pilot_tasks, results_dir=root / "selected-pilot", repetitions=1,
        retry_allowance=0, grant_usd=0.9, reservation_usd=0.1, **arguments)
    pilot_grant = replace(selected_grant, experiment_id=pilot.identity, phase="public_pilot",
        task_ids=("T1", "T2", "T10"), campaign_usd=0.9, max_attempts=9,
        prerequisite_experiment_id=canary.identity)
    pilot_grant.assert_scope(pilot)
    for inventory in (("no-md", "legacy", "current-compact"), ("no-md", "original-md")):
        old = CampaignSpec({f"synthetic-canary/{condition}": next(iter(prior.members.values())) for condition in inventory},
            tuple(("synthetic-canary", condition, 0) for condition in inventory))
        monkeypatch.setattr(harness, "load_campaign_bundles", lambda bundles: (old, [], [], []))
        with pytest.raises(RecordIntegrityError, match="selected conditions mismatch"):
            harness.assert_prerequisite(pilot, phase="public_pilot", bundle=root,
                                       prerequisite_experiment_id=old.identity)
    core_tasks = [replace(tasks[0], id=f"T{number}") for number in range(1, 25)]
    core = freeze_campaign(core_tasks, results_dir=root / "selected-core", core_study=True,
        retry_allowance=0, grant_usd=11.6, reservation_usd=0.1, **arguments)
    core_grant = replace(selected_grant, experiment_id=core.identity, phase="core_study",
        task_ids=tuple(task.id for task in core_tasks), repetitions=tuple(range(5)),
        max_attempts=360, campaign_usd=11.6, prerequisite_experiment_id=pilot.identity,
        core_contract_risk_acknowledged=True)
    core_grant.assert_scope(core)
    with pytest.raises(RecordIntegrityError, match="scope"):
        replace(core_grant, repetitions=(0,)).assert_scope(core)


def test_original_compact_budget_hold_keeps_missing_trials_ineligible(campaign_case: tuple, original_pin,
        candidate_pin) -> None:
    root, tasks, _, arguments = campaign_case
    arguments = {**arguments, "conditions": {"no-md": arguments["conditions"]["no-md"],
        "original-md": original_pin, "current-compact": candidate_pin},
        "compact_source_commit": candidate_pin.source_commit}
    spec = freeze_campaign(tasks, results_dir=root / "selected-budget", repetitions=1,
        grant_usd=0.015, reservation_usd=0.01, **arguments)
    summary = run_campaign(spec, tasks, results_dir=root / "selected-budget", **arguments)
    assert summary["admission_hold"] == "grant_exhausted"
    assert summary["coverage"]["estimated_usd"]["total"] == 0.01
    assert len(summary["missing_or_unresolved_trials"]) == 5
    assert not summary["complete"] and not summary["comparative_performance_eligible"]
    assert summary["comparisons"] == [] and set(summary["cells"]) == set(spec.conditions)


@pytest.mark.parametrize("limited", [False, True])
def test_synthetic_live_shape_core_selection_retains_retry_cost(live_case: tuple, limited: bool) -> None:
    """Invented live-shaped records test selection only, not provider evidence."""
    root, tasks, _, arguments, _ = live_case
    core_tasks = [replace(tasks[0], id=f"T{n}") for n in range(1, 25)]
    spec = freeze_campaign(core_tasks, results_dir=root / "core", core_study=True, grant_usd=40, reservation_usd=0.1, **arguments)
    from bench.test_trial_records import result as shape_result
    from bench.report import summarize
    results = []
    for entry in spec.schedule:
        key = AttemptKey(spec.identity, *entry, 0)
        results.append(replace(shape_result(), key=key, backend="claude_cli", requested_model="claude-sonnet-5",
            observed_model="claude-sonnet-5", usage=Usage(0, 0, 0, 0, 0.01, 0, 0, "claude_terminal", "complete")))
    selected = results[6]
    failed = replace(selected, execution=ExecutionOutcome("infrastructure_error", "transient_transport"),
                     grade=Grade("not_run", "transient_transport"))
    results[6] = failed
    results.append(replace(selected, key=replace(selected.key, ordinal=1)))
    if limited:
        results[7] = replace(results[7], execution=ExecutionOutcome("budget_exhausted", "turn_limit"),
            grade=Grade("not_run", "turn_limit"))
    starts = [AttemptStart(result.key, result.backend, reservation_usd=0.1, requested_model=result.requested_model) for result in results]
    summary = summarize(tuple((spec.identity, *entry) for entry in spec.schedule), starts, results, campaign=spec)
    assert summary["core_study_complete"]
    assert summary["grade_counts"] == {"pass": 359 if limited else 360, "not_run": 2 if limited else 1}
    assert summary["coverage"]["estimated_usd"]["total"] == pytest.approx(3.61)


@pytest.mark.parametrize("fault", [None, "unknown_cost", "incomplete", "wrong_model", "synthetic"])
def test_core_prerequisite_accepts_accounted_pilot_turn_limit_only(live_case: tuple, monkeypatch: pytest.MonkeyPatch, fault: str | None) -> None:
    root, tasks, _, arguments, grant = live_case
    pilot_tasks = [replace(tasks[0], id=name) for name in ("T1", "T2", "T10")]
    pilot = freeze_campaign(pilot_tasks, results_dir=root / "pilot", repetitions=1,
        retry_allowance=0, grant_usd=0.9, reservation_usd=0.1, **arguments)
    pilot_grant = replace(grant, experiment_id=pilot.identity, phase="public_pilot",
        task_ids=("T1", "T2", "T10"), max_attempts=9, campaign_usd=0.9, prerequisite_experiment_id="0" * 64)
    core_tasks = [replace(tasks[0], id=f"T{n}") for n in range(1, 25)]
    core = freeze_campaign(core_tasks, results_dir=root / "core", core_study=True,
        grant_usd=40, reservation_usd=0.1, **arguments)
    core_grant = replace(grant, experiment_id=core.identity, phase="core_study",
        task_ids=tuple(f"T{n}" for n in range(1, 25)), repetitions=tuple(range(5)),
        max_attempts=360, campaign_usd=40, core_contract_risk_acknowledged=True,
        prerequisite_experiment_id=pilot.identity)
    results = [replace(synthetic_result(), key=AttemptKey(pilot.identity, *entry, 0),
        backend="claude_cli", requested_model="claude-sonnet-5", observed_model="claude-sonnet-5",
        usage=Usage(1, 1, 0, 0, 0.01, 1, 0, "claude_terminal", "complete")) for entry in pilot.schedule]
    limited = replace(results[0], execution=ExecutionOutcome("budget_exhausted", "turn_limit"),
        grade=Grade("not_run", "turn_limit"))
    if fault == "unknown_cost":
        limited = replace(limited, usage=Usage())
    elif fault == "incomplete":
        limited = replace(limited, evidence_complete=False)
    elif fault == "wrong_model":
        limited = replace(limited, observed_model="different-model")
    elif fault == "synthetic":
        limited = replace(limited, backend="synthetic", usage=replace(limited.usage, source="synthetic_receipt"))
    results[0] = limited
    starts = [AttemptStart(r.key, r.backend, reservation_usd=0.1, requested_model=r.requested_model) for r in results]
    # Only record loading is substituted; the prerequisite decision runs unchanged.
    monkeypatch.setattr(harness, "load_campaign_bundles", lambda bundles: (pilot, starts, results, []))
    monkeypatch.setattr(harness, "load_authorization_evidence", lambda directory, spec: (pilot_grant, None))
    if fault is None:
        harness._assert_live_prerequisite(core_grant, root, core)
    else:
        with pytest.raises(RecordIntegrityError):
            harness._assert_live_prerequisite(core_grant, root, core)


def test_grant_artifact_has_closed_identity_and_is_not_resume_authority(live_case: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    root, tasks, spec, arguments, grant = live_case
    summary = run_campaign(spec, tasks, results_dir=root / "live", live_grant=grant, stop_after=0, **arguments)
    evidence = json.loads((root / "live/authorization-evidence.json").read_bytes())
    assert evidence["grant_id"] == grant.identity
    assert evidence["grant"] == record_dict(grant)
    assert summary["authorization_evidence_is_launch_authority"] is False
    with pytest.raises(RecordIntegrityError, match="explicit scoped grant"):
        run_campaign(spec, tasks, results_dir=root / "live", **arguments)
    (root / "live/authorization-evidence.json").write_text(canonical_json({**evidence, "grant_id": "0" * 64}))
    with pytest.raises(RecordIntegrityError, match="digest mismatch"):
        report_campaign((root / "live",))
    with pytest.raises(RecordIntegrityError, match="changed live authorization"):
        run_campaign(spec, tasks, results_dir=root / "live", live_grant=grant, **arguments)
