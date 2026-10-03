"""Failure classification and admission proof using disposable local producers."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from bench import harness, research
from bench.claude_shell import process_state
from bench.test_research import candidate, observations, research_case, synthetic_execution
from bench.trial_records import RecordIntegrityError


def register(case: dict, text: str, *, protected: bool = False) -> research.ResearchIteration:
    changed = candidate(case, text, protected=protected)
    item, _ = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": changed, "hypothesis": "Exercise the declared failure boundary."}, grant=case["grant"])
    return item


def test_transient_transport_holds_instead_of_scoring_candidate(synthetic_execution: dict) -> None:
    case = synthetic_execution
    case["receipt_terminal"] = ("error_during_execution", "transport_error")
    research.initialize_research(case["spec"], case["grant"])
    item = register(case, "transport scenario")
    result = research.advance_research(case["root"], grant=case["grant"], stop_after=3)
    assert result["hold"] == "transient_transport" and result["started_attempts"] == 3, result
    assert not result["decisions"]
    with pytest.raises(RecordIntegrityError, match="operational failure"):
        research._assessment(case["root"], case["spec"], item)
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
    assert research._assessment(case["root"], case["spec"], item)[1] == "awaiting_assessment_block"


def test_failed_product_tests_reject_and_allow_next_proposal(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, "test exit 101")
    result = research.advance_research(case["root"], grant=case["grant"])
    assert result["state"] == "ready" and result["started_attempts"] == 0, result
    assert result["decisions"][0]["reason"] == "product_tests_failed"
    assert result["decisions"][0]["verdict"] == "rejected"
    assert research.report_research(case["root"]) == result
    assert research.advance_research(case["root"], grant=case["grant"]) == result
    assert register(case, "next hypothesis after failed tests").number == 2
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
    with pytest.raises(RecordIntegrityError, match="unfinished iteration"):
        register(case, "no next hypothesis while infrastructure is unknown")


def test_protected_rename_source_is_not_hidden_by_git(research_case: dict) -> None:
    case = research_case
    subprocess.run(["git", "config", "diff.renames", "true"], cwd=case["source"], check=True)
    subprocess.run(["git", "mv", "src/guard.rs", "src/cli/moved.rs"], cwd=case["source"], check=True)
    changed = case["commit"]()
    detected = subprocess.check_output(["git", "diff", "--name-status", "--find-renames",
        case["spec"].initial_baseline, changed], cwd=case["source"]).decode()
    assert "R100\tsrc/guard.rs\tsrc/cli/moved.rs" in detected
    assert research._scope_fault(case["spec"], changed) == "protected_product_path_changed"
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


def test_research_iteration_limit_refuses_third_proposal(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    for number in (1, 2):
        register(case, f"protected proposal {number}", protected=True)
        research.advance_research(case["root"], grant=case["grant"])
    assert research.report_research(case["root"])["state"] == "finished"
    with pytest.raises(RecordIntegrityError, match="iteration allowance exhausted"):
        register(case, "third protected proposal", protected=True)
    assert len(list((case["root"] / "iterations").iterdir())) == 2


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


@pytest.mark.parametrize("policy,rows,verdict", [
    ({"success_loss_tolerance": 12}, observations(candidate_success=0), "inconclusive"),
    ({"strict_success_gain": 0}, observations(baseline_success=11, candidate_success=12,
        baseline=(100, 100, 1), candidate=(100, 100, 1)), "retained"),
    ({"resource_worsening": (1, 2)}, observations(candidate=(14000, 14000, Decimal("1.4"))), "inconclusive"),
    ({"strict_resource_gain": (1, 10)}, observations(candidate=(8000, 8000, Decimal("0.8"))), "retained")])
def test_selection_reads_declared_policy(monkeypatch: pytest.MonkeyPatch, policy: dict, rows: list, verdict: str) -> None:
    monkeypatch.setattr(research, "POLICY", {**research.POLICY, **policy})
    assert research.assess_blocks(rows)[0] == verdict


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
    communicate = subprocess.Popen.communicate
    def bounded(process, input=None, timeout=None):
        if len(process.args) > 1 and process.args[1] == "test":
            timeout = 0.5
        return communicate(process, input=input, timeout=timeout)
    monkeypatch.setattr(subprocess.Popen, "communicate", bounded)
    sentinel = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    survivor = None
    try:
        research.initialize_research(case["spec"], case["grant"])
        register(case, "test hang")
        result = research.advance_research(case["root"], grant=case["grant"])
        assert result["state"] == "held" and not result["decisions"] and result["started_attempts"] == 0
        marker = json.loads((case["root"] / "pins/0001/candidate/source/product-child.json").read_bytes())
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


def test_dependency_cache_failure_precedes_admission(research_case: dict) -> None:
    case = research_case
    marker = Path(case["spec"].cargo).with_name("fetch-exit")
    marker.write_text("101")
    with pytest.raises(RecordIntegrityError, match="dependency cache preflight"):
        research.initialize_research(case["spec"], case["grant"])
    assert not (case["root"] / "research.json").exists()
    assert not (case["root"] / "iterations").exists()
    marker.unlink()
    research.initialize_research(case["spec"], case["grant"])
    args = json.loads(marker.with_name("fetch-invoked.json").read_bytes())
    assert args == ["fetch", "--locked", "--offline"]
    assert register(case, "first admitted idea after cache repair").number == 1


def test_dependency_preflight_refuses_unpinned_manifest(research_case: dict) -> None:
    case = research_case
    (case["source"] / "Cargo.lock").write_text("uncommitted dependency drift")
    with pytest.raises(RecordIntegrityError, match="dependency manifest"):
        research.initialize_research(case["spec"], case["grant"])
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
        research.initialize_research(case["spec"], case["grant"])
    assert not (case["root"] / "research.json").exists()
