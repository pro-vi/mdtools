"""Failure classification and admission proof using disposable local producers."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from bench import candidate_sandbox, harness, research
from bench import command_policy
from bench.claude_shell import process_state
from bench.test_claude_containment import NATIVE, synthetic_native_runner
from bench.test_research import assessed, candidate, research_case, synthetic_execution
from bench.trial_records import RecordIntegrityError


def register(case: dict, text: str, *, protected: bool = False) -> research.ResearchIteration:
    changed = candidate(case, text, protected=protected)
    item, _ = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": changed, "hypothesis": "Exercise the declared failure boundary."}, grant=case["grant"])
    return item


@pytest.fixture
def native_research_case(research_case: dict, synthetic_native_runner: dict) -> dict:
    case, native = research_case, synthetic_native_runner
    runner = native["runner"]
    config = replace(case["spec"].config, command=(), claude_executable=runner.executable,
        endpoint=runner.endpoint, model=runner.model, effort=runner.effort, thinking_policy=runner.thinking_policy)
    spec = research.ResearchSpec.create(config, case["spec"].preparation_consent,
        case["source"], case["spec"].initial_baseline, Path(case["spec"].cargo),
        controller_source_commit=case["spec"].controller_source_commit, route=case["spec"].route)
    case.update(spec=spec, grant=replace(case["grant"], research_id=spec.identity))
    research.initialize_research(spec, case["grant"])
    case["iteration"] = register(case, "warm-up recovery")
    case["native"] = native
    return case


@NATIVE
@pytest.mark.parametrize("failure", ["exit", "timeout", "registration", "spawn"])
def test_launcher_warmup_failure_stays_held_under_same_grant(native_research_case: dict,
        monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    case = native_research_case
    native = case["native"]
    frozen = (case["root"] / "authorization-evidence.json").read_bytes()
    native["failure"] = failure
    if failure == "timeout":
        monkeypatch.setattr(command_policy, "NATIVE_WARMUP_TIMEOUT_SECONDS", 0.1)
    for _ in (1, 2):
        held = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
        assert held["next_action"] == "inspect the hold; do not retry unfinished attempts"
        assert held["hold"] == "native_launcher_warmup_fault", held
        assert held["consecutive_warmup_faults"] == 1
        assert held["error"] in ("native_launcher_warmup_fault", "native_launcher_warmup_timeout")
        assert held["started_attempts"] == held["completed_attempts"] == 0
        assert held["spent_api_equivalent_usd"] == held["reserved_api_equivalent_usd"] == "0"
        assert not held["decisions"] and not native["provider_starts"]
        assert not list(case["root"].glob("iterations/*/*/campaign/attempts/*"))
        assert research.report_research(case["root"]) == held
    native["failure"] = None
    monkeypatch.setattr(command_policy, "NATIVE_WARMUP_TIMEOUT_SECONDS", 120)
    resumed = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert resumed == held and resumed["started_attempts"] == resumed["completed_attempts"] == 0
    assert not native["provider_starts"] and len(native["warmups"]) == 1
    assert (case["root"] / "authorization-evidence.json").read_bytes() == frozen
    assert not list(case["root"].glob("iterations/*/*/campaign/attempts/*"))


@NATIVE
@pytest.mark.parametrize("prior_progress", [False, True])
def test_first_warmup_fault_stops_dispatch_across_calls(native_research_case: dict,
                                                                  prior_progress: bool) -> None:
    case = native_research_case
    native = case["native"]
    if prior_progress:
        research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    prior_starts = len(native["provider_starts"])
    native["failure"] = "exit"
    for _ in (1, 2, 3):
        held = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
        assert held["next_action"] == "inspect the hold; do not retry unfinished attempts"
        assert held["consecutive_warmup_faults"] == 1
        assert held["started_attempts"] == prior_starts
        checked = subprocess.run([sys.executable, "-I", research.__file__, "report", str(case["root"])],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        assert checked.returncode == 1, checked.stderr.decode()
        assert json.loads(checked.stdout) == held
    warmups = len(native["warmups"])
    native["failure"] = None
    for _ in range(2):
        held = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
        assert len(native["provider_starts"]) == prior_starts, "provider dispatch crossed a saved hold"
        assert len(native["warmups"]) == warmups, "warm-up ran after a saved hold"
        assert held["consecutive_warmup_faults"] == 1
        assert held["next_action"] == "inspect the hold; do not retry unfinished attempts"
        assert held["hold"] == "native_launcher_warmup_fault"


@NATIVE
def test_successful_attempt_can_continue_but_a_later_warmup_fault_cannot(native_research_case: dict) -> None:
    case = native_research_case
    native = case["native"]
    advanced = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert advanced["started_attempts"] == 1 and advanced["consecutive_warmup_faults"] == 0
    advanced = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert advanced["started_attempts"] == 2 and advanced["consecutive_warmup_faults"] == 0
    native["failure"] = "exit"
    held = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert held["consecutive_warmup_faults"] == 1 and held["started_attempts"] == 2
    assert held["next_action"] == "inspect the hold; do not retry unfinished attempts"
    native["failure"] = None
    assert research.advance_research(case["root"], grant=case["grant"]) == held
    assert len(native["provider_starts"]) == 2


@NATIVE
@pytest.mark.parametrize("change", [{"ordinal": True}, {"started_attempts": 1}, {"iteration_id": "a" * 64}])
def test_warmup_fault_record_must_match_pending_dispatch(native_research_case: dict, change: dict) -> None:
    case = native_research_case
    case["native"]["failure"] = "exit"
    research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    path = case["root"] / "iterations/0001/warmup-faults/0/1.json"
    payload = json.loads(path.read_bytes())
    payload.update(change)
    path.write_text(json.dumps(payload))
    with pytest.raises(RecordIntegrityError, match="pending dispatch"):
        research.report_research(case["root"])
    with pytest.raises(RecordIntegrityError, match="pending dispatch"):
        research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert len(case["native"]["warmups"]) == 1 and not case["native"]["provider_starts"]


@NATIVE
def test_warmup_fault_sequence_cannot_have_a_gap(native_research_case: dict) -> None:
    case = native_research_case
    case["native"]["failure"] = "exit"
    research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    path = case["root"] / "iterations/0001/warmup-faults/0/1.json"
    path.rename(path.with_name("2.json"))
    with pytest.raises(RecordIntegrityError, match="fault sequence"):
        research.report_research(case["root"])
    assert not case["native"]["provider_starts"]


@NATIVE
@pytest.mark.parametrize("after_start", [False, True])
def test_retry_advice_requires_typed_fault_without_new_start(native_research_case: dict,
        monkeypatch: pytest.MonkeyPatch, after_start: bool) -> None:
    case = native_research_case
    original = harness.configured_campaign
    def fault(config, **kwargs):
        if kwargs.get("prepare_only"):
            return original(config, **kwargs)
        if after_start:
            original(config, **kwargs)
            raise command_policy.NativeWarmupError("synthetic warm-up error after admission")
        raise ValueError("native launcher warm-up lookalike without the checked type")
    monkeypatch.setattr(harness, "configured_campaign", fault)
    held = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert held["next_action"] == "inspect the hold; do not retry unfinished attempts"
    assert not list(case["root"].glob("iterations/*/warmup-faults/**/*.json")), "unsafe fault recorded as retryable"


@NATIVE
@pytest.mark.parametrize("failure", ["value", "os", "unreaped", "interrupt"])
def test_other_preparation_fault_keeps_working_report_and_blocks_spend(native_research_case: dict,
        monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    case = native_research_case
    native = case["native"]
    original = command_policy.native_profile
    error = {"value": ValueError("synthetic profile failure"), "os": OSError("synthetic staging failure"),
        "unreaped": subprocess.TimeoutExpired("synthetic warm-up reap", 5), "interrupt": KeyboardInterrupt()}[failure]
    def fail_profile(workspace, toolkit):
        if workspace != Path("/@attempt"):
            raise error
        return original(workspace, toolkit)
    monkeypatch.setattr(command_policy, "native_profile", fail_profile)
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    else:
        held = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
        assert held["state"] == "held"
    report = research.report_research(case["root"])
    assert report["hold"] == "missing_attempt_start"
    assert report["started_attempts"] == report["completed_attempts"] == 0
    assert report["spent_api_equivalent_usd"] == "0"
    assert report["reserved_api_equivalent_usd"] == "0"
    assert report["usage_known"] is False
    assert report["consecutive_warmup_faults"] == 0
    assert report["next_action"] == "inspect the hold; do not retry unfinished attempts"
    assert not native["provider_starts"]
    warmups = len(native["warmups"])
    monkeypatch.setattr(command_policy, "native_profile", original)
    assert research.advance_research(case["root"], grant=case["grant"], stop_after=1) == report
    assert len(native["warmups"]) == warmups and not native["provider_starts"]


@NATIVE
def test_unclean_warmup_fault_is_not_retryable(native_research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = native_research_case
    case["native"]["failure"] = "exit"
    monkeypatch.setattr(harness.shutil, "rmtree", lambda path: None)
    held = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert held["next_action"] == "inspect the hold; do not retry unfinished attempts"
    assert held["consecutive_warmup_faults"] == 0 and held["usage_known"] is False
    assert not list(case["root"].glob("iterations/*/warmup-faults/**/*.json"))
    assert not case["native"]["provider_starts"]


@NATIVE
def test_missing_start_never_reclassifies_a_saved_result_as_unspent(native_research_case: dict) -> None:
    case = native_research_case
    research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    directory = case["native"]["provider_starts"][0]
    saved = (directory / "result.json").read_bytes()
    (directory / "started.json").unlink()
    report = research.report_research(case["root"])
    assert report["hold"] == "missing_attempt_start" and report["usage_known"] is False
    assert research.advance_research(case["root"], grant=case["grant"], stop_after=1) == report
    assert len(case["native"]["provider_starts"]) == 1
    assert (directory / "result.json").read_bytes() == saved


@NATIVE
def test_hard_interruption_before_start_remains_reportable(native_research_case: dict) -> None:
    case = native_research_case
    research.advance_research(case["root"], grant=case["grant"], stop_after=0)
    config = research._configs(case["spec"], case["iteration"])["canary"]
    harness.configured_campaign(config, stop_after=0)
    child = research._Evidence(case["root"], case["spec"], [case["iteration"]]).campaign(case["iteration"], "canary").spec
    key = harness.AttemptKey(child.identity, *child.schedule[0], 0)
    directory = Path(config.output_root) / "campaign/attempts" / harness.campaign_attempt_name(key)
    payload = harness.record_dict(harness.AttemptStart(key, "synthetic", reservation_usd=child.reservation_usd,
        requested_model=config.model))
    program = (f"import sys,os,signal; sys.path.insert(0,{str(Path(research.__file__).resolve().parent.parent)!r}); "
        "from pathlib import Path; from bench.harness import AttemptStore,AttemptStart; "
        f"AttemptStore(Path({str(directory)!r})).start(AttemptStart.from_dict({payload!r}), "
        "prepare=lambda: os.kill(os.getpid(),signal.SIGKILL))")
    checked = subprocess.run([sys.executable, "-I", "-c", program], stdin=subprocess.DEVNULL,
        capture_output=True, timeout=30)
    assert checked.returncode == -signal.SIGKILL
    assert directory.is_dir() and not (directory / "started.json").exists()
    report = research.report_research(case["root"])
    assert report["hold"] == "missing_attempt_start" and report["usage_known"] is False
    assert research.advance_research(case["root"], grant=case["grant"], stop_after=1) == report
    assert not case["native"]["provider_starts"]


def test_transient_transport_holds_instead_of_scoring_candidate(synthetic_execution: dict) -> None:
    case = synthetic_execution
    case["receipt_terminal"] = ("error_during_execution", "transport_error")
    research.initialize_research(case["spec"], case["grant"])
    item = register(case, "transport scenario")
    result = research.advance_research(case["root"], grant=case["grant"], stop_after=3)
    assert result["hold"] == "transient_transport" and result["started_attempts"] == 3, result
    assert not result["decisions"]
    with pytest.raises(RecordIntegrityError, match="operational failure"):
        assessed(case, item)
    assert research.advance_research(case["root"], grant=case["grant"])["hold"] == "transient_transport"
    assert len(case["counts"]) == 3
    assert research.report_research(case["root"])["hold"] == "transient_transport"


def test_accounted_turn_limit_remains_an_unsuccessful_workflow(synthetic_execution: dict) -> None:
    case = synthetic_execution
    case["receipt_terminal"] = ("error_max_turns", "max_turns")
    research.initialize_research(case["spec"], case["grant"])
    item = register(case, "accounted turn limit")
    result = research.advance_research(case["root"], grant=case["grant"], stop_after=3)
    assert result["hold"] == "operator_stop" and result["started_attempts"] == 3, result
    waiting = assessed(case, item)
    assert (waiting.verdict, waiting.reason) == (None, research.AWAITING_SCHEDULE)


def test_failed_product_tests_reject_and_consume_the_only_slot(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, "test exit 101")
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["state"] == "finished" and result["started_attempts"] == 0, result
    assert result["decisions"][0]["reason"] == "product_tests_failed"
    assert result["decisions"][0]["verdict"] == "rejected"
    assert "assessment" not in result and "measurements" not in result  # nothing was measured, so nothing is reported
    assert research.report_research(case["root"]) == result
    assert research.advance_research(case["root"], grant=case["grant"]) == result
    with pytest.raises(RecordIntegrityError, match="iteration allowance exhausted"):
        register(case, "next hypothesis after failed tests")
    artifact = case["root"] / "iterations/0001/product-check.stdout"
    artifact.write_bytes(b"altered test evidence")
    with pytest.raises(RecordIntegrityError):
        research.report_research(case["root"])


@pytest.mark.parametrize("exit_code", [1, 9])
def test_unknown_product_test_exit_holds_without_rejection(research_case: dict, exit_code: int) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, f"test exit {exit_code}")
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["state"] == "held" and not result["decisions"] and result["started_attempts"] == 0
    with pytest.raises(RecordIntegrityError, match="controller hold forbids new proposal preparation"):
        register(case, "no next hypothesis while infrastructure is unknown")


def test_protected_rename_source_is_not_hidden_by_git(research_case: dict) -> None:
    case = research_case
    subprocess.run(["git", "config", "diff.renames", "true"], cwd=case["source"], check=True)
    subprocess.run(["git", "mv", "src/guard.rs", "src/cli/moved.rs"], cwd=case["source"], check=True)
    changed = case["commit"]()
    detected = subprocess.check_output(["git", "diff", "--name-status", "--find-renames",
        case["spec"].initial_baseline, changed], cwd=case["source"]).decode()
    assert "R100\tsrc/guard.rs\tsrc/cli/moved.rs" in detected
    assert research.scope_fault(case["spec"], changed) == "protected_product_path_changed"
    research.initialize_research(case["spec"], case["grant"])
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": changed, "hypothesis": "A rename must include its protected source."}, grant=case["grant"])
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["decisions"][0]["reason"] == "protected_product_path_changed"
    assert result["started_attempts"] == 0


def test_research_attempt_limit_stops_before_another_child(synthetic_execution: dict) -> None:
    case = synthetic_execution
    case["grant"] = replace(case["grant"], max_attempts=3)
    research.initialize_research(case["spec"], case["grant"])
    register(case, "small attempt allocation")
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["hold"] == "attempt_allowance_exhausted" and result["started_attempts"] == 3, result
    assert research.advance_research(case["root"], grant=case["grant"])["hold"] == "attempt_allowance_exhausted"
    assert len(case["counts"]) == 3


def test_research_iteration_limit_refuses_a_second_proposal(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, "protected proposal", protected=True)
    research.advance_research(case["root"], grant=case["grant"])
    assert research.report_research(case["root"])["state"] == "finished"
    with pytest.raises(RecordIntegrityError, match="iteration allowance exhausted"):
        register(case, "second protected proposal", protected=True)
    assert len(list((case["root"] / "iterations").iterdir())) == 1


def test_failed_canary_holds_before_assessment(synthetic_execution: dict) -> None:
    case = synthetic_execution
    case["fail_canary"] = True
    research.initialize_research(case["spec"], case["grant"])
    register(case, "failed canary scenario")
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["hold"] == "canary_failed" and not result["decisions"], result
    assert all(key.task_id == "cli-canary" for key in case["counts"])
    before = len(case["counts"])
    assert research.advance_research(case["root"], grant=case["grant"])["hold"] == "canary_failed"
    assert len(case["counts"]) == before == 2


def test_child_admission_hold_keeps_its_cause(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    original = harness.configured_campaign
    def hold(config, **kwargs):
        return original(config, **kwargs) if kwargs.get("prepare_only") else {"admission_hold": "live_attempt_limit"}
    monkeypatch.setattr(harness, "configured_campaign", hold)
    research.initialize_research(case["spec"], case["grant"])
    register(case, "child limit scenario")
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["hold"] == "live_attempt_limit" and result["started_attempts"] == 0, result


@pytest.mark.skipif(sys.platform != "darwin", reason="process identity oracle uses native macOS metadata")
def test_product_test_timeout_stops_descendants_not_sentinel(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    capture = candidate_sandbox.capture_command
    markers = []
    def bounded(argv, **kwargs):
        if candidate_sandbox.inner_argv(argv)[1:2] != ["test"]:
            return capture(argv, **kwargs)
        kwargs["timeout_seconds"] = 0.5
        try:
            return capture(argv, **kwargs)
        finally:  # the double's marker is in the sandbox's scratch, which is removed once the check ends
            markers.append(json.loads((Path(kwargs["env"]["TMPDIR"]) / "product-child.json").read_bytes()))
    monkeypatch.setattr(candidate_sandbox, "capture_command", bounded)
    sentinel = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    survivor = None
    try:
        research.initialize_research(case["spec"], case["grant"])
        register(case, "test hang")
        result = research.advance_research(case["root"], grant=case["grant"])
        assert result["state"] == "held" and not result["decisions"] and result["started_attempts"] == 0
        [marker] = markers
        assert marker["observed_alive"] is True
        survivor = process_state(marker["pid"])
        assert sentinel.poll() is None
        assert survivor is None or survivor.status == 5, "product-test descendant survived its controller timeout"
    finally:
        if survivor is not None and survivor.status != 5:
            current = process_state(survivor.identity.pid)
            if current is not None and current.identity == survivor.identity:
                os.kill(survivor.identity.pid, signal.SIGKILL)
        sentinel.terminate()
        sentinel.wait(timeout=5)


@pytest.mark.parametrize("guide", ["test fetch failure", "test disk full", "test quoted diagnostic"])
def test_general_cargo_error_does_not_reject_candidate(research_case: dict, guide: str) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, guide)
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["state"] == "held" and not result["decisions"] and result["started_attempts"] == 0, result


def test_coded_rustc_diagnostic_is_a_demonstrated_precheck_failure(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, "test rustc diagnostic")
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["decisions"][0]["reason"] == "product_tests_failed"
    assert research.report_research(case["root"]) == result


def test_dependency_cache_failure_precedes_admission(research_case: dict, tmp_path: Path) -> None:
    case = research_case
    marker = Path(case["spec"].cargo).with_name("fetch-exit")
    marker.write_text("101")
    with pytest.raises(RecordIntegrityError, match="dependency cache preflight"):
        research.prefetch_dependencies(case["spec"])
    # The command line fetches before it freezes anything, so a failed fetch leaves no root behind.
    spec_path, grant_path = tmp_path / "spec.json", tmp_path / "grant.json"
    spec_path.write_text(research.canonical_json(research.record_dict(case["spec"])))
    grant_path.write_text(research.canonical_json(research.record_dict(case["grant"])))
    assert research.main(["init", str(spec_path), "--grant", str(grant_path)]) == 2
    assert not (case["root"] / "research.json").exists()
    assert not (case["root"] / "iterations").exists()
    marker.unlink()
    assert research.main(["init", str(spec_path), "--grant", str(grant_path)]) == 0
    args = json.loads(marker.with_name("fetch-invoked.json").read_bytes())
    assert args == ["fetch", "--locked", "--offline"]
    assert register(case, "first admitted idea after cache repair").number == 1


def test_dependency_preflight_refuses_unpinned_manifest(research_case: dict) -> None:
    case = research_case
    (case["source"] / "Cargo.lock").write_text("uncommitted dependency drift")
    with pytest.raises(RecordIntegrityError, match="dependency manifest"):
        research.prefetch_dependencies(case["spec"])
    assert not Path(case["spec"].cargo).with_name("fetch-invoked.json").exists()


def test_product_verification_is_offline_and_rechecks_failure_diagnostic(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, "test exit 101")
    research.advance_research(case["root"], grant=case["grant"])
    directory = case["root"] / "iterations/0001"
    verification = json.loads((directory / "product-check.json").read_bytes())
    assert "--offline" in verification["argv"]
    for name in ("t5_progress.md", "t19_scale.md", "t21_frontmatter.md"):
        exported = case["root"] / "pins/0001/candidate/source/bench/inputs" / name
        assert exported.read_bytes() == (case["source"] / "bench/inputs" / name).read_bytes()
    (directory / "product-check.stdout").write_bytes(b"error: network unavailable\n")
    verification["artifacts"]["product-check.stdout"] = research.sha256_file(directory / "product-check.stdout")
    (directory / "product-check.json").write_text(research.canonical_json(verification))
    with pytest.raises(RecordIntegrityError, match="failure diagnostic"):
        research._product_verification(directory, case["spec"], exit_code=101)


def test_dependency_preflight_timeout_is_a_closed_failure(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired([case["spec"].cargo, "fetch"], 600)
    monkeypatch.setattr(research, "_run_product_check", timeout)
    with pytest.raises(RecordIntegrityError, match="dependency cache preflight"):
        research.prefetch_dependencies(case["spec"])
    assert not (case["root"] / "research.json").exists()


@pytest.mark.parametrize("path,change", [
    ("src/cli/read.rs", "new"), ("src/cli/deep/more.rs", "new"), ("src/data.rs", "new"), ("src/protocol.rs", "edit"),
    ("tests/cli.rs", "edit"), ("tests/cli_output.rs", "new"), ("src/lib.rs", "new"), ("src/guard.rs", "edit"),
    ("tests/smoke.rs", "new"), ("tests/cli.txt", "new"), ("Cargo.toml", "edit"), ("src/cli.rs", "new")])
def test_the_scope_rule_is_one_predicate_that_a_brief_and_the_fault_check_share(research_case: dict, path: str, change: str) -> None:
    case = research_case
    (case["source"] / path).parent.mkdir(parents=True, exist_ok=True)
    (case["source"] / path).write_text("edited\n" if change == "edit" else "new file\n")
    changed = case["commit"]()
    allowed = research.path_in_scope(path)
    assert (research.scope_fault(case["spec"], changed) is None) is allowed
    assert allowed is (path.startswith("src/cli/") or path in ("src/data.rs", "src/protocol.rs") or
                       (path.startswith("tests/cli") and path.endswith(".rs")))


@pytest.mark.parametrize("path", ["LICENSE", "CHANGELOG.md", "src/cli", "src/data.rs.bak", "src/protocol.rs/x", "tests", "tests/cli",
                                  "tests/cli.txt", "docs/plan.md", "", "src/cli.rs"])
def test_a_path_outside_the_scope_is_not_in_scope(path: str) -> None:
    assert research.path_in_scope(path) is False


def test_the_current_check_is_built_on_the_identity_mapping(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = research_case["spec"]
    current = research.current_identities(spec)
    assert set(current) == {"harness", "controller", "policy", "runtime"} and research.frozen_identities(spec) == current
    research._current(spec)
    monkeypatch.setattr(research, "current_identities", lambda value: {**current, "export_policy": "x" * 64})
    with pytest.raises(RecordIntegrityError, match="frozen evaluator"):
        research._current(spec)  # an identity added to the mapping reaches the check without another edit to it
    monkeypatch.setattr(research, "current_identities", lambda value: {**current, "harness": "0" * 64})
    with pytest.raises(RecordIntegrityError, match="frozen evaluator"):
        research._current(spec)
    monkeypatch.undo()
    for name, field in (("controller", "controller_sha256"), ("runtime", "runtime_sha256"), ("harness", "harness_sha256")):
        changed = replace(spec, **{field: "9" * 64})
        assert research.frozen_identities(changed)[name] == "9" * 64
        with pytest.raises(RecordIntegrityError, match="frozen evaluator"):
            research._current(changed)


def test_hold_codes_are_public_and_closed() -> None:
    assert isinstance(research.HOLD_CODES, frozenset) and {"operator_stop", "controller_fault", "canary_failed"} <= research.HOLD_CODES
    assert research._hold_code("canary_failed") == "canary_failed"
    assert research._hold_code("made_up") == research._hold_code(None) == research._hold_code(5) == "controller_fault"
    assert "made_up" not in research.HOLD_CODES


def test_measurement_keys_are_unique_metric_and_unit_names() -> None:
    keys = research.MEASUREMENT_KEYS
    assert len(set(keys)) == len(keys) and all(key.count(":") == 1 and all(key.split(":")) for key in keys)


def test_a_growing_rollout_is_bounded_at_its_last_complete_record(tmp_path: Path) -> None:
    trace = tmp_path / "rollout.jsonl"
    trace.write_bytes(b"")
    assert research.complete_trace_size(trace) == 0
    trace.write_bytes(b'{"a": 1}\n{"b": 2}\n{"c"')
    assert research.complete_trace_size(trace) == len(b'{"a": 1}\n{"b": 2}\n')
    trace.write_bytes(b"x" * 3_000_000 + b"\ntail")
    assert research.complete_trace_size(trace) == 3_000_001
    trace.write_bytes(b"no newline at all")
    assert research.complete_trace_size(trace) == 0


def test_the_goal_reading_check_is_public_and_returns_what_the_proof_binds(research_case: dict) -> None:
    identity = research_case["spec"].identity
    goal = {"status": "active", "objective": "Research " + identity, "threadId": "thread-1", "createdAt": 4}
    assert research.native_goal(goal, identity) == ("thread-1", 4, research.sha256_text("Research " + identity))
    for change in ({"status": "paused"}, {"objective": "Research another"}, {"objective": "Research " + identity + " & more"},
                   {"objective": "<" + identity + ">"}, {"threadId": ""}, {"threadId": 5}, {"createdAt": -1}, {"createdAt": True}):
        with pytest.raises(RecordIntegrityError):
            research.native_goal({**goal, **change}, identity)
    for bad in (None, "active", [], {}):
        with pytest.raises(RecordIntegrityError):
            research.native_goal(bad, identity)


def test_a_saved_record_is_read_by_name_and_never_through_a_symlink(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real/a.json").write_text('{"key": 1}')
    (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
    assert research.read_record(tmp_path / "real", "a.json") == {"key": 1}
    for root, name in ((tmp_path / "alias", "a.json"), (tmp_path / "real", "missing.json"), (tmp_path / "real", "../real/a.json")):
        with pytest.raises(ValueError):
            research.read_record(root, name)
