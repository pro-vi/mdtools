"""Confirmation contracts on invented tasks and receipts; never a provider."""
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from bench import confirmation, harness, research
from bench.manifest import CORPUS_PATHS, DevelopmentPreparationConsent, canonical_json, sha256_file, sha256_text
from bench.test_research import research_case, synthetic_execution
from bench.trial_records import RecordIntegrityError, record_dict


def observations(cost: str = "0.005", success: bool = True) -> list[dict]:
    return [{"task": task, "role": role, "repetition": repetition,
             "success": True if role == "baseline" else success,
             "cost": Decimal("0.01" if role == "baseline" else cost)}
            for task in confirmation.selected_tasks() for role in ("baseline", "candidate") for repetition in range(2)]


@pytest.mark.parametrize("cost,verdict", [("0.005", "confirmed"), ("0.01", "inconclusive"), ("0.02", "not_confirmed")])
def test_frozen_resource_decisions_and_ties(cost: str, verdict: str) -> None:
    result = confirmation.assess(observations(cost))
    assert result["verdict"] == verdict
    assert result["promotion_allowed"] is False
    assert result["successes"] == {"baseline": 36, "candidate": 36}
    if verdict == "inconclusive":
        assert result["exact_probabilities"]["resource_benefit"] == "1"
    else:
        direction = "resource_benefit" if verdict == "confirmed" else "resource_loss"
        assert result["exact_probabilities"][direction] == "1/262144"


def test_correctness_guard_and_zero_success_are_not_confirmation() -> None:
    rows = observations()
    rows[2]["success"] = False
    assert confirmation.assess(rows)["verdict"] == "inconclusive"
    assert confirmation.assess(observations(success=False))["verdict"] == "inconclusive"
    for row in rows:
        if row["role"] == "candidate" and row["repetition"] == 0:
            row["success"] = False
    assert confirmation.assess(rows)["verdict"] == "not_confirmed"


def test_failed_attempt_costs_remain_in_primary_endpoint() -> None:
    rows = observations()
    for row in rows:
        if row["repetition"] == 0:
            row["success"] = False
            if row["role"] == "candidate":
                row["cost"] = Decimal("1")
    result = confirmation.assess(rows)
    assert result["verdict"] == "not_confirmed"
    assert Decimal(result["costs"]["candidate"]) == Decimal("18.09")


@pytest.mark.parametrize("change", ["missing", "duplicate", "unknown_cost", "nan", "negative", "truthy"])
def test_analysis_refuses_invalid_evidence(change: str) -> None:
    rows = observations()
    if change == "missing":
        rows.pop()
    elif change == "duplicate":
        rows.append(rows[0])
    elif change == "truthy":
        rows[0]["success"] = 1
    else:
        rows[0]["cost"] = {"unknown_cost": None, "nan": Decimal("NaN"), "negative": Decimal("-1")}[change]
    with pytest.raises(RecordIntegrityError):
        confirmation.assess(rows)


def test_exact_null_rank_counts_ties_conservatively() -> None:
    values = confirmation._sign_sums([Fraction(n) for n in range(1, 9)])
    passing = sum(Fraction(sum(other >= value for other in values), len(values)) <= Fraction(1, 20) for value in values)
    assert len(values) == 256 and passing == 10


# The six tasks the earlier research runs exposed, which confirmation leaves out.
PRIOR_TASKS = ("T1", "T2", "T9", "T10", "T17", "T22")


@pytest.fixture
def confirmation_case(synthetic_execution: dict) -> dict:
    case = synthetic_execution
    source = case["source"]
    bench = Path(confirmation.__file__).parent
    for path in [*bench.glob("*.py"), bench / "requirements.lock"]:
        shutil.copyfile(path, source / "bench" / path.name)
    shutil.copytree(bench / "confirmation", source / "bench/confirmation")
    original = json.loads((source / "bench/tasks/tasks.json").read_text())[0]
    (source / "bench/tasks/tasks.json").write_text(json.dumps([dict(original, id=task) for task in confirmation.CORE_TASK_IDS]))
    (source / "src/protocol.rs").write_text(confirmation.GUIDANCE + "baseline guide\n")
    candidate = case["commit"]()
    (source / "src/protocol.rs").write_text("baseline guide\n")
    control = case["commit"]()
    case["costs"] = {candidate: 0.005, control: 0.01}
    root = source / "runs/confirmation"
    prior = source / "runs/prior"
    prior.mkdir(parents=True)
    (prior / "research.json").write_text('{"record":"synthetic prior scope"}\n')
    starts = {}
    for task in PRIOR_TASKS:
        path = prior / ("iterations/0001/assessment/campaign/attempts/" + task + "/started.json")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"key": {"task_id": task}}))
        starts[str(path.relative_to(source))] = sha256_file(path)
    selection = {"unused_task_ids": list(confirmation.selected_tasks()), "task_list_sha256": confirmation.TASK_LIST_SHA256,
        "roots": [{"root": str(prior.relative_to(source)), "spec_sha256": sha256_file(prior / "research.json"),
                   "started_records": starts}]}
    config = replace(case["spec"].config, task_ids=confirmation.selected_tasks(), repetitions=2,
        timeout_seconds=180, campaign_usd=9.8, output_root=str(root / "assessment"), pin_root=str(root / "pins"),
        producer_commits={"baseline": control, "candidate": candidate})
    objects = {path: subprocess.check_output(["git", "rev-parse", f"{control}:{path}"], cwd=source).decode().strip() for path in CORPUS_PATHS}
    consent = DevelopmentPreparationConsent("Synthetic consent, not live authority.", str(source), control,
        objects, config.task_ids, (config.output_root,), True)
    spec = confirmation.ConfirmationSpec(config, consent, control, sha256_file(confirmation.__file__),
        harness.harness_source_identity(), sha256_file(research.__file__), research.runtime_identity(config),
        sha256_text(canonical_json(selection)), "Synthetic approval, not live authority.")
    case.update(confirmation=spec, selection=selection, root=root, candidate=candidate, control=control)
    return case


def prepare(case: dict) -> dict:
    return confirmation.prepare_confirmation(case["confirmation"], case["selection"], cargo=Path(case["spec"].cargo))


@pytest.mark.parametrize("field,value", [("repetitions", 3), ("timeout_seconds", 181), ("max_turns", 31),
    ("campaign_usd", 10), ("attempt_usd", 0.2), ("seed", 4), ("task_ids", ("T1",))])
def test_manifest_refuses_frozen_configuration_changes(confirmation_case: dict, field: str, value: object) -> None:
    spec = confirmation_case["confirmation"]
    with pytest.raises(RecordIntegrityError):
        replace(spec, config=replace(spec.config, **{field: value}))


def test_source_intervention_refuses_extra_changed_file(confirmation_case: dict) -> None:
    case = confirmation_case
    confirmation.verify_source_pair(case["confirmation"])
    (case["source"] / "src/guard.rs").write_text("changed unrelated product behavior\n")
    changed = case["commit"]()
    spec = replace(case["confirmation"], config=replace(case["confirmation"].config,
        producer_commits={"baseline": changed, "candidate": case["candidate"]}))
    with pytest.raises(RecordIntegrityError, match="guidance-only"):
        confirmation.verify_source_pair(spec)


def test_selection_refuses_new_exposure_and_missing_inventory(confirmation_case: dict) -> None:
    case = confirmation_case
    confirmation.verify_selection(case["confirmation"], case["selection"], current=True)
    path = case["source"] / "runs/prior/iterations/0001/assessment/campaign/attempts/new/started.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"key": {"task_id": "T3"}}))
    with pytest.raises(RecordIntegrityError, match="inventory changed"):
        confirmation.verify_selection(case["confirmation"], case["selection"], current=True)


def test_preparation_has_no_attempts_and_binds_child_evidence(confirmation_case: dict) -> None:
    case = confirmation_case
    result = prepare(case)
    assert result["provider_calls"] == 0 and not case["counts"]
    assert confirmation.report_confirmation(case["root"])["state"] == "ready"
    proposal_path = case["root"] / "canary/proposal.json"
    proposal = json.loads(proposal_path.read_bytes())
    member = next(iter(proposal["spec"]["members"]))
    proposal["spec"]["members"][member]["prompt_sha256"] = "f" * 64
    proposal["identity"] = confirmation.CampaignSpec.from_dict(proposal["spec"]).identity
    proposal_path.write_text(canonical_json(proposal))
    path = case["root"] / "prepared.json"
    data = json.loads(path.read_bytes()); data["campaigns"]["canary"] = proposal["identity"]
    path.write_text(json.dumps(data))
    with pytest.raises(RecordIntegrityError, match="authorization identity"):
        confirmation.report_confirmation(case["root"])


def test_complete_synthetic_confirmation_replays_and_counts_canaries(confirmation_case: dict) -> None:
    case = confirmation_case
    prepare(case)
    for count in range(74):
        report = confirmation.advance_confirmation(case["root"], grants=None)
        assert report["started_attempts"] == count + 1, report
        assert report["hold"] is None, report
    assert report["state"] == "finished" and report["analysis"]["verdict"] == "confirmed"
    assert report["spent_api_equivalent_usd"] == "0.555"
    assert report["started_attempts"] == report["completed_attempts"] == 74
    assert report["analysis"]["costs"] == {"baseline": "0.36", "candidate": "0.180"}
    assert report["promotion_allowed"] is report["launch_authority"] is report["fresh_validation"] is False
    saved = {path: path.read_bytes() for path in case["root"].glob("*/campaign/attempts/*/*.json")}
    assert confirmation.report_confirmation(case["root"]) == report
    assert confirmation.advance_confirmation(case["root"], grants=None) == report
    assert len(case["counts"]) == 74
    assert all(path.read_bytes() == payload for path, payload in saved.items())


@pytest.mark.parametrize("fault", ["unknown_cost", "transport", "permission", "crash"])
def test_fault_stops_before_another_attempt(confirmation_case: dict, fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    case = confirmation_case
    prepare(case)
    for _ in range(2):
        assert confirmation.advance_confirmation(case["root"], grants=None)["hold"] is None
    if fault == "unknown_cost":
        case["costs"] = {case["candidate"]: None, case["control"]: None}
    elif fault == "transport":
        case["receipt_terminal"] = ("error_during_execution", "transport_error")
    elif fault == "permission":
        case["deny"] = True
    elif fault == "crash":
        case["crash_after_start"] = True
    if fault == "crash":
        with pytest.raises(RuntimeError, match="synthetic crash"):
            confirmation.advance_confirmation(case["root"], grants=None)
        held = confirmation.report_confirmation(case["root"])
    else:
        held = confirmation.advance_confirmation(case["root"], grants=None)
    assert held["state"] == "held" and held["analysis"] is None
    assert held["started_attempts"] == 3
    def forbidden(*args, **kwargs):
        pytest.fail("held confirmation reached campaign execution again")
    monkeypatch.setattr(harness, "configured_campaign", forbidden)
    assert confirmation.advance_confirmation(case["root"], grants=None) == held
    assert len(case["counts"]) == 3


def test_failed_canary_stops_comparison(confirmation_case: dict) -> None:
    case = confirmation_case
    case["fail_canary"] = True
    prepare(case)
    held = confirmation.advance_confirmation(case["root"], grants=None)
    assert held["state"] == "held" and "canary_failed" in held["hold"]
    assert confirmation.advance_confirmation(case["root"], grants=None) == held
    assert len(case["counts"]) == 1


def test_source_pair_rejects_wrong_guidance_text(confirmation_case: dict) -> None:
    case = confirmation_case
    (case["source"] / "src/protocol.rs").write_text("unrelated replacement guide\n")
    changed = case["commit"]()
    spec = replace(case["confirmation"], config=replace(case["confirmation"].config,
        producer_commits={"baseline": changed, "candidate": case["candidate"]}))
    with pytest.raises(RecordIntegrityError, match="intervention differs"):
        confirmation.verify_source_pair(spec)


def test_new_research_root_invalidates_launch_selection(confirmation_case: dict) -> None:
    case = confirmation_case
    path = case["source"] / "runs/another/research.json"
    path.parent.mkdir()
    path.write_text('{}')
    with pytest.raises(RecordIntegrityError, match="root inventory"):
        confirmation.verify_selection(case["confirmation"], case["selection"], current=True)


def test_wrong_protocol_and_unknown_manifest_field_refuse(confirmation_case: dict) -> None:
    spec = confirmation_case["confirmation"]
    with pytest.raises(RecordIntegrityError, match="protocol"):
        replace(spec, protocol_sha256="f" * 64)
    with pytest.raises(RecordIntegrityError, match="manifest fields"):
        confirmation.ConfirmationSpec.from_dict(dict(record_dict(spec), unexpected=True))


def test_every_saved_report_field_is_checked(confirmation_case: dict) -> None:
    case = confirmation_case
    prepare(case)
    saved = confirmation.report_confirmation(case["root"])
    digest = case["confirmation"].implementation_sha256
    assert confirmation.verify_saved_confirmation(case["root"], saved, implementation_sha256=digest) == saved
    for field in (*saved, "unexpected"):
        with pytest.raises(RecordIntegrityError, match="saved confirmation report differs"):
            confirmation.verify_saved_confirmation(case["root"], dict(saved, **{field: "altered"}), implementation_sha256=digest)
    with pytest.raises(RecordIntegrityError, match="claimed confirmation implementation"):
        confirmation.verify_saved_confirmation(case["root"], saved, implementation_sha256="f" * 64)


def test_original_reporting_source_is_replayed(confirmation_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = confirmation_case
    prepare(case)
    previous = confirmation.report_confirmation(case["root"])
    module = case["source"] / "bench/confirmation.py"
    module.write_bytes(module.read_bytes() + b"\n# Synthetic historical implementation.\n")
    revision = case["commit"]()
    spec = replace(case["confirmation"], implementation_commit=revision, implementation_sha256=sha256_file(module))
    pair = (spec.implementation_sha256, spec.implementation_commit)
    root = case["root"]
    (root / "confirmation.json").write_text(canonical_json(record_dict(spec)))
    prepared = json.loads((root / "prepared.json").read_bytes())
    prepared["confirmation_id"] = spec.identity
    (root / "prepared.json").write_text(canonical_json(prepared))
    (root / "authorization-evidence.json").write_text(canonical_json({"confirmation_id":spec.identity,
        "approval_quote":spec.approval_quote,"prepared_sha256":sha256_file(root / "prepared.json"),"launch_authority":False}))
    with pytest.raises(RecordIntegrityError, match="reporting source"):
        confirmation.report_confirmation(root)
    # A historical implementation is exported only if it is one that was recorded, before any of its source is read or run;
    # the same replay then succeeds once the table lists the pair, so the table is what decided.
    with pytest.raises(RecordIntegrityError, match="refused replay"):
        confirmation.replay_confirmation(root)
    monkeypatch.setattr(confirmation, "HISTORICAL_CONTROLLERS", frozenset({*confirmation.HISTORICAL_CONTROLLERS, pair}))
    assert confirmation.replay_confirmation(root) == dict(previous, confirmation_id=spec.identity)


def test_altered_receipt_measurement_refuses_replay(confirmation_case: dict) -> None:
    case = confirmation_case
    prepare(case)
    confirmation.advance_confirmation(case["root"], grants=None)
    path = next(case["root"].glob("canary/campaign/attempts/*/result.json"))
    result = json.loads(path.read_bytes())
    result["usage"]["estimated_usd"] = 0.09
    path.write_text(canonical_json(result))
    with pytest.raises(RecordIntegrityError):
        confirmation.report_confirmation(case["root"])


def test_child_grants_are_checked_before_any_execution(confirmation_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = confirmation_case
    prepare(case)
    class RejectedGrant:
        def assert_scope(self, spec):
            raise RecordIntegrityError("synthetic grant mismatch")
    def forbidden(*args, **kwargs):
        pytest.fail("mismatched grant reached campaign execution")
    monkeypatch.setattr(harness, "configured_campaign", forbidden)
    with pytest.raises(RecordIntegrityError, match="grant mismatch"):
        confirmation.advance_confirmation(case["root"], grants={name:RejectedGrant() for name in ("canary","assessment")})
    assert confirmation.report_confirmation(case["root"])["state"] == "held"
    assert not case["counts"]


def test_replay_timeout_remains_a_bounded_accounting_fault(confirmation_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench.process_lifecycle import ControllerStepTimeout
    from bench.research_replay import ReporterTimeoutError
    def timeout(root):
        raise ControllerStepTimeout("report", 3600)
    monkeypatch.setattr(confirmation, "_replay_confirmation", timeout)
    with pytest.raises(ReporterTimeoutError, match="report_replay_timeout"):
        confirmation.replay_confirmation(confirmation_case["root"])


def test_unfinished_step_holds_even_before_an_attempt_start(confirmation_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = confirmation_case
    prepare(case)
    confirmation._publish(case["root"] / "steps/0000", "started.json",
        {"confirmation_id":case["confirmation"].identity,"started_attempts":0})
    def forbidden(*args, **kwargs):
        pytest.fail("unfinished controller step reached campaign execution")
    monkeypatch.setattr(harness, "configured_campaign", forbidden)
    held = confirmation.report_confirmation(case["root"])
    assert held["state"] == "held" and "unfinished_step" in held["hold"]
    assert confirmation.advance_confirmation(case["root"], grants=None) == held
    assert not case["counts"]


def test_small_directional_changes_stay_inconclusive() -> None:
    for cost in ("0.005", "0.02"):
        rows = observations("0.01")
        rows[2]["cost"] = Decimal(cost)
        result = confirmation.assess(rows)
        assert result["verdict"] == "inconclusive"
        direction = "resource_benefit" if cost == "0.005" else "resource_loss"
        assert result["exact_probabilities"][direction] == "1/2"


def test_live_launch_requires_explicit_grants_before_evaluation(confirmation_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = confirmation_case
    prepare(case)
    config = replace(case["confirmation"].config, command=(), claude_executable="/usr/bin/true", endpoint=None,
        model="claude-haiku-4-5-20251001", effort=None, thinking_policy="disabled",
        producer_commits={"baseline":case["control"], "candidate":confirmation.RETAINED_COMMIT})
    live = replace(case["confirmation"], config=config)
    monkeypatch.setattr(confirmation, "load_confirmation", lambda root:live)
    def forbidden(*args, **kwargs):
        pytest.fail("missing grant reached evaluation")
    monkeypatch.setattr(confirmation, "_report", forbidden)
    with pytest.raises(RecordIntegrityError, match="explicit confirmation child grants"):
        confirmation.advance_confirmation(case["root"], grants=None)
    assert not case["counts"]


def test_total_cost_excess_holds_before_another_call(confirmation_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = confirmation_case
    case["costs"] = {case["candidate"]:20.0, case["control"]:20.0}
    prepare(case)
    held = confirmation.advance_confirmation(case["root"], grants=None)
    assert held["state"] == "held" and "confirmation_allocation_exceeded" in held["hold"]
    assert Decimal(held["spent_api_equivalent_usd"]) == Decimal(20)
    def forbidden(*args, **kwargs):
        pytest.fail("exhausted allocation reached another campaign call")
    monkeypatch.setattr(harness, "configured_campaign", forbidden)
    assert confirmation.advance_confirmation(case["root"], grants=None) == held
    assert len(case["counts"]) == 1
