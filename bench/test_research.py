"""Offline lifecycle proof with local toolchain doubles and invented receipts."""
from __future__ import annotations

from dataclasses import asdict, replace
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from bench import harness, research
from bench.manifest import (CORPUS_PATHS, CampaignConfig, DevelopmentPreparationConsent,
                            canonical_json, sha256_file)
from bench.neutral_scorer import StructuralDiffPolicy, SubmissionFormat, grade_submission
from bench.report import report_campaign
from bench.test_campaign_config import commit_synthetic_corpus
from bench.test_trial_records import synthetic_cli_events
from bench.trial_records import (AttemptStart, Grade, RecordIntegrityError, record_dict)


def observations(*, baseline_success: int = 12, candidate_success: int = 12,
                 baseline=(10000, 10000, Decimal("1")), candidate=(5000, 5000, Decimal("0.5"))) -> list[dict]:
    return [{"task": task, "role": role, "repetition": repetition,
             "success": (repetition % 2)*len(research.TASKS)+index < (baseline_success if role == "baseline" else candidate_success),
             "resources": baseline if role == "baseline" else candidate}
            for repetition in range(4) for index,task in enumerate(research.TASKS)
            for role in research.DEVELOPMENT_CONDITIONS]


def test_correctness_precedes_resources_and_requires_both_blocks() -> None:
    rows = observations(baseline_success=8, candidate_success=11,
                        baseline=(8000,8000,Decimal("0.8")), candidate=(11000,11000,Decimal("1.1")))
    assert research.assess_blocks(rows) == ("retained", "correctness_gain")
    assert research.assess_blocks(rows[:24])[0] is None
    changed = [dict(row, success=False) if row["role"] == "candidate" and row["repetition"] == 3 else row for row in rows]
    assert research.assess_blocks(changed)[0] != "retained"


def test_resource_bands_are_strict_and_confirm_the_same_measure() -> None:
    assert research.assess_blocks(observations(candidate=(7111,7111,Decimal("0.7111"))))[0] == "inconclusive"
    assert research.assess_blocks(observations(candidate=(7110,7110,Decimal("0.7110")))) == ("retained", "resource_gain")
    assert research.assess_blocks(observations(candidate=(11875,11875,Decimal("1.1875"))))[0] == "inconclusive"
    assert research.assess_blocks(observations(candidate=(11876,11876,Decimal("1.1876")))[:24]) == ("rejected", "observed_resource_loss")
    rows = observations(candidate=(5000,10000,Decimal("1")))
    for row in rows:
        if row["role"] == "candidate" and row["repetition"] >= 2:
            row["resources"] = (10000,5000,Decimal("1"))
    assert research.assess_blocks(rows)[0] == "inconclusive"


def test_success_loss_zero_denominators_and_integer_precision() -> None:
    assert research.assess_blocks(observations(candidate_success=7)[:24]) == ("rejected", "observed_success_loss")
    assert research.assess_blocks(observations(baseline_success=0,candidate_success=12))[0] == "inconclusive"
    assert research.assess_blocks(observations(baseline_success=0,candidate_success=0))[0] == "inconclusive"
    magnitude = 10**40
    rows = observations(baseline=(magnitude, 1, Decimal("1")),
                        candidate=(magnitude*7111//10000-1, 1, Decimal("1")))
    assert research.assess_blocks(rows) == ("retained", "resource_gain")
    with pytest.raises(RecordIntegrityError, match="assessment keys"):
        research.assess_blocks([*rows,rows[0]])


def test_equal_spend_success_noise_is_not_a_resource_retention() -> None:
    rows = observations(baseline_success=8,candidate_success=10,
                        baseline=(100,1,Decimal("0.01")),candidate=(100,1,Decimal("0.01")))
    assert research.assess_blocks(rows)[0] == "inconclusive"


@pytest.fixture
def research_case(tmp_path: Path) -> dict:
    source = tmp_path / "product"
    source.mkdir()
    subprocess.run(["git","init","-q"],cwd=source,check=True)
    for directory in (*CORPUS_PATHS,"src/cli","benches","tests"):
        (source/directory).mkdir(parents=True,exist_ok=True)
    (source/"Cargo.toml").write_text('[package]\nname="synthetic-md"\nversion="0.4.1"\n')
    (source/"Cargo.lock").write_text("synthetic locked graph\n")
    (source/"README.crate.md").write_text("Synthetic product fixture\n")
    (source/"src/protocol.rs").write_text("baseline guide\n")
    (source/"src/guard.rs").write_text("protected\n")
    (source/"benches/core.rs").write_text("synthetic\n")
    (source/"tests/cli.rs").write_text("required product test\n")
    policy = StructuralDiffPolicy("raw_bytes",False,False,False,False,False,False,False)
    tasks = [harness.BenchTask(name,"Synthetic: write the requested bytes.",["bench/inputs/input.md"],
        "bench/expected/output.md","file_contents","synthetic",policy) for name in research.TASKS]
    (source/"bench/tasks/tasks.json").write_text(json.dumps([asdict(task) for task in tasks]))
    (source/"bench/inputs/input.md").write_bytes(b"before\n")
    for name in ("t5_progress.md", "t19_scale.md", "t21_frontmatter.md"):
        (source/"bench/inputs"/name).write_text("Synthetic product benchmark fixture\n")
    (source/"bench/expected/output.md").write_bytes(b"after\n")
    (source/"bench/holdout/task_ids.json").write_text("[]\n")

    def commit() -> str:
        subprocess.run(["git","add","--","Cargo.toml","Cargo.lock","README.crate.md","src","benches","tests"],cwd=source,check=True)
        return commit_synthetic_corpus(source)

    baseline = commit()
    objects = {path: subprocess.check_output(["git","rev-parse",f"{baseline}:{path}"],cwd=source).decode().strip()
               for path in CORPUS_PATHS}
    toolchain = tmp_path / "toolchain"
    toolchain.mkdir()
    program = '''import json,os,shlex,sys
from pathlib import Path
if '--version' in sys.argv or '-vV' in sys.argv:
 print('synthetic toolchain'); raise SystemExit(0)
if sys.argv[1]=='fetch':
 marker=Path(__file__).with_name('fetch-exit')
 Path(__file__).with_name('fetch-invoked.json').write_text(json.dumps(sys.argv[1:]))
 raise SystemExit(int(marker.read_text()) if marker.exists() else 0)
if sys.argv[1] in ('build','test'):
 with Path('cargo-environments.jsonl').open('a') as stream:
  stream.write(json.dumps({'action':sys.argv[1],'jobs':os.environ.get('CARGO_BUILD_JOBS')})+'\\n')
if sys.argv[1]=='test':
 guide=Path('src/protocol.rs').read_text()
 if guide.startswith('test exit '):
  code=int(guide.split()[-1])
  if code==101: print('test result: FAILED. 0 passed; 1 failed;')
  raise SystemExit(code)
 if guide=='test rustc diagnostic':
  print('error[E0308]: mismatched types',file=sys.stderr); raise SystemExit(101)
 if guide=='test fetch failure':
  print('error: failed to download dependency',file=sys.stderr); raise SystemExit(101)
 if guide=='test disk full':
  print('error: No space left on device',file=sys.stderr); raise SystemExit(101)
 if guide=='test quoted diagnostic':
  print('log quoting error[E0308]: not a compiler diagnostic',file=sys.stderr); raise SystemExit(101)
 if guide=='test hang':
  import subprocess,time
  child=subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(60)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
  Path('product-child.json').write_text(json.dumps({'pid':child.pid,'observed_alive':child.poll() is None}))
  time.sleep(60)
 raise SystemExit(0 if Path('tests/cli.rs').is_file() else 9)
if sys.argv[1]!='build': raise SystemExit(2)
guide=Path('src/protocol.rs').read_text()
schema=json.dumps({'schema_version':'mdtools.v3','agent_reference':guide,
 'commands':[{'name':'read','mutating':False,'summary':'Read','input':'file','output':'text'}]})+'\\n'
target=Path('target/release/md'); target.parent.mkdir(parents=True,exist_ok=True)
target.write_text("#!/bin/sh\\ncase \\"$*\\" in\\n'--version') printf '%s\\\\n' 'md 0.4.1';;\\n'--json schema') printf '%s' "+shlex.quote(schema)+";;\\n*) exit 2;;\\nesac\\n")
target.chmod(0o700)
'''
    for name in ("cargo","rustc"):
        path = toolchain/name
        path.write_text("#!/usr/bin/python3\n"+program)
        path.chmod(0o700)
    root = tmp_path / "run"
    config = CampaignConfig(research.TASKS,str(root/"pins"),str(source),str(root),
        (str(Path(sys.executable).resolve()),"-I","-c","print('synthetic')"),
        None,None,None,None,None,"reference",4,1729,10,30,0,0.1,2,
        conditions=research.DEVELOPMENT_CONDITIONS,study_mode="development",
        producer_commits={"baseline":baseline,"candidate":baseline})
    consent = DevelopmentPreparationConsent("Synthetic test consent; not live authority.",str(source),baseline,
        objects,research.TASKS,(str(root),),True)
    spec = research.ResearchSpec.create(config,consent,source,baseline,toolchain/"cargo")
    grant = research.ResearchGrant(spec.identity,"Synthetic test grant; not live authority.",2,100,2)
    return {"root":root,"source":source,"spec":spec,"grant":grant,"commit":commit,"costs":{baseline:0.01},"counts":[]}


def candidate(case: dict, text: str, *, protected: bool = False) -> str:
    (case["source"]/("src/guard.rs" if protected else "src/protocol.rs")).write_text(text)
    return case["commit"]()


@pytest.fixture
def synthetic_execution(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    original = harness.run_campaign
    case = research_case
    def run(spec, tasks, **kwargs):
        by_task = {task.id:task for task in tasks}
        def execute(key, prior, directory):
            member = spec.members[spec.member_name(key.task_id,key.condition)]
            case["counts"].append(key)
            cost = case["costs"].get(member.condition_source_commit,0.005)
            store = harness.AttemptStore(directory)
            store.start(AttemptStart(key,"synthetic",reservation_usd=spec.reservation_usd))
            if case.pop("crash_after_start",False):
                raise RuntimeError("synthetic crash after durable start")
            harness._write_private(directory/"experiment.json",(canonical_json(record_dict(member))+"\n").encode())
            denied=case.get("deny",False)
            events = synthetic_cli_events(final_text="synthetic",denied=denied)
            if key.task_id != "cli-canary" and case.get("receipt_terminal"):
                subtype,terminal_reason=case["receipt_terminal"]
                events[-1].update(subtype=subtype,terminal_reason=terminal_reason,is_error=True)
            tokens = 100 if cost is None else max(1,round(cost*10000))
            events[-1]["total_cost_usd"] = cost
            events[-1]["usage"].update(input_tokens=tokens,output_tokens=0)
            events[-1]["modelUsage"] = {"synthetic-model":{"inputTokens":tokens,"outputTokens":0}}
            for event in events:
                store.append_event(event)
            decoder = harness.ClaudeStreamDecoder(backend="synthetic")
            decoder.feed(b"".join((canonical_json(event)+"\n").encode() for event in events))
            parsed = decoder.finish()
            usage = replace(parsed.usage,elapsed_seconds=1,
                            completeness="partial" if cost is None else "complete")
            artifacts = {}
            task = by_task[key.task_id]
            expected = harness._read_source(kwargs["expected_root"],task.expected_output)
            actual = b"wrong canary\n" if case.get("fail_canary") and key.task_id == "cli-canary" else expected
            contents = {"artifacts/stdout.bin":b"synthetic", "artifacts/stderr.bin":b"",
                "artifacts/final_submission.bin":b"synthetic", "artifacts/final/"+task.input_files[0]:actual}
            if parsed.receipt.execution.kind == "completed":
                contents["artifacts/submission_format.json"]=(canonical_json(record_dict(
                    SubmissionFormat.observe(task.scorer,task.expected_artifact,b"synthetic")))+"\n").encode()
            for name,payload in contents.items():
                harness._write_private(directory/name,payload)
                artifacts[name]=sha256_file(directory/name)
            grade=grade_submission(task.scorer,artifact=task.expected_artifact,final_text=b"synthetic",
                                  actual_file=actual,expected=expected,expected_stdout=None)
            execution=parsed.receipt.execution
            if execution.kind != "completed":
                grade=Grade("not_run",execution.reason)
            return store.finalize(execution=execution,grade=grade,usage=usage,
                artifacts=artifacts,evidence_complete=True,observed_model=parsed.receipt.observed_model,exit_code=0)
        return original(spec,tasks,_executor=execute,**kwargs)
    monkeypatch.setattr(harness,"run_campaign",run)
    return case


def test_research_requires_explicit_grant_and_closed_proposal(research_case: dict) -> None:
    case=research_case
    with pytest.raises(RecordIntegrityError,match="explicit operator"):
        research.initialize_research(case["spec"],None)
    assert not case["root"].exists()
    initialized=research.initialize_research(case["spec"],case["grant"])
    assert initialized["provider_calls"]==0
    assert research.initialize_research(case["spec"],case["grant"])==initialized
    audit=json.loads((case["root"]/"authorization-evidence.json").read_bytes())
    assert audit["launch_authority"] is False
    with pytest.raises(RecordIntegrityError,match="ResearchGrant fields"):
        research.ResearchGrant.from_dict(audit)
    changed=candidate(case,"efficient guide")
    payload={"baseline":case["spec"].initial_baseline,"candidate":changed,"hypothesis":"Reduce traversal cost."}
    with pytest.raises(RecordIntegrityError,match="explicit operator"):
        research.register_proposal(case["root"],payload,grant=None)
    with pytest.raises(RecordIntegrityError,match="no authority fields"):
        research.register_proposal(case["root"],dict(payload,max_usd=999),grant=case["grant"])
    first,created=research.register_proposal(case["root"],payload,grant=case["grant"])
    repeated,recreated=research.register_proposal(case["root"],payload,grant=case["grant"])
    assert repeated==first and created is True and recreated is False
    with pytest.raises(RecordIntegrityError,match="explicit operator"):
        research.advance_research(case["root"],grant=None)
    assert not (case["root"]/"iterations/0001/canary/campaign").exists()


@pytest.mark.parametrize("action,count", [("build", 2), ("test", 1)])
def test_controller_cargo_children_receive_one_job(synthetic_execution: dict,
        monkeypatch: pytest.MonkeyPatch, action: str, count: int) -> None:
    case = synthetic_execution
    monkeypatch.setenv("CARGO_BUILD_JOBS", "23")
    research.initialize_research(case["spec"], case["grant"])
    changed = candidate(case, "different producer guidance")
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": changed, "hypothesis": "Exercise producer preparation."}, grant=case["grant"])
    research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    # Builds and tests run contained in a pin's source tree, where the toolchain double logs.
    rows = [json.loads(line) for log in (case["root"] / "pins").glob("*/*/source/cargo-environments.jsonl")
            for line in log.read_text().splitlines()]
    selected = [row for row in rows if row["action"] == action]
    assert len(selected) == count
    assert all(row["jobs"] == "1" for row in selected), selected


def test_protected_source_rejection_consumes_a_slot_without_launch(research_case: dict) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"forbidden",protected=True)
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Invalid protected edit."},grant=case["grant"])
    result=research.advance_research(case["root"],grant=case["grant"])
    assert result["decisions"][0]["verdict"]=="rejected"
    assert result["iterations"]==1 and result["started_attempts"]==0
    assert result["baseline"]==case["spec"].initial_baseline


def test_unchanged_candidate_is_rejected_before_trials(research_case: dict) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,
        "candidate":case["spec"].initial_baseline,"hypothesis":"Unchanged producer."},grant=case["grant"])
    result=research.advance_research(case["root"],grant=case["grant"])
    assert result["decisions"][0]["reason"]=="unchanged_producer",result
    assert result["started_attempts"]==0


def test_two_iterations_replay_retention_and_preserve_all_starts(synthetic_execution: dict) -> None:
    case=synthetic_execution
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"efficient guide")
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Reduce measured work."},grant=case["grant"])
    stopped=research.advance_research(case["root"],grant=case["grant"],stop_after=3)
    assert stopped["hold"]=="operator_stop" and stopped["started_attempts"]==3,stopped
    first=research.advance_research(case["root"],grant=case["grant"])
    assert first["baseline"]==changed and first["decisions"][0]["verdict"]=="retained",first
    assert first["started_attempts"]==50 and len(case["counts"])==50
    next_source=candidate(case,"different guide with equal measured work")
    research.register_proposal(case["root"],{"baseline":changed,"candidate":next_source,
        "hypothesis":"Test a second guidance formulation."},grant=case["grant"])
    final=research.advance_research(case["root"],grant=case["grant"])
    assert final["state"]=="finished" and final["started_attempts"]==100,final
    assert [row["verdict"] for row in final["decisions"]]==["retained","inconclusive"]
    assert final["baseline"]==changed and final["spent_api_equivalent_usd"]=="0.625"
    assert final==research.report_research(case["root"])
    assert final==research.advance_research(case["root"],grant=case["grant"])
    assert len(case["counts"])==len(set(case["counts"]))==100
    decision_path=case["root"]/"iterations/0001/decision.json"
    original=decision_path.read_bytes()
    changed_decision=json.loads(original)
    changed_decision["reason"]="unreplayed_reason"
    decision_path.write_text(json.dumps(changed_decision))
    with pytest.raises(RecordIntegrityError,match="independently replay"):
        research.report_research(case["root"])
    with pytest.raises(RecordIntegrityError,match="independently replay"):
        research.register_proposal(case["root"],{"baseline":changed,"candidate":next_source,
            "hypothesis":"Cannot use altered decisions."},grant=case["grant"])
    decision_path.write_bytes(original)
    assert research.report_research(case["root"])==final


def test_run_lock_refuses_competing_controller(research_case: dict) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    with (case["root"]/".research.lock").open("r+b") as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            research.advance_research(case["root"],grant=case["grant"])


def test_unknown_usage_holds_before_another_start(synthetic_execution: dict) -> None:
    case=synthetic_execution
    case["costs"][case["spec"].initial_baseline]=None
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"unknown-usage scenario")
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Keep unknown usage visible."},grant=case["grant"])
    result=research.advance_research(case["root"],grant=case["grant"])
    assert result["state"]=="held" and result["hold"]=="unknown_estimated_cost",result
    before=len(case["counts"])
    repeated=research.advance_research(case["root"],grant=case["grant"])
    assert len(case["counts"])==before and repeated["reserved_api_equivalent_usd"]=="0.1"


def test_permission_denial_is_not_a_task_failure(synthetic_execution: dict) -> None:
    case=synthetic_execution
    case["deny"]=True
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"denial scenario")
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Denial must hold."},grant=case["grant"])
    result=research.advance_research(case["root"],grant=case["grant"])
    assert result["hold"]=="permission_denied" and result["started_attempts"]==1,result
    assert result["decisions"]==[]
    assert research.advance_research(case["root"],grant=case["grant"])["hold"]=="permission_denied"
    assert len(case["counts"])==1


def test_unfinished_start_keeps_reservation_and_never_relaunches(synthetic_execution: dict,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    case=synthetic_execution
    original=harness.configured_campaign
    forwarded=[]
    def observe(config,**kwargs):
        if not kwargs.get("prepare_only",False):
            forwarded.append(config.output_root)
        return original(config,**kwargs)
    monkeypatch.setattr(harness,"configured_campaign",observe)
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"interruption scenario")
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Preserve unknown external work."},grant=case["grant"])
    case["crash_after_start"]=True
    with pytest.raises(RuntimeError,match="durable start"):
        research.advance_research(case["root"],grant=case["grant"])
    assert len(forwarded)==1
    resumed=research.advance_research(case["root"],grant=case["grant"])
    assert len(forwarded)==1
    assert resumed["hold"]=="unfinished_attempt" and resumed["reserved_api_equivalent_usd"]=="0.1",resumed
    assert len(case["counts"])==1


def test_aggregate_budget_counts_canaries_before_next_start(synthetic_execution: dict) -> None:
    case=synthetic_execution
    config=replace(case["spec"].config,attempt_usd=0.01,campaign_usd=0.025)
    spec=replace(case["spec"],config=config)
    grant=replace(case["grant"],research_id=spec.identity,max_usd=0.025)
    research.initialize_research(spec,grant)
    changed=candidate(case,"budget scenario")
    research.register_proposal(case["root"],{"baseline":spec.initial_baseline,"candidate":changed,
        "hypothesis":"Reserve across canary and assessment."},grant=grant)
    result=research.advance_research(case["root"],grant=grant)
    assert result["hold"]=="usage_allowance_exhausted" and result["started_attempts"]==3,result
    before=len(case["counts"])
    assert research.advance_research(case["root"],grant=grant)["hold"]=="usage_allowance_exhausted"
    assert len(case["counts"])==before


def test_early_rejection_keeps_missing_confirmation_and_costs(synthetic_execution: dict) -> None:
    case=synthetic_execution
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"expensive scenario")
    case["costs"][changed]=0.04
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Measure a resource regression."},grant=case["grant"])
    result=research.advance_research(case["root"],grant=case["grant"])
    assert result["started_attempts"]==26 and result["spent_api_equivalent_usd"]=="0.65",result
    assert result["decisions"][0]["reason"]=="observed_resource_loss"
    assert result["baseline"]==case["spec"].initial_baseline
    child=Path(case["root"])/"iterations/0001/assessment/campaign"
    assert not report_campaign((child,))["complete"]
    assert research.report_research(case["root"])==result


def test_changed_authority_and_stale_baseline_refuse(research_case: dict) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"new source")
    proposal={"baseline":changed,"candidate":changed,"hypothesis":"Stale baseline."}
    with pytest.raises(RecordIntegrityError,match="stale baseline"):
        research.register_proposal(case["root"],proposal,grant=case["grant"])
    with pytest.raises(RecordIntegrityError,match="changed research authority"):
        research.register_proposal(case["root"],proposal,grant=replace(case["grant"],approval_quote="Different caller grant."))
    assert not list((case["root"]/"iterations").iterdir())


def test_source_identity_drift_refuses_before_preparation(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"source drift")
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Detect changed controller."},grant=case["grant"])
    monkeypatch.setattr(harness,"harness_source_identity",lambda:"0"*64)
    with pytest.raises(RecordIntegrityError,match="frozen evaluator"):
        research.advance_research(case["root"],grant=case["grant"])
    assert not (case["root"]/"iterations/0001/preparing.json").exists()


def test_grader_runtime_drift_refuses_before_preparation(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"runtime drift")
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Detect a changed grader or toolkit."},grant=case["grant"])
    monkeypatch.setattr(research,"runtime_identity",lambda config:"0"*64)
    with pytest.raises(RecordIntegrityError,match="frozen evaluator"):
        research.advance_research(case["root"],grant=case["grant"])
    assert not (case["root"]/"iterations/0001/preparing.json").exists()


def test_cli_output_is_json_and_saved_audit_is_not_a_grant(research_case: dict) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    command=[sys.executable,"-I",research.__file__]
    shown=subprocess.run([*command,"status",str(case["root"])],stdin=subprocess.DEVNULL,capture_output=True,timeout=20)
    assert shown.returncode==0 and not shown.stderr
    parsed=json.loads(shown.stdout)
    assert parsed["started_attempts"]==0 and parsed["baseline"]==case["spec"].initial_baseline
    refused=subprocess.run([*command,"advance",str(case["root"]),"--grant",str(case["root"]/"authorization-evidence.json")],
        stdin=subprocess.DEVNULL,capture_output=True,timeout=20)
    assert refused.returncode==2 and not refused.stderr
    assert json.loads(refused.stdout)["state"]=="invalid"
    assert not list((case["root"]/"iterations").iterdir())


def test_partial_decision_publication_holds_without_repeating_trials(synthetic_execution: dict,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    case=synthetic_execution
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"publication interruption")
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Keep a partial decision from advancing the baseline."},grant=case["grant"])
    original=research._publish
    def interrupted(root,name,payload):
        if name=="decision.json":
            harness._write_private(root/name,b"{")
            raise OSError("synthetic publication interruption")
        original(root,name,payload)
    monkeypatch.setattr(research,"_publish",interrupted)
    result=research.advance_research(case["root"],grant=case["grant"])
    assert result["state"]=="held" and len(case["counts"])==50,result
    monkeypatch.setattr(research,"_publish",original)
    with pytest.raises(RecordIntegrityError):
        research.advance_research(case["root"],grant=case["grant"])
    assert len(case["counts"])==50


def test_incomplete_initialization_and_symlinked_root_are_not_repaired(research_case: dict, tmp_path: Path) -> None:
    case=research_case
    research.initialize_research(case["spec"],case["grant"])
    alias=tmp_path/"run-alias"
    alias.symlink_to(case["root"],target_is_directory=True)
    with pytest.raises(ValueError):
        research.report_research(alias)
    (case["root"]/"authorization-evidence.json").unlink()
    with pytest.raises(RecordIntegrityError,match="incomplete research initialization"):
        research.initialize_research(case["spec"],case["grant"])


@pytest.mark.parametrize("changes", [{"max_iterations":3},{"max_attempts":101},{"max_usd":float("nan")},
    {"max_iterations":True},{"max_attempts":0},{"research_id":"not-a-digest"}])
def test_research_grants_reject_unsafe_limits(research_case: dict, changes: dict) -> None:
    with pytest.raises(RecordIntegrityError):
        replace(research_case["grant"],**changes)


def local_test_research_cli_scripted_campaign_and_retention(research_case: dict, tmp_path: Path) -> None:
    """Real preserved CLI, local response fixture, no application-layer mocks."""
    from bench.test_claude_containment import scripted_provider
    executable=os.environ.get("MDTOOLS_U5_RUNNER")
    assert executable,"explicit preserved CLI required; no PATH fallback"
    case=research_case
    registry=case["source"]/"bench/tasks/tasks.json"
    rows=json.loads(registry.read_bytes())
    for row in rows:
        row["description"]="CASE "+row["id"]+": "+row["description"]
    registry.write_text(json.dumps(rows))
    baseline=case["commit"]()
    objects={path:subprocess.check_output(["git","rev-parse",f"{baseline}:{path}"],cwd=case["source"]).decode().strip()
             for path in CORPUS_PATHS}
    consent=replace(case["spec"].preparation_consent,source_commit=baseline,corpus_objects=objects)
    def command(request):
        text=json.dumps(request.get("messages",[]))
        failed="baseline guide" in text and any(f"CASE {task}:" in text for task in ("T9","T22"))
        word="wrong" if failed else "after"
        return "if test -f input.md; then printf 'ready\\n' > input.md; else printf '"+word+"\\n' > bench/inputs/input.md; fi"
    with scripted_provider(command) as (endpoint,requests):
        config=replace(case["spec"].config,command=(),claude_executable=executable,endpoint=endpoint,
            model="claude-haiku-4-5-20251001",thinking_policy="disabled",timeout_seconds=30,
            producer_commits={"baseline":baseline,"candidate":baseline})
        spec=research.ResearchSpec.create(config,consent,case["source"],baseline,Path(case["spec"].cargo))
        grant=research.ResearchGrant(spec.identity,"Synthetic endpoint test only; no live grant.",1,50,2)
        spec_path,grant_path=tmp_path/"spec.json",tmp_path/"grant.json"
        spec_path.write_text(canonical_json(record_dict(spec)))
        grant_path.write_text(canonical_json(record_dict(grant)))
        changed=candidate(case,"efficient guidance")
        proposal=tmp_path/"proposal.json"
        proposal.write_text(json.dumps({"baseline":spec.initial_baseline,"candidate":changed,
                                       "hypothesis":"Exercise native CLI transport and retained decision."}))
        entry=[sys.executable,"-I",research.__file__]
        def invoke(*args):
            result=subprocess.run([*entry,*args],stdin=subprocess.DEVNULL,capture_output=True,timeout=5400)
            assert result.returncode==0,result.stderr.decode()+result.stdout.decode()
            assert not result.stderr
            return json.loads(result.stdout)
        assert invoke("init",str(spec_path),"--grant",str(grant_path))["provider_calls"]==0
        from bench.test_research_continuation import THREAD, append_trace, event, goal_message, goal_reading
        trace, reading = tmp_path/"native.jsonl", tmp_path/"goal-api.json"
        append_trace(trace,[{"type":"session_meta","payload":{"id":THREAD}},
                            event("task_started",turn_id="first-turn")])
        reading.write_text(canonical_json(goal_reading(spec.identity)))
        assert invoke("preflight-start",str(case["root"]),"--grant",str(grant_path),
                      "--goal-reading",str(reading),"--trace",str(trace))["provider_calls"]==0
        append_trace(trace,[event("task_complete",turn_id="first-turn"),
            event("task_started",turn_id="automatic-turn"),goal_message(spec.identity)])
        assert invoke("preflight-finish",str(case["root"]),"--grant",str(grant_path),
                      "--goal-reading",str(reading))["preflight_passed"] is True
        assert invoke("report",str(case["root"]))["started_attempts"]==0
        assert invoke("register",str(case["root"]),str(proposal),"--grant",str(grant_path))["provider_calls"]==0
        finished=invoke("advance",str(case["root"]),"--grant",str(grant_path))
        assert finished["state"]=="finished" and finished["started_attempts"]==50,finished
        assert finished["decisions"][0]["verdict"]=="retained",finished
        assert finished["decisions"][0]["reason"]=="correctness_gain"
        assert invoke("report",str(case["root"]))==finished
        assert requests and all(row["model"]==config.model for row in requests)
        for name in ("canary","assessment"):
            _,starts,results,faults=harness.load_campaign_bundles((case["root"]/f"iterations/0001/{name}/campaign",))
            assert not faults and len(starts)==len(results)
            assert all(result.backend=="synthetic" and not result.live_study_evidence for result in results)
