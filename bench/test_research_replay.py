"""Report identity and field integrity across frozen controller sources."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import sys
import venv

import pytest

from bench import research, research_replay
from bench.manifest import canonical_json, sha256_file
from bench.test_research import research_case
from bench.trial_records import RecordIntegrityError, record_dict


REPORT_FIELDS = (
    "state", "research_id", "exit_code", "hold", "iterations", "max_iterations",
    "baseline", "candidate", "task_ids", "started_attempts", "completed_attempts",
    "max_attempts", "spent_api_equivalent_usd", "reserved_api_equivalent_usd",
    "allocation_api_equivalent_usd", "decisions", "next_action",
    "saved_authorization_is_launch_authority", "fresh_validation", "consecutive_warmup_faults",
)


@pytest.fixture(params=[False, True], ids=["current", "historical"])
def replay_case(research_case: dict, request: pytest.FixtureRequest) -> dict:
    case = research_case
    source = case["source"]
    bench = Path(research.__file__).parent
    for path in [*bench.glob("*.py"), bench / "requirements.lock"]:
        shutil.copyfile(path, source / "bench" / path.name)
    historical = bool(request.param)
    if historical:
        reporter = source / "bench/research.py"
        reporter.write_text(reporter.read_text() + "\n# Preserved controller fixture.\n")
    subprocess.run(["git", "add", "--", "bench"], cwd=source, check=True)
    baseline = case["commit"]()
    config = replace(case["spec"].config, producer_commits={"baseline": baseline, "candidate": baseline})
    consent = replace(case["spec"].preparation_consent, source_commit=baseline)
    spec = research.ResearchSpec.create(config, consent, source, baseline, Path(case["spec"].cargo))
    spec = replace(spec, controller_sha256=sha256_file(source / "bench/research.py"))
    grant = replace(case["grant"], research_id=spec.identity)
    program = (
        "import json,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "from bench import research; from bench.manifest import canonical_json; "
        "data=json.load(sys.stdin); spec=research.ResearchSpec.from_dict(data['spec']); "
        "grant=research.ResearchGrant.from_dict(data['grant']); "
        "research.initialize_research(spec,grant); "
        "print(canonical_json(research.report_research(Path(spec.config.output_root))))"
    )
    initialized = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(source)],
        input=canonical_json({"spec": record_dict(spec), "grant": record_dict(grant)}).encode(),
        capture_output=True, check=True, timeout=30)
    report = json.loads(initialized.stdout)
    assert set(report) == set(REPORT_FIELDS)
    return {"root": case["root"], "report": report, "controller": spec.controller_sha256,
            "historical": historical, "source": source, "spec": spec}


def test_report_replays_under_its_frozen_controller(replay_case: dict) -> None:
    case = replay_case
    assert research_replay.replay_research(case["root"]) == case["report"]
    assert research_replay.verify_saved_report(case["root"], case["report"],
        controller_sha256=case["controller"]) == case["report"]
    if case["historical"]:
        with pytest.raises(RecordIntegrityError, match="frozen evaluator"):
            research.report_research(case["root"])


@pytest.mark.parametrize("field", [*REPORT_FIELDS, "unexpected_field"])
def test_changed_saved_report_is_rejected(replay_case: dict, field: str) -> None:
    case = replay_case
    changed = dict(case["report"], **{field: "altered report field"})
    with pytest.raises(RecordIntegrityError, match="saved report differs"):
        research_replay.verify_saved_report(case["root"], changed, controller_sha256=case["controller"])


def test_report_cannot_claim_another_controller(replay_case: dict) -> None:
    case = replay_case
    with pytest.raises(RecordIntegrityError, match="claimed controller"):
        research_replay.verify_saved_report(case["root"], case["report"], controller_sha256="f" * 64)


def test_edited_run_identity_is_rejected_before_source_execution(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = replay_case
    path = case["root"] / "research.json"
    raw = json.loads(path.read_bytes())
    raw["controller_sha256"] = "f" * 64
    path.write_text(canonical_json(raw))
    def forbidden(*args, **kwargs):
        pytest.fail("altered run identity reached source execution")
    monkeypatch.setattr(research_replay, "_export_reporter", forbidden)
    with pytest.raises(RecordIntegrityError, match="grant identity"):
        research_replay.replay_research(case["root"])


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
def test_isolated_reporter_names_missing_dependency(replay_case: dict,
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolated = tmp_path / "empty-python"
    venv.EnvBuilder(with_pip=False).create(isolated)
    executable = isolated / "bin/python"
    positive = subprocess.run([str(executable), "-I", "-c", "import json; print('isolated')"],
        capture_output=True, check=True, timeout=10)
    assert positive.stdout == b"isolated\n"
    monkeypatch.setattr(research_replay.sys, "executable", str(executable))
    with pytest.raises(RecordIntegrityError, match="isolated reporter missing module: tomli"):
        research_replay.replay_research(replay_case["root"])


@pytest.mark.parametrize("module", ["private-payload-sentinel", None, {"name": "private"}])
def test_dependency_diagnostic_uses_only_public_labels(module: object) -> None:
    error = research_replay.ReporterDependencyError(module)
    assert error.module == "unknown"
    assert str(error) == "isolated reporter missing module: unknown"


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
def test_historical_reporter_uses_longer_deadline(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    observed = []
    def slow_producer(argv, *, timeout_seconds=30, output_limit=1024 * 1024):
        # Virtual elapsed time makes this boundary test independent of host load.
        observed.append((timeout_seconds, output_limit))
        if 60 > timeout_seconds:
            raise ValueError("producer inspection deadline exceeded")
        return canonical_json(replay_case["report"]).encode()
    monkeypatch.setattr(research_replay, "inspect_producer", slow_producer)
    assert research_replay.replay_research(replay_case["root"]) == replay_case["report"]
    assert observed == [(3600, 1024 * 1024)]


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
def test_historical_reporter_timeout_is_bounded(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    def slow_producer(argv, *, timeout_seconds=30, output_limit=1024 * 1024):
        if 3601 > timeout_seconds:
            raise ValueError("producer inspection deadline exceeded")
        pytest.fail("historical replay admitted a producer past its fixed deadline")
    monkeypatch.setattr(research_replay, "inspect_producer", slow_producer)
    monkeypatch.setattr(sys, "argv", ["research_replay", str(replay_case["root"])])
    assert research_replay.main() == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"state": "invalid", "error": "report_replay_timeout"}
    assert captured.err == ""
    with pytest.raises(RecordIntegrityError, match="^report_replay_timeout$"):
        research_replay.replay_research(replay_case["root"])


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
@pytest.mark.parametrize("command", ["ls-tree", "archive"])
def test_historical_export_timeout_is_bounded(replay_case: dict, command: str,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    execute = research_replay._metadata_command
    observed = []
    def timed_out(argv, **kwargs):
        if list(argv[:2]) == ["git", command]:
            observed.append(kwargs["timeout_seconds"])
            raise subprocess.TimeoutExpired(["private-command-sentinel"], kwargs["timeout_seconds"],
                output=b"private-output-sentinel", stderr=b"private-stderr-sentinel")
        return execute(argv, **kwargs)
    monkeypatch.setattr(research_replay, "_metadata_command", timed_out)
    with pytest.raises(RecordIntegrityError, match="^report_replay_timeout$"):
        research_replay.replay_research(replay_case["root"])
    monkeypatch.setattr(sys, "argv", ["research_replay", str(replay_case["root"])])
    assert research_replay.main() == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"state": "invalid", "error": "report_replay_timeout"}
    assert captured.err == ""
    assert observed == [1800, 1800]
