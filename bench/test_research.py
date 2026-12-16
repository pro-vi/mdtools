"""Offline lifecycle proof with local toolchain doubles and invented receipts."""
from __future__ import annotations

from dataclasses import asdict, replace
from decimal import Decimal
import fcntl
from fractions import Fraction
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from bench import harness, research, stats
from bench.manifest import (CORPUS_PATHS, CORE_TASK_IDS, CampaignConfig, DevelopmentPreparationConsent,
                            canonical_json, sha256_file)
from bench.neutral_scorer import StructuralDiffPolicy, SubmissionFormat, grade_submission
from bench.report import report_campaign
from bench.test_campaign_config import commit_synthetic_corpus
from bench.test_trial_records import synthetic_cli_events
from bench.trial_records import (AttemptStart, Grade, RecordIntegrityError, record_dict)


def attempts_in(iterations: int) -> int:
    """The attempts of a complete schedule: both roles for the canary and for every task repetition."""
    return iterations * len(research.DEVELOPMENT_CONDITIONS) * (1 + len(research.TASKS) * research.POLICY["repetitions"])


SMALL_TASKS, SMALL_REPETITIONS, SMALL_BLOCKS = ("T1", "T2"), 2, ((0,), (1,))
WIDE_TASKS, WIDE_REPETITIONS, WIDE_BLOCKS = ("T1", "T2", "T3", "T4", "T5", "T6"), 4, ((0, 1), (2, 3))


def scale_policy(monkeypatch: pytest.MonkeyPatch, tasks: tuple, repetitions: int, blocks: tuple) -> None:
    """Shrink the schedule a definition may name, so a complete one runs in seconds. The policy identity is unchanged."""
    monkeypatch.setattr(research, "TASKS", tasks)
    monkeypatch.setattr(research, "POLICY", {**research.POLICY, "tasks": tasks, "repetitions": repetitions, "time_blocks": blocks})


def build_case(tmp_path: Path, route: str = "resource") -> dict:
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
    # A replay re-runs the sources of the controller commit, so the product holds a copy of the running ones.
    for path in Path(research.__file__).parent.iterdir():
        if research._is_controller_source(path.name) and path.is_file():
            shutil.copyfile(path, source/"bench"/path.name)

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
row=json.dumps({'action':sys.argv[1],'jobs':os.environ.get('CARGO_BUILD_JOBS')})
if sys.argv[1]=='test':
 print(row)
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
  Path(os.environ['TMPDIR'],'product-child.json').write_text(json.dumps({'pid':child.pid,'observed_alive':child.poll() is None}))
  time.sleep(60)
 raise SystemExit(0 if Path('tests/cli.rs').is_file() else 9)
if sys.argv[1]!='build': raise SystemExit(2)
with Path('cargo-environments.jsonl').open('a') as stream:
 stream.write(row+'\\n')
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
        None,None,None,None,None,"reference",research.POLICY["repetitions"],1729,10,30,0,0.1,2,
        conditions=research.DEVELOPMENT_CONDITIONS,study_mode="development",
        producer_commits={"baseline":baseline,"candidate":baseline})
    consent = DevelopmentPreparationConsent("Synthetic test consent; not live authority.",str(source),baseline,
        objects,research.TASKS,(str(root),),True)
    spec = research.ResearchSpec.create(config,consent,source,baseline,toolchain/"cargo",
                                        controller_source_commit=baseline,route=route)
    grant = research.ResearchGrant(spec.identity,"Synthetic test grant; not live authority.",1,attempts_in(1),2)
    return {"root":root,"source":source,"spec":spec,"grant":grant,"commit":commit,"costs":{baseline:0.01},"counts":[]}


def candidate(case: dict, text: str, *, protected: bool = False) -> str:
    (case["source"]/("src/guard.rs" if protected else "src/protocol.rs")).write_text(text)
    return case["commit"]()




@pytest.fixture
def research_case(tmp_path: Path) -> dict:
    """The synthetic product under the real policy: every task, eight repetitions, one hypothesis."""
    return build_case(tmp_path)


def test_the_policy_is_one_hypothesis_over_every_task_with_a_complete_schedule() -> None:
    assert research.TASKS == CORE_TASK_IDS and len(research.TASKS) == 24
    assert (research.POLICY["repetitions"], research.POLICY["maximum_iterations"]) == (8, 1)
    assert attempts_in(1) == 386 == 2 * (1 + 24 * 8)
    assert research.POLICY["success_margin_points"] == {"resource": 10, "correctness": 5}
    assert research.policy_margin_and_tolerance("resource") == (Fraction(1, 10), Fraction(3, 16))
    assert research.policy_margin_and_tolerance("correctness") == (Fraction(1, 20), Fraction(3, 16))
    assert research.POLICY["cost_tolerance"] == (3, 16)
    assert 1 + Fraction(*research.POLICY["cost_tolerance"]) == Fraction(19, 16)
    assert research.POLICY_SHA256 == research.sha256_text(canonical_json(research.POLICY))
    assert [r for block in research.POLICY["time_blocks"] for r in block] == list(range(research.POLICY["repetitions"]))
    assert research.POLICY["roles"] == research.DEVELOPMENT_CONDITIONS
    assert len(set(research.MEASUREMENT_KEYS)) == len(research.MEASUREMENT_KEYS) == 7


def test_the_policy_binds_the_rule_the_cost_support_and_their_identities() -> None:
    assert research.POLICY["statistic"] == stats.RULE
    assert research.POLICY["statistic"]["thresholds"] == {"nomination": 200, "rejection": 400}
    assert research.POLICY["statistic"]["success"]["bets"] == 16 and research.POLICY["statistic"]["cost"]["bet"] == 1
    assert research.POLICY["cost_support"] == {"metric": "capped_development_utility", "cap_usd": (1, 10),
                                               "provenance": "approved_bounded_metric"}
    support = research.policy_cost_support()
    assert support == stats.CostSupport("capped_development_utility", Fraction(1, 10), "approved_bounded_metric") and support.approved
    for name, value in (("cost_support", {**research.POLICY["cost_support"], "cap_usd": (1, 5)}),
                        ("cost_tolerance", (1, 8)), ("success_margin_points", {"resource": 5, "correctness": 5}),
                        ("statistic", {**stats.RULE, "thresholds": {"nomination": 199, "rejection": 400}})):
        assert research.sha256_text(canonical_json({**research.POLICY, name: value})) != research.POLICY_SHA256
    # No cap is inferred from an attempt allowance: the declared cap is a policy field, whatever a definition's attempt_usd is.
    assert "attempt_usd" not in canonical_json(research.POLICY)


def test_a_definition_names_the_frozen_schedule_one_route_and_its_controller_commit(research_case: dict) -> None:
    spec = research_case["spec"]
    assert (spec.route, spec.controller_source_commit) == ("resource", spec.initial_baseline)
    for changed in ({"repetitions": 4}, {"task_ids": spec.config.task_ids[:6]}, {"repetitions": 9}):
        with pytest.raises(RecordIntegrityError):
            replace(spec, config=replace(spec.config, **changed))
    for route in ("both", "", None, "Resource", "retained"):
        with pytest.raises(RecordIntegrityError, match="predeclared route"):
            replace(spec, route=route)
    for commit in ("abc", "A" * 40, None, spec.initial_baseline[:39]):
        with pytest.raises(RecordIntegrityError):
            replace(spec, controller_source_commit=commit)
    raw = json.loads(canonical_json(record_dict(spec)))
    assert research.ResearchSpec.from_dict(raw) == spec
    for field in ("route", "controller_source_commit"):
        with pytest.raises(RecordIntegrityError, match="missing or unknown"):
            research.ResearchSpec.from_dict({key: value for key, value in raw.items() if key != field})
    with pytest.raises(RecordIntegrityError, match="missing or unknown"):
        research.ResearchSpec.from_dict({**raw, "extra": 1})
    assert replace(spec, route="correctness").identity != spec.identity
    assert replace(spec, controller_source_commit="1" * 40).identity != spec.identity


def test_initialization_refuses_a_controller_commit_that_does_not_hold_the_running_sources(research_case: dict) -> None:
    case = research_case
    bench = case["source"] / "bench"

    def refused(commit: str) -> None:
        spec = replace(case["spec"], controller_source_commit=commit)
        with pytest.raises(RecordIntegrityError, match="controller source"):
            research.initialize_research(spec, replace(case["grant"], research_id=spec.identity))
        assert not case["root"].exists()

    (bench / "research.py").write_text((bench / "research.py").read_text() + "\n# altered\n")
    refused(case["commit"]())
    shutil.copyfile(Path(research.__file__), bench / "research.py")
    (bench / "added_module.py").write_text("x = 1\n")
    refused(case["commit"]())
    (bench / "added_module.py").unlink()
    (bench / "stats.py").unlink()
    refused(case["commit"]())
    shutil.copyfile(Path(research.__file__).with_name("stats.py"), bench / "stats.py")
    (bench / "requirements.lock").write_text("altered\n")
    refused(case["commit"]())
    shutil.copyfile(Path(research.__file__).with_name("requirements.lock"), bench / "requirements.lock")
    # Test modules are not controller sources: they may differ, appear or vanish without refusing a definition.
    (bench / "test_added.py").write_text("x = 1\n")
    (bench / "conftest.py").write_text("x = 1\n")
    exact = case["commit"]()
    spec = replace(case["spec"], controller_source_commit=exact)
    research.initialize_research(spec, replace(case["grant"], research_id=spec.identity))
    assert (case["root"] / "research.json").is_file()


def test_the_check_is_read_only_and_names_the_controller_source_fault(research_case: dict) -> None:
    case = research_case
    research.check_research(case["spec"], case["grant"])
    assert not case["root"].exists()
    with pytest.raises(RecordIntegrityError, match="explicit operator"):
        research.check_research(case["spec"], None)
    spec = replace(case["spec"], controller_source_commit="1" * 40)
    with pytest.raises(research.ControllerSourceError) as error:
        research.check_research(spec, replace(case["grant"], research_id=spec.identity))
    assert error.value.fault == "controller_source_commit_unavailable" and "controller source" in str(error.value)
    with pytest.raises(RecordIntegrityError, match="grant identity"):
        research.check_research(case["spec"], replace(case["grant"], research_id="0" * 64))
    assert not case["root"].exists()


def test_publishing_a_definition_fetches_nothing_and_the_fetch_is_its_own_step(research_case: dict) -> None:
    case = research_case
    fetched = Path(case["spec"].cargo).with_name("fetch-invoked.json")
    research.initialize_research(case["spec"], case["grant"])
    assert (case["root"] / "research.json").is_file() and not fetched.exists()
    research.prefetch_dependencies(case["spec"])
    assert json.loads(fetched.read_bytes()) == ["fetch", "--locked", "--offline"]


def test_the_verdicts_are_the_three_labels_and_the_reasons_one_vocabulary() -> None:
    assert stats.LABELS == ("nominated", "rejected", "inconclusive") and "retained" not in stats.LABELS
    assert not hasattr(research.ResearchDecision, "retained_source")  # a decision adopts nothing
    for verdict in stats.LABELS:
        for reason in (*stats.REASONS, *research.PRECHECK_REASONS):
            assert research.ResearchDecision("a" * 64, "b" * 40, "c" * 40, verdict, reason, "d" * 64).verdict == verdict
    for verdict in ("retained", "Nominated", "", None):
        with pytest.raises(RecordIntegrityError, match="unknown research decision$"):
            research.ResearchDecision("a" * 64, "b" * 40, "c" * 40, verdict, stats.NOT_ESTABLISHED, "d" * 64)
    for reason in ("a reason", "", None, "Unchanged_producer"):
        with pytest.raises(RecordIntegrityError, match="decision reason"):
            research.ResearchDecision("a" * 64, "b" * 40, "c" * 40, "rejected", reason, "d" * 64)
    assert set(research.PRECHECK_REASONS).isdisjoint(stats.REASONS) and research.AWAITING_SCHEDULE not in research.PRECHECK_REASONS


def test_the_incumbent_stays_fixed_after_a_saved_nomination(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    item, _ = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": candidate(case, "nominee"), "hypothesis": "A nominee."}, grant=case["grant"])
    research._publish(research._iteration_root(case["root"], item), "decision.json", research.ResearchDecision(
        item.identity, item.baseline, item.candidate, "nominated", stats.CORRECTNESS_ESTABLISHED, "e" * 64))
    assert research._decision(case["root"], item).verdict == "nominated"
    assert research._iterations(case["root"], case["spec"]) == [item] and item.baseline == case["spec"].initial_baseline != item.candidate
    # An iteration that starts from anything but the definition's baseline contradicts a history in which nothing moves it.
    saved = research._iteration_root(case["root"], item) / "iteration.json"
    raw = json.loads(saved.read_bytes())
    saved.write_text(canonical_json({**raw, "baseline": item.candidate}))
    with pytest.raises(RecordIntegrityError, match="baseline contradicts"):
        research._iterations(case["root"], case["spec"])
    saved.write_text(canonical_json(raw))
    other = research._iteration_root(case["root"], item).parent / "0002"
    other.mkdir()
    saved_other = other / "iteration.json"
    saved_other.write_text(canonical_json({**raw, "number": 2}))
    with pytest.raises(RecordIntegrityError, match="baseline contradicts"):  # the policy allows one hypothesis
        research._iterations(case["root"], case["spec"])


def row(task: str, role: str, repetition: int, success: bool, tokens: int, calls: int, cost: str) -> dict:
    return {"task": task, "role": role, "repetition": repetition, "success": success,
            "resources": (tokens, calls, Decimal(cost))}


def small_rows() -> list:
    return [row("T1", "baseline", 0, True, 100, 2, "0.10"), row("T1", "baseline", 1, True, 100, 2, "0.10"),
            row("T1", "candidate", 0, True, 60, 1, "0.05"), row("T1", "candidate", 1, False, 80, 3, "0.05"),
            row("T2", "baseline", 0, False, 200, 4, "0.20"), row("T2", "baseline", 1, False, 200, 4, "0.20"),
            row("T2", "candidate", 0, True, 100, 2, "0.10"), row("T2", "candidate", 1, False, 100, 2, "0.10")]


def measure(rows: list, tasks: tuple) -> dict:
    """The measurements of complete rows for a run's own tasks, through the pairs the rule uses."""
    by_task = stats.pair_observations([stats.Observation("experiment", item["task"], item["repetition"], item["role"],
                                                         cost=float(item["resources"][2]), success=item["success"]) for item in rows], tasks)
    return research._measurements("experiment", tasks, rows, by_task)


def test_measurements_are_candidate_minus_baseline_equal_task_means() -> None:
    measured = measure(small_rows(), SMALL_TASKS)  # the run's own tasks; nothing patches the global list
    assert list(measured) == list(research.MEASUREMENT_KEYS)
    assert Decimal(measured["success_difference:points"]) == 0  # -50 points on T1 and +50 on T2, each task weighing half
    assert Decimal(measured["cost_difference:usd"]) == pytest.approx(Decimal("-0.075"))
    assert Decimal(measured["cost_difference:percent"]) == pytest.approx(Decimal(-50))  # relative to the baseline's mean cost, 0.15
    assert Decimal(measured["token_difference:tokens"]) == -65
    assert Decimal(measured["token_difference:percent"]) == pytest.approx(Decimal(-65 * 100) / 150)
    assert Decimal(measured["bash_call_difference:count"]) == -1
    assert Decimal(measured["bash_call_difference:percent"]) == pytest.approx(Decimal(-100) / 3)
    assert all("E" not in text for text in measured.values())
    swapped = [dict(item, role="candidate" if item["role"] == "baseline" else "baseline") for item in small_rows()]
    assert Decimal(measure(swapped, SMALL_TASKS)["cost_difference:usd"]) == pytest.approx(Decimal("0.075"))
    with pytest.raises(RecordIntegrityError):  # tasks that are not the run's own are not silently dropped or invented
        measure(small_rows(), ("T1", "T2", "T3"))


def test_the_measured_cost_and_success_are_the_numbers_the_rule_used() -> None:
    rows = schedule_rows(fixed=("T3",), ratio=0.5)
    found = score(rows)
    decision = found.detail["decision"]
    assert float(found.measurements["success_difference:points"]) == pytest.approx(decision["success_difference"] * 100)
    assert float(found.measurements["cost_difference:usd"]) == pytest.approx(decision["cost_difference"])


def test_a_percent_against_a_zero_baseline_is_undefined() -> None:
    rows = [row("T1", "baseline", 0, True, 0, 0, "0"), row("T1", "candidate", 0, True, 5, 1, "0.01")]
    measured = measure(rows, ("T1",))
    assert measured["cost_difference:usd"] == "0.01" and measured["cost_difference:percent"] is None
    assert measured["token_difference:percent"] is None and measured["bash_call_difference:percent"] is None


def test_report_numbers_do_not_depend_on_the_ambient_decimal_context() -> None:
    import decimal
    wanted = (research._decimal_text(1 / 3), research._decimal_text(research.Fraction(2, 3)), research._decimal_text(1e-9),
              research._plain(Decimal("-0.000")), research._decimal_text(-0.0))
    assert wanted == ("0.3333333333333333", "0.6666666666666666666666666667", "0.000000001", "0", "0")
    ambient = decimal.getcontext().copy()
    try:
        decimal.getcontext().prec = 3
        decimal.getcontext().rounding = decimal.ROUND_DOWN
        assert (research._decimal_text(1 / 3), research._decimal_text(research.Fraction(2, 3)), research._decimal_text(1e-9),
                research._plain(Decimal("-0.000")), research._decimal_text(-0.0)) == wanted
    finally:
        decimal.setcontext(ambient)


def test_cost_per_success_is_undefined_for_an_arm_without_a_success(monkeypatch: pytest.MonkeyPatch) -> None:
    elapsed = {(item["task"], item["role"], item["repetition"]): 2.5 for item in small_rows()}
    totals = research._arm_totals(small_rows(), elapsed)
    assert totals["baseline"] == {"attempts": 4, "successes": 2, "total_tokens": 600, "bash_calls": 12, "cost_usd": "0.6",
                                  "cost_per_success_usd": "0.3", "elapsed_seconds": 10.0}
    none = [dict(item, success=False) for item in small_rows()]
    assert research._arm_totals(none, elapsed)["candidate"]["cost_per_success_usd"] is None
    unknown = {**elapsed, ("T1", "baseline", 0): None}
    assert research._arm_totals(small_rows(), unknown)["baseline"]["elapsed_seconds"] is None
    assert research._arm_totals(small_rows(), unknown)["candidate"]["elapsed_seconds"] == 10.0


def schedule_rows(*, fixed: tuple = (), fixed_by_candidate: tuple = (), broken: tuple = (), ratio: float = 1.0,
                  constant: bool = False) -> list:
    """A complete schedule at the real policy size: every task passes in both arms except the tasks the baseline fails in
    every repetition (`fixed`: the candidate passes them), and the tasks the candidate fails in every repetition (`broken`).
    Costs have a spread, and the candidate's are `ratio` times a differently jittered baseline-like cost."""
    rows = []
    for index, task in enumerate(research.TASKS):
        for repetition in range(research.POLICY["repetitions"]):
            for role in research.DEVELOPMENT_CONDITIONS:
                if constant:
                    cost = 0.01 if role == "baseline" else 0.01 * ratio
                elif role == "baseline":
                    cost = 0.01 * (1 + 0.1 * ((repetition * 3 + index * 7) % 5))
                else:
                    cost = ratio * 0.01 * (1 + 0.1 * ((repetition * 2 + index * 5 + 1) % 5))
                success = not (role == "baseline" and task in fixed) and not (role == "candidate" and task in broken)
                rows.append({"task": task, "role": role, "repetition": repetition, "success": success,
                             "resources": (round(cost * 10000), repetition % 3, Decimal(str(round(cost, 6))))})
    return rows


def assessed(case: dict, item: research.ResearchIteration) -> research._Assessed:
    """The assessment of an iteration from its receipts, read once as a call would."""
    return research._assess(case["root"], case["spec"], item, research._Evidence(case["root"], case["spec"], [item]))


def score(rows: list, route: str = "resource") -> research._Assessed:
    elapsed = {(row["task"], row["role"], row["repetition"]): 1.0 for row in rows}
    return research._score(route, research.TASKS, "experiment", rows, elapsed, "d" * 64)


def test_the_prepared_schedule_is_the_complete_rectangle_and_the_grant_covers_exactly_it(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    item, _ = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": candidate(case, "schedule scenario"), "hypothesis": "Prepare the complete schedule."}, grant=case["grant"])
    prepared = research.advance_research(case["root"], grant=case["grant"], stop_after=0)
    assert prepared["hold"] == "operator_stop" and prepared["started_attempts"] == 0, prepared
    evidence = research._Evidence(case["root"], case["spec"], [item])
    canary, assessment = evidence.campaign(item, "canary").spec, evidence.campaign(item, "assessment").spec
    assert len(canary.schedule) == 2 and len(assessment.schedule) == 384 and attempts_in(1) == len(canary.schedule) + 384
    assert set(assessment.schedule) == {(task, role, repetition) for task in CORE_TASK_IDS
                                        for role in research.DEVELOPMENT_CONDITIONS for repetition in range(8)}
    assert all(len({entry[:1] + entry[2:] for entry in assessment.schedule[index:index + 2]}) == 1  # a pair stays together
               for index in range(0, 384, 2))
    assert len({entry[1] for entry in assessment.schedule[0::2]}) == 2  # and the order inside pairs is randomized
    assert case["grant"].max_attempts == len(canary.schedule) + len(assessment.schedule)  # the grant covers exactly the schedule
    assert {entry[0] for entry in assessment.schedule} == set(CORE_TASK_IDS) and canary.schedule[0][0] == "cli-canary"


def test_the_full_schedule_is_labelled_by_the_rule_and_the_route() -> None:
    assert len(schedule_rows()) == 384
    fixed_one = score(schedule_rows(fixed=("T3",), ratio=0.5), "resource")
    assert (fixed_one.verdict, fixed_one.reason) == ("nominated", "resource_requirements_established"), fixed_one.detail["decision"]
    assert fixed_one.detail["effect_label"] == research.SELECTION_BIAS_STATEMENT
    assert fixed_one.detail["decision"]["guarantee"] == "fixed_panel_guarantee_conditional"
    fixed_four = schedule_rows(fixed=("T3", "T4", "T5", "T6"), ratio=0.8)
    assert score(fixed_four, "correctness").verdict == "nominated"
    unchanged_cost = schedule_rows(fixed=("T3", "T4", "T5", "T6"), ratio=1.0)
    # an unchanged cost is within the tolerance, but at about a cent a pair against a ten-cent cap its evidence stays short of 200
    assert score(unchanged_cost, "correctness").reason == "route_requirements_not_established"
    assert score(unchanged_cost, "resource").verdict == "inconclusive"  # one route per run: a fix is not a saving
    broken = score(schedule_rows(broken=("T1", "T2", "T3", "T4", "T5", "T6"), ratio=0.5), "resource")
    assert (broken.verdict, broken.reason) == ("rejected", "success_loss_beyond_margin")
    dearer = score(schedule_rows(ratio=2.0), "correctness")
    assert (dearer.verdict, dearer.reason) == ("rejected", "cost_beyond_tolerance")
    rise = score(schedule_rows(ratio=1.3), "resource")  # the resource route rejects any supported cost rise, tolerance or not
    assert (rise.verdict, rise.reason) == ("rejected", "cost_increase")
    assert score(schedule_rows(ratio=1.3), "correctness").verdict == "inconclusive"  # 1.3 times is beyond the tolerance, unproven
    same = score(schedule_rows(), "resource")
    assert (same.verdict, same.reason) == ("inconclusive", "route_requirements_not_established")
    assert "effect_label" not in same.detail and same.verdict != "nominated"
    flat = score(schedule_rows(constant=True, ratio=0.5), "resource")  # a constant saving needs no estimate of any spread
    assert (flat.verdict, flat.reason) == ("nominated", "resource_requirements_established")


def test_the_report_keeps_every_task_the_limitation_and_the_diagnostics() -> None:
    found = score(schedule_rows(fixed=("T3",), ratio=0.5))
    detail = found.detail
    assert [row["task"] for row in detail["per_task"]] == list(research.TASKS)
    assert next(row for row in detail["per_task"] if row["task"] == "T3")["candidate_only_successes"] == 8
    t3 = next(row for row in detail["per_task"] if row["task"] == "T3")
    assert t3["baseline_mean_elapsed_seconds"] == "1" and t3["candidate_mean_bash_calls"] == "0.875" and Decimal(t3["baseline_mean_tokens"]) > 0
    unknown_time = {(row["task"], row["role"], row["repetition"]): (None if row["task"] == "T3" and row["role"] == "baseline" else 1.0)
                    for row in schedule_rows(fixed=("T3",), ratio=0.5)}
    unknown = research._score("resource", research.TASKS, "experiment", schedule_rows(fixed=("T3",), ratio=0.5), unknown_time, "d" * 64)
    assert next(row for row in unknown.detail["per_task"] if row["task"] == "T3")["baseline_mean_elapsed_seconds"] is None
    assert unknown.verdict == found.verdict
    assert any("4.167 points" in line and "1/24" in line for line in detail["limitations"])
    assert any("resource route accepts a mean success loss of up to 10 points" in line and "2.4 completely broken tasks" in line
               for line in detail["limitations"])
    other = score(schedule_rows(fixed=("T3",), ratio=0.5), "correctness").detail["limitations"]
    assert any("correctness route nominates only a success gain" in line and "beyond 5 points" in line for line in other)
    assert detail["limitations"][0] == research.SCOPE_STATEMENT and detail["limitations"][1] == research.GUARANTEE_STATEMENT
    decision = detail["decision"]
    assert decision["success_margin"] == "1/10" and decision["cost_tolerance"] == "3/16"
    assert score(schedule_rows(fixed=("T3",), ratio=0.5), "correctness").detail["decision"]["success_margin"] == "1/20"
    assert decision["guarantee"] == "fixed_panel_guarantee_conditional"
    assert decision["coverage"] == {"tasks": 24, "pairs_per_task": 8, "pairs": 192}
    assert decision["cost_support"] == {"metric": "capped_development_utility", "cap_usd": "1/10", "provenance": "approved_bounded_metric"}
    assert set(decision["gates"]) == {"nomination_success", "nomination_cost", "rejection_success", "rejection_cost"}
    assert decision["gates"]["nomination_success"]["tested_mean"] == "-1/10" and decision["gates"]["nomination_cost"]["threshold"] == 200
    assert decision["gates"]["rejection_cost"]["threshold"] == 400 and "critical_values" not in decision
    assert detail["arms"]["baseline"]["attempts"] == 192 and detail["arms"]["baseline"]["successes"] == 184
    assert [block["repetitions"] for block in detail["diagnostics"]["time_blocks"]] == [[0, 1], [2, 3], [4, 5], [6, 7]]
    assert set(found.measurements) == set(research.MEASUREMENT_KEYS)
    assert json.loads(canonical_json(detail)) == json.loads(json.dumps(detail, allow_nan=False))


def test_the_report_words_are_the_ones_the_evidence_supports() -> None:
    assert research.SCOPE_STATEMENT == (
        "Development results concern this fixed 24-task panel and pinned evaluation model. A nominee is selected development "
        "evidence, not independently validated general improvement. Its observed effect is subject to selection bias; the amount "
        "and sign of bias in an individual estimate are unknown.")
    assert research.GUARANTEE_STATEMENT == (
        "For a frozen candidate on fresh, complete, independent paired repetitions, the specified endpoint tests are uniformly "
        "level .005 for the fixed-panel mean targets under their stated support assumptions. Requiring both endpoints gives a "
        "conditional false-nomination probability at most .005 for a proposal that fails at least one route requirement, "
        "without endpoint independence. Across at most ten proposals, a union bound gives at most .05 if these conditional "
        "assumptions hold at every slot. Adaptively choosing candidates from prior feedback does not remove the need for that "
        "conditional validity. Neither this statement nor a simulator proves independence, cost support or unseen-task "
        "generalization. Missing support prevents a valid cost gate.")
    assert research.SELECTION_BIAS_STATEMENT in research.SCOPE_STATEMENT
    assert stats.GUARANTEE == "fixed_panel_guarantee_conditional"
    assert stats.EXPLORATORY == "exploratory mechanism diagnostic; not nomination-eligible"


def test_the_cost_report_keeps_the_raw_dollars_beside_the_capped_score(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = schedule_rows(fixed=("T3",), ratio=0.5)
    for index in (0, 1, 2):  # three baseline attempts cost more than the cap, one of them by a cent
        baseline_rows = [row for row in rows if row["role"] == "baseline"]
        baseline_rows[index]["resources"] = (baseline_rows[index]["resources"][0], baseline_rows[index]["resources"][1],
                                             Decimal(("0.11", "0.25", "3")[index]))
    found = score(rows)
    report = found.detail["cost_report"]
    assert report["metric"] == "capped_development_utility" and report["cap_usd"] == "0.1" and report["provenance"] == "approved_bounded_metric"
    baseline, candidate = report["arms"]["baseline"], report["arms"]["candidate"]
    assert (baseline["attempts"], baseline["cap_exceedances"], baseline["max_cost_usd"]) == (192, 3, "3")
    assert (candidate["attempts"], candidate["cap_exceedances"]) == (192, 0)
    assert Decimal(baseline["mean_cost_usd"]) > Decimal(baseline["capped_mean_cost_usd"]) and Decimal(candidate["mean_cost_usd"]) == Decimal(candidate["capped_mean_cost_usd"])
    raw_total = sum(row["resources"][2] for row in rows if row["role"] == "baseline")
    assert Decimal(found.detail["arms"]["baseline"]["cost_usd"]) == raw_total > Decimal("3.36")  # every raw dollar stays in the arm totals
    assert Decimal(baseline["mean_cost_usd"]) == raw_total / 192
    decision = found.detail["decision"]
    assert decision["cost_difference"] == pytest.approx(float(Decimal(found.measurements["cost_difference:usd"])))
    assert decision["capped_cost_difference"] != decision["cost_difference"]  # a named, separate field
    assert float(found.measurements["cost_difference:usd"]) < decision["capped_cost_difference"]  # raw dollars keep the outliers
    # An approval is for the capped metric only: without it the cost tests do not exist and nothing is nominated.
    monkeypatch.setattr(research, "POLICY", {**research.POLICY, "cost_support": {**research.POLICY["cost_support"], "provenance": "unreviewed"}})
    unapproved = score(schedule_rows(fixed=("T3",), ratio=0.5))
    assert (unapproved.verdict, unapproved.reason) == ("inconclusive", "cost_support_not_established")
    assert unapproved.detail["decision"]["guarantee"] == "exploratory mechanism diagnostic; not nomination-eligible"
    assert unapproved.detail["decision"]["gates"]["nomination_cost"] is None and "effect_label" not in unapproved.detail
    # The joint bound is claimed only beside a supported cost target; an exploratory report says it is exploratory instead.
    assert research.GUARANTEE_STATEMENT in found.detail["limitations"] and stats.EXPLORATORY not in found.detail["limitations"]
    assert research.GUARANTEE_STATEMENT not in unapproved.detail["limitations"] and stats.EXPLORATORY in unapproved.detail["limitations"]
    assert not any("capped development utility" in line for line in unapproved.detail["limitations"])


def test_a_receipt_above_its_allowance_is_complete_evidence_the_score_caps_and_the_totals_keep() -> None:
    # An attempt may cost more than the allowance a definition reserves (.11 against .10) and still be complete evidence.
    # The label reads the capped score; the arm totals and the measurements read every raw dollar.
    rows = schedule_rows(fixed=("T3",), ratio=0.5)
    over = [dict(row, resources=(row["resources"][0], row["resources"][1], Decimal("0.11"))) if row["role"] == "baseline" else row
            for row in rows]
    found = score(over)
    assert Decimal(found.detail["arms"]["baseline"]["cost_usd"]) == 192 * Decimal("0.11")
    assert found.detail["cost_report"]["arms"]["baseline"]["cap_exceedances"] == 192
    assert found.detail["cost_report"]["arms"]["baseline"]["capped_mean_cost_usd"] == "0.1"
    assert found.detail["cost_report"]["arms"]["baseline"]["mean_cost_usd"] == "0.11"
    assert Decimal(found.measurements["cost_difference:usd"]) < Decimal("-0.1")  # raw saving of about .105 per attempt
    assert found.detail["decision"]["capped_cost_difference"] == pytest.approx(-0.0940, abs=2e-3)


def test_the_horizon_and_the_cap_are_read_from_the_policy_not_fixed_in_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    scale_policy(monkeypatch, SMALL_TASKS, SMALL_REPETITIONS, SMALL_BLOCKS)  # two tasks of two repetitions: four pairs
    rows = schedule_rows(fixed=("T1",), ratio=0.5)
    assert len(rows) == 8
    decision = score(rows).detail["decision"]
    assert decision["coverage"] == {"tasks": 2, "pairs_per_task": 2, "pairs": 4}
    monkeypatch.setattr(research, "POLICY", {**research.POLICY, "cost_support": {**research.POLICY["cost_support"], "cap_usd": (1, 5)}})
    assert research.policy_cost_support().cap == Fraction(1, 5)
    found = score(rows)
    assert found.detail["decision"]["cost_support"]["cap_usd"] == "1/5" and found.detail["cost_report"]["cap_usd"] == "0.2"


def test_the_label_reads_the_declared_policy_and_never_the_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    # 8 of 192 pairs lost (4.2 points): too many losses to establish non-inferiority at ten points, enough at twenty
    lost_one = schedule_rows(broken=("T1",), ratio=0.5)
    lost = score(lost_one, "resource")
    assert (lost.verdict, lost.reason) == ("inconclusive", "route_requirements_not_established")
    monkeypatch.setattr(research, "POLICY", {**research.POLICY, "success_margin_points": {"resource": 20, "correctness": 5}})
    assert score(lost_one, "resource").verdict == "nominated"
    assert score(lost_one, "resource").detail["decision"]["success_margin"] == "1/5"
    monkeypatch.undo()
    dearer = schedule_rows(ratio=2.0)
    assert score(dearer, "correctness").reason == "cost_beyond_tolerance"
    monkeypatch.setattr(research, "POLICY", {**research.POLICY, "cost_tolerance": (1, 1)})  # a tolerance of 100% makes 2.0 the limit
    assert score(dearer, "correctness").verdict == "inconclusive"
    assert score(dearer, "resource").reason == "cost_increase"  # the resource route reads no tolerance
    monkeypatch.undo()
    rows = schedule_rows(fixed=("T3",), ratio=0.5)
    monkeypatch.setattr(stats, "diagnostics", lambda *args, **kwargs: {"label": "nominated"})  # a lying diagnostic cannot move the label
    assert score(rows, "resource").verdict == "nominated"
    monkeypatch.setattr(stats, "decide", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("decided")))
    with pytest.raises(AssertionError, match="decided"):
        score(rows, "resource")


def test_an_unpaired_or_unknown_row_is_corruption_not_a_label() -> None:
    rows = schedule_rows()
    with pytest.raises(RecordIntegrityError):
        score(rows[:-1])
    with pytest.raises(RecordIntegrityError):
        score([*rows, rows[0]])
    with pytest.raises(RecordIntegrityError):
        score([dict(row, role="control") if index == 0 else row for index, row in enumerate(rows)])


def test_an_identity_changed_during_one_advance_stops_the_next_spawn(synthetic_execution: dict,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": candidate(case, "identity scenario"), "hypothesis": "Change an identity inside one advance."}, grant=case["grant"])
    case["after_attempt"] = lambda count: monkeypatch.setattr(research, "runtime_identity", lambda config: "0" * 64) if count == 3 else None
    held = research.advance_research(case["root"], grant=case["grant"])
    assert held["state"] == "held" and held["started_attempts"] == 3 == len(case["counts"]) and not held["decisions"], held


def test_a_label_needs_the_independent_replay_of_the_complete_campaign(synthetic_execution: dict,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    varied_costs(case, 0.5)
    changed = candidate(case, "cheaper guide")
    case["costs"][changed] = case["varied"](changed)
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline, "candidate": changed,
        "hypothesis": "A complete schedule whose independent replay says it is incomplete."}, grant=case["grant"])
    monkeypatch.setattr(research, "report_campaign", lambda *args, **kwargs: {"complete": False})
    held = research.advance_research(case["root"], grant=case["grant"])
    assert held["state"] == "held" and held["started_attempts"] == attempts_in(1) and not held["decisions"], held
    assert not (case["root"] / "iterations/0001/decision.json").exists()


@pytest.mark.parametrize("identity", ["harness", "runtime", "controller", "policy"])
def test_a_changed_identity_between_trials_spawns_nothing_more(synthetic_execution: dict, monkeypatch: pytest.MonkeyPatch,
                                                              tmp_path: Path, identity: str) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": candidate(case, "identity scenario"), "hypothesis": "Change an identity between trials."}, grant=case["grant"])
    first = research.advance_research(case["root"], grant=case["grant"], stop_after=2)
    assert first["started_attempts"] == 2 == len(case["counts"])
    if identity == "harness":
        monkeypatch.setattr(harness, "harness_source_identity", lambda: "0" * 64)
    elif identity == "runtime":
        monkeypatch.setattr(research, "runtime_identity", lambda config: "0" * 64)
    elif identity == "policy":
        monkeypatch.setattr(research, "POLICY_SHA256", "0" * 64)
    else:
        altered = tmp_path / "research.py"
        altered.write_text(Path(research.__file__).read_text() + "\n# altered\n")
        monkeypatch.setattr(research, "__file__", str(altered))
    for _ in range(2):
        with pytest.raises(RecordIntegrityError, match="frozen evaluator|qualified frozen policy"):
            research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert len(case["counts"]) == 2


@pytest.fixture
def synthetic_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A complete two-task, two-repetition schedule (ten attempts) run by a double instead of a provider."""
    scale_policy(monkeypatch, SMALL_TASKS, SMALL_REPETITIONS, SMALL_BLOCKS)
    return execution_double(build_case(tmp_path), monkeypatch)


@pytest.fixture
def wide_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Six tasks and four repetitions (fifty attempts): enough pairs for the rule to be able to nominate."""
    scale_policy(monkeypatch, WIDE_TASKS, WIDE_REPETITIONS, WIDE_BLOCKS)
    return execution_double(build_case(tmp_path, route="correctness"), monkeypatch)


def execution_double(case: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Replace the provider with a double. `case["costs"]` maps a producer commit to a cost, or to a function of the attempt
    key; `case["fails"]` is a function of the key that makes that attempt's artifact wrong."""
    original = harness.run_campaign
    def run(spec, tasks, **kwargs):
        by_task = {task.id:task for task in tasks}
        def execute(key, prior, directory):
            member = spec.members[spec.member_name(key.task_id,key.condition)]
            case["counts"].append(key)
            cost = case["costs"].get(member.condition_source_commit,0.005)
            cost = cost(key) if callable(cost) else cost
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
            wrong = (case.get("fail_canary") and key.task_id == "cli-canary") or (key.task_id != "cli-canary" and case.get("fails") and case["fails"](key))
            actual = b"wrong canary\n" if wrong else expected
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
            finalized = store.finalize(execution=execution,grade=grade,usage=usage,
                artifacts=artifacts,evidence_complete=True,observed_model=parsed.receipt.observed_model,exit_code=0)
            if case.get("after_attempt"):
                case["after_attempt"](len(case["counts"]))
            return finalized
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
    # Builds run contained in a pin's source tree, where the toolchain double logs; the product test may only read its source,
    # so the double prints its row into the check's published output.
    logs = [*(case["root"] / "pins").glob("*/*/source/cargo-environments.jsonl"), case["root"] / "iterations/0001/product-check.stdout"]
    rows = [json.loads(line) for log in logs for line in log.read_text().splitlines()]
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


def varied_costs(case: dict, ratio: float, level: float = 1.0) -> None:
    """Costs with a spread: the candidate costs `ratio` times the baseline's, and `level` scales both. The rule reads the score
    capped at ten cents, so a small panel carries evidence of 200 only when its costs are a good share of the cap."""
    def cost(key, scale):
        return level * scale * (0.01 + 0.001 * ((key.repetition * 7 + sum(map(ord, key.task_id)) * 3) % 5))
    baseline = case["spec"].initial_baseline
    case["costs"][baseline] = lambda key: cost(key, 1.0)
    case["varied"] = lambda commit: (lambda key: cost(key, ratio))


def test_a_complete_schedule_decides_once_replays_and_never_adopts(synthetic_execution: dict) -> None:
    case=synthetic_execution
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"efficient guide")
    varied_costs(case,0.5)
    case["costs"][changed]=case["varied"](changed)
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Reduce measured work."},grant=case["grant"])
    stopped=research.advance_research(case["root"],grant=case["grant"],stop_after=3)
    assert stopped["hold"]=="operator_stop" and stopped["started_attempts"]==3 and not stopped["decisions"],stopped
    final=research.advance_research(case["root"],grant=case["grant"])
    assert final["state"]=="finished" and final["started_attempts"]==final["completed_attempts"]==attempts_in(1)==10,final
    assert len(final["decisions"])==1 and final["decisions"][0]["verdict"] in stats.LABELS
    assert final["decisions"][0]["verdict"] != "retained"
    # The incumbent never moves, whatever the label.
    assert final["baseline"]==case["spec"].initial_baseline and final["candidate"] is None
    assert final==research.report_research(case["root"])==research.advance_research(case["root"],grant=case["grant"])
    assert len(case["counts"])==len(set(case["counts"]))==10
    assert final["assessment"]["route"]=="resource" and final["assessment"]["verdict"]==final["decisions"][0]["verdict"]
    assert set(final["measurements"]) == set(research.MEASUREMENT_KEYS)
    decision_path=case["root"]/"iterations/0001/decision.json"
    original=decision_path.read_bytes()
    changed_decision=json.loads(original)
    changed_decision["reason"]=next(reason for reason in stats.REASONS if reason != changed_decision["reason"])
    decision_path.write_text(json.dumps(changed_decision))
    with pytest.raises(RecordIntegrityError,match="independently replay"):
        research.report_research(case["root"])
    with pytest.raises(RecordIntegrityError,match="iteration allowance exhausted|independently replay"):
        research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
            "hypothesis":"Cannot use altered decisions."},grant=case["grant"])
    decision_path.write_text(json.dumps({**json.loads(original),"reason":"unreplayed_reason"}))
    with pytest.raises(RecordIntegrityError,match="decision reason"):  # a reason outside the vocabulary is not even read
        research.report_research(case["root"])
    decision_path.write_bytes(original)
    assert research.report_research(case["root"])==final


def test_no_label_exists_before_the_last_scheduled_attempt_and_a_bad_candidate_is_not_stopped_early(wide_execution: dict) -> None:
    case=wide_execution
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"expensive scenario")
    varied_costs(case,8.0,0.5)  # eight times the cost, at the level that keeps the whole schedule inside the allocation
    case["costs"][changed]=case["varied"](changed)
    item,_=research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Measure a resource regression."},grant=case["grant"])
    total=attempts_in(1)
    for stop in (3,total-1):  # the candidate costs eight times as much from the first pair, and the run goes on
        result=research.advance_research(case["root"],grant=case["grant"],stop_after=stop-len(case["counts"]))
        assert result["hold"]=="operator_stop" and result["started_attempts"]==stop and not result["decisions"],result
        waiting=assessed(case,item)
        assert (waiting.verdict,waiting.reason)==(None,research.AWAITING_SCHEDULE)
    assert not (case["root"]/"iterations/0001/decision.json").exists()
    result=research.advance_research(case["root"],grant=case["grant"])
    assert result["started_attempts"]==total and result["decisions"][0]["verdict"]=="rejected",result
    assert result["decisions"][0]["reason"]=="cost_beyond_tolerance"
    assert result["baseline"]==case["spec"].initial_baseline
    assert research.report_research(case["root"])==result
    child=Path(case["root"])/"iterations/0001/assessment/campaign"
    assert report_campaign((child,))["complete"]


def test_a_nominated_candidate_never_becomes_the_incumbent(wide_execution: dict) -> None:
    case=wide_execution
    research.initialize_research(case["spec"],case["grant"])
    changed=candidate(case,"cheaper and correct guide")
    varied_costs(case,0.5,3.5)  # half the cost at a level where 24 pairs can carry evidence of 200
    case["costs"][changed]=case["varied"](changed)
    case["fails"]=lambda key: key.condition=="baseline"  # the baseline fails every task and the candidate passes every one
    research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":changed,
        "hypothesis":"Fix every task and cost less."},grant=case["grant"])
    final=research.advance_research(case["root"],grant=case["grant"])
    assert final["state"]=="finished" and final["started_attempts"]==attempts_in(1)==50,(final["hold"],final.get("error"),final.get("failed_phase"))
    decision=final["decisions"][0]
    assert (decision["verdict"],decision["reason"])==("nominated","correctness_requirements_established"),final["assessment"]
    assert decision["candidate"]==changed and final["baseline"]==case["spec"].initial_baseline
    assert research._iterations(case["root"],case["spec"])[0].baseline==case["spec"].initial_baseline
    assessment=final["assessment"]
    assert assessment["effect_label"]==research.SELECTION_BIAS_STATEMENT and assessment["route"]=="correctness"
    assert any("4.1" in line or "weighs 1/6" in line for line in assessment["limitations"])
    assert [row["task"] for row in assessment["per_task"]]==list(WIDE_TASKS)
    assert all(row["baseline_successes"]==0 and row["candidate_successes"]==4 for row in assessment["per_task"])
    assert float(final["measurements"]["success_difference:points"])==100.0
    assert float(final["measurements"]["cost_difference:percent"])==pytest.approx(-50.0)
    assert assessment["arms"]["baseline"]["successes"]==0 and assessment["arms"]["baseline"]["cost_per_success_usd"] is None
    assert assessment["arms"]["candidate"]["cost_per_success_usd"] is not None
    assert [block["repetitions"] for block in assessment["diagnostics"]["time_blocks"]]==[[0,1],[2,3]]
    assert final==research.report_research(case["root"])
    with pytest.raises(RecordIntegrityError,match="iteration allowance exhausted"):
        research.register_proposal(case["root"],{"baseline":case["spec"].initial_baseline,"candidate":case["spec"].initial_baseline,
            "hypothesis":"A second hypothesis in the same run."},grant=case["grant"])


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
    assert result["state"]=="held" and len(case["counts"])==attempts_in(1),result
    monkeypatch.setattr(research,"_publish",original)
    with pytest.raises(RecordIntegrityError):
        research.advance_research(case["root"],grant=case["grant"])
    assert len(case["counts"])==attempts_in(1)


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


@pytest.mark.parametrize("changes", [{"max_iterations":2},{"max_attempts":387},{"max_usd":float("nan")},
    {"max_iterations":True},{"max_attempts":0},{"research_id":"not-a-digest"}])
def test_research_grants_reject_unsafe_limits(research_case: dict, changes: dict) -> None:
    with pytest.raises(RecordIntegrityError):
        replace(research_case["grant"],**changes)


def local_test_research_cli_scripted_campaign_and_retention(research_case: dict, tmp_path: Path) -> None:
    """Real preserved CLI, local response fixture, no application-layer mocks. The complete schedule is 386 native attempts, so
    this drives the first few through the real command line and checks that no label exists before the last one."""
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
        spec=research.ResearchSpec.create(config,consent,case["source"],baseline,Path(case["spec"].cargo),
                                          controller_source_commit=baseline,route="resource")
        grant=research.ResearchGrant(spec.identity,"Synthetic endpoint test only; no live grant.",1,attempts_in(1),2)
        spec_path,grant_path=tmp_path/"spec.json",tmp_path/"grant.json"
        spec_path.write_text(canonical_json(record_dict(spec)))
        grant_path.write_text(canonical_json(record_dict(grant)))
        changed=candidate(case,"efficient guidance")
        proposal=tmp_path/"proposal.json"
        proposal.write_text(json.dumps({"baseline":spec.initial_baseline,"candidate":changed,
                                       "hypothesis":"Exercise native CLI transport."}))
        entry=[sys.executable,"-I",research.__file__]
        def invoke(*args, expected_exit: int = 0):
            result=subprocess.run([*entry,*args],stdin=subprocess.DEVNULL,capture_output=True,timeout=5400)
            assert result.returncode==expected_exit,result.stderr.decode()+result.stdout.decode()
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
        stopped=subprocess.run([*entry,"advance",str(case["root"]),"--grant",str(grant_path),"--stop-after","3"],
                               stdin=subprocess.DEVNULL,capture_output=True,timeout=5400)
        held=json.loads(stopped.stdout)
        assert stopped.returncode==1 and not stopped.stderr and held["hold"]=="operator_stop",held
        assert held["started_attempts"]==3 and not held["decisions"] and "assessment" not in held
        replayed=invoke("report",str(case["root"]),expected_exit=1)
        assert replayed==held and replayed["started_attempts"]==replayed["completed_attempts"]==3
        assert requests and all(row["model"]==config.model for row in requests)
        for name in ("canary","assessment"):
            _,starts,results,faults=harness.load_campaign_bundles((case["root"]/f"iterations/0001/{name}/campaign",))
            assert not faults and len(starts)==len(results)
            assert all(result.backend=="synthetic" and not result.live_study_evidence for result in results)


def spy(monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> list:
    """Record every call of `owner.name` (arguments included) and let it run."""
    calls, original = [], getattr(owner, name)

    def recorded(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)
    monkeypatch.setattr(owner, name, recorded)
    return calls


def test_a_call_reads_and_verifies_the_campaign_once_and_only_the_new_attempt_after_a_dispatch(
        synthetic_execution: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    item = register_case(case, "per-call work")
    # Preparation happens in the first call; the call counts below are for a call that only dispatches.
    research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    evidence_loads, prepared = spy(monkeypatch, research._Evidence, "__init__"), spy(monkeypatch, research, "_prepared")
    steps, scores = spy(monkeypatch, research, "_last_step"), spy(monkeypatch, research, "_score")
    refreshes = spy(monkeypatch, research._Campaign, "refresh")
    listed = []
    original_refresh = research._Campaign.refresh

    def counting(self):
        listed.append(sorted(self._listing() - self.seen))
        original_refresh(self)
    monkeypatch.setattr(research._Campaign, "refresh", counting)
    refreshed = 0
    for _ in range(4):
        before = len(case["counts"])
        evidence_loads.clear(), prepared.clear(), steps.clear(), scores.clear(), refreshes.clear(), listed.clear()
        result = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
        assert result["hold"] == "operator_stop" and len(case["counts"]) == before + 1, result
        assert len(evidence_loads) == 1 and len(prepared) == 1  # every check of the call reads the one verified load
        assert len(steps) == 1  # and the controller steps are scanned once
        assert not scores  # a call that decides nothing scores nothing
        assert all(len(new) == 1 for new in listed) and len(listed) <= 1  # only the attempt the call dispatched is verified again
        refreshed += len(listed)
    # The call that started the assessment campaign read it whole; the other three brought a started campaign forward.
    assert refreshed == 3
    del item


def register_case(case: dict, text: str) -> research.ResearchIteration:
    changed = candidate(case, text)
    item, _ = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline, "candidate": changed,
        "hypothesis": "Exercise the per-call work."}, grant=case["grant"])
    return item


def test_the_evidence_a_call_carries_forward_equals_a_fresh_full_load_after_every_dispatch(
        synthetic_execution: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    register_case(case, "equivalence")
    made = []
    original = research._Evidence.__init__

    def keep(self, *args, **kwargs):
        original(self, *args, **kwargs)
        made.append(self)
    monkeypatch.setattr(research._Evidence, "__init__", keep)
    for _ in range(attempts_in(1)):
        research.advance_research(case["root"], grant=case["grant"], stop_after=1)
        for campaign in made[-1]._campaigns.values():
            if campaign.started:
                spec, starts, results, faults = harness.load_campaign_bundles((campaign.directory,))
                assert (campaign.spec, campaign.starts, campaign.results) == (spec, starts, results)  # same records, same order
                assert sorted(campaign.faults) == sorted(faults)
    assert research.report_research(case["root"])["state"] == "finished"


def test_an_altered_earlier_attempt_is_still_refused_before_anything_more_is_spawned(
        synthetic_execution: dict) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    register_case(case, "tamper")
    for _ in range(4):
        research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    spawned = len(case["counts"])
    first = sorted((case["root"] / "iterations/0001/canary/campaign/attempts").iterdir())[0]
    with (first / "events.jsonl").open("ab") as stream:
        stream.write(b'{"type":"unexpected"}\n')  # an earlier attempt, closed long ago, is altered
    with pytest.raises(RecordIntegrityError):
        research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert len(case["counts"]) == spawned


def test_a_decision_scores_once_in_the_call_that_makes_it_and_once_in_a_report(synthetic_execution: dict,
                                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    changed = candidate(case, "scores once")
    varied_costs(case, 0.5)
    case["costs"][changed] = case["varied"](changed)
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline, "candidate": changed,
        "hypothesis": "Score once."}, grant=case["grant"])
    research.advance_research(case["root"], grant=case["grant"], stop_after=attempts_in(1) - 1)
    scores = spy(monkeypatch, research, "_score")
    final = research.advance_research(case["root"], grant=case["grant"])
    assert final["state"] == "finished" and len(scores) == 1  # the decision and the status that reports it share one scoring
    scores.clear()
    assert research.report_research(case["root"]) == final and len(scores) == 1
    scores.clear()
    assert research.advance_research(case["root"], grant=case["grant"]) == final and len(scores) == 1


def test_an_incomplete_schedule_has_no_evidence_digest_to_compute(synthetic_execution: dict) -> None:
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    item = register_case(case, "no digest yet")
    research.advance_research(case["root"], grant=case["grant"], stop_after=attempts_in(1) - 1)
    waiting = assessed(case, item)
    assert (waiting.verdict, waiting.reason, waiting.digest, waiting.detail) == (None, research.AWAITING_SCHEDULE, None, None)
    research.advance_research(case["root"], grant=case["grant"])
    done = assessed(case, item)
    assert done.verdict in stats.LABELS and len(done.digest) == 64


def test_trial_views_group_by_trial_the_way_the_per_trial_scan_did(synthetic_execution: dict) -> None:
    """The reference below is the scan `trial_views` used before it grouped records by trial; both must give the same views."""
    from bench.report import trial_views
    from bench.trial_records import derive_trial_disposition
    case = synthetic_execution
    research.initialize_research(case["spec"], case["grant"])
    item = register_case(case, "views")
    research.advance_research(case["root"], grant=case["grant"], stop_after=7)
    campaign = research._Evidence(case["root"], case["spec"], [item]).campaign(item, "assessment")
    schedule = tuple((campaign.spec.identity, *entry) for entry in campaign.spec.schedule)
    starts, results = campaign.starts, campaign.results
    reference = []
    for trial in schedule:
        trial_starts = [start for start in starts if start.key.trial == trial]
        trial_results = sorted((result for result in results if result.key.trial == trial), key=lambda result: result.key.ordinal)
        disposition = derive_trial_disposition(trial, starts=trial_starts, results=trial_results,
                                               retry_allowance=campaign.spec.retry_allowance(trial))
        reference.append((trial, disposition, tuple(trial_results)))
    got = trial_views(schedule, starts, results, campaign=campaign.spec)
    assert [(view.trial, view.disposition, view.attempts) for view in got] == reference
    assert any(view.disposition.kind == "pending" for view in got) and any(view.disposition.kind != "pending" for view in got)


def interrupted_comparison(case: dict, count: int) -> tuple[dict, dict]:
    """Run a real prefix with the test provider and prepare a separate authorization for the same products."""
    spec = case["spec"]
    research.initialize_research(spec, case["grant"])
    proposal = {"baseline": spec.initial_baseline, "candidate": candidate(case, "changed producer"),
                "hypothesis": "Reduce the number of tool requests."}
    research.register_proposal(case["root"], proposal, grant=case["grant"])
    first = research.advance_research(case["root"], grant=case["grant"], stop_after=count)
    assert first["hold"] == "operator_stop" and first["started_attempts"] == count
    return proposal, first


def new_segment(case: dict, checkpoint, name: str = "next") -> tuple:
    root = case["root"].parent / name
    old = case["spec"]
    config = replace(old.config, output_root=str(root), pin_root=str(root / "pins"))
    consent = replace(old.preparation_consent, output_roots=(str(root),))
    spec = replace(old, config=config, preparation_consent=consent, checkpoint=checkpoint)
    assert research.ResearchSpec.from_dict(record_dict(spec)) == spec
    return root, spec, replace(case["grant"], research_id=spec.identity, approval_quote="New synthetic authority for " + name)


@pytest.mark.parametrize("count", [1, 2, 5, 9])
def test_checkpoint_preserves_the_schedule_even_inside_a_pair(synthetic_execution: dict, count: int) -> None:
    case = synthetic_execution
    case["fails"] = lambda key: key.task_id == "T1" and key.condition == "candidate"
    proposal, first = interrupted_comparison(case, count)
    mark = research.inspect_checkpoint(case["root"])
    assert mark.count == count and Decimal(mark.spent_usd) == Decimal(first["spent_api_equivalent_usd"])
    root, spec, grant = new_segment(case, mark)
    with pytest.raises(RecordIntegrityError, match="grant identity"):
        research.initialize_research(spec, case["grant"])
    research.initialize_research(spec, grant)
    research.register_proposal(root, proposal, grant=grant)
    ready = research.advance_research(root, grant=grant, stop_after=0)
    assert ready["hold"] == "operator_stop" and ready["started_attempts"] == count
    assert ready["checkpoint"]["new_attempts"] == 0 and Decimal(ready["checkpoint"]["new_spent_usd"]) == 0
    assert len(case["counts"]) == count
    final = research.advance_research(root, grant=grant)
    assert final["state"] == "finished" and final["started_attempts"] == attempts_in(1)
    assert final["checkpoint"]["uninterrupted"] is False and final["checkpoint"]["new_attempts"] == attempts_in(1) - count
    assert Decimal(final["checkpoint"]["new_spent_usd"]) + Decimal(mark.spent_usd) == Decimal(final["spent_api_equivalent_usd"])
    assert research.report_research(root) == final and research.report_research(case["root"]) == first
    expected = []
    for name in ("canary", "assessment"):
        spec = harness._load_campaign(root / "iterations/0001" / name / "campaign")
        expected.extend((spec.identity, *entry) for entry in spec.schedule)
    assert [key.trial for key in case["counts"]] == expected
    assert len(set(case["counts"])) == attempts_in(1)
    assert research.advance_research(root, grant=grant) == final
    assert len(case["counts"]) == attempts_in(1)


def test_a_second_interruption_continues_from_the_latest_verified_observation(synthetic_execution: dict) -> None:
    case = synthetic_execution
    proposal, _ = interrupted_comparison(case, 3)
    source = case["root"]
    for name, count, fresh in [("second", 3, 4), ("third", 7, 3)]:
        cp = research.inspect_checkpoint(source)
        assert cp.count == count
        root, spec, grant = new_segment(case, cp, name)
        research.initialize_research(spec, grant)
        research.register_proposal(root, proposal, grant=grant)
        status = research.advance_research(root, grant=grant, stop_after=fresh)
        assert status["checkpoint"]["new_attempts"] == fresh
        assert len(case["counts"]) == count + fresh
        source = root
    assert status["state"] == "finished" and len(set(case["counts"])) == 10
    with pytest.raises(RecordIntegrityError, match="incomplete"):
        research.inspect_checkpoint(source)


def test_recovery_rejects_damaged_evidence_before_dispatch(synthetic_execution: dict) -> None:
    case = synthetic_execution
    proposal, _ = interrupted_comparison(case, 6)
    source = case["root"]
    mark = research.inspect_checkpoint(source)
    root, spec, grant = new_segment(case, mark)
    initial = set(case["counts"])
    research.initialize_research(spec, grant)
    with pytest.raises(RecordIntegrityError, match="checkpoint candidate"):
        research.register_proposal(root, dict(proposal, candidate=spec.initial_baseline), grant=grant)
    research.register_proposal(root, proposal, grant=grant)
    rows = source / "iterations/0001/assessment/campaign/attempts"
    trial = rows / harness.campaign_attempt_name(case["counts"][3])
    result = trial / "result.json"
    original = result.read_bytes()
    raw = json.loads(original)
    changed = {**raw, "grade": {"kind": "fail", "reason": "mismatch"}}
    result.write_text(canonical_json(changed))
    with pytest.raises(RecordIntegrityError, match="grade does not replay"):
        research.inspect_checkpoint(source)
    result.write_bytes(original)
    result.rename(source / "saved.json")
    with pytest.raises(RecordIntegrityError, match="unfinished"):
        research.inspect_checkpoint(source)
    (source / "saved.json").rename(result)
    trial.rename(source / "out-of-order")
    with pytest.raises(RecordIntegrityError, match="skips a scheduled trial"):
        research.inspect_checkpoint(source)
    (source / "out-of-order").rename(trial)
    result.rename(source / "saved.json")
    result.symlink_to(source / "saved.json")
    with pytest.raises(RecordIntegrityError):
        research.inspect_checkpoint(source)
    result.unlink()
    (source / "saved.json").rename(result)
    assert research.inspect_checkpoint(source) == mark
    assert research.advance_research(root, grant=grant, stop_after=0)["started_attempts"] == 6
    copied = root / result.relative_to(source)
    assert copied.read_bytes() == original and not copied.samefile(result)
    copied.write_text(canonical_json(changed))
    with pytest.raises(RecordIntegrityError, match="inherited checkpoint"):
        research.advance_research(root, grant=grant)
    assert set(case["counts"]) == initial and len(case["counts"]) == 6
    assert result.read_bytes() == original
    copied.write_bytes(original)
    stopped = research.advance_research(root, grant=grant, stop_after=1)
    assert stopped["hold"] == "controller_fault" and stopped["started_attempts"] == 6
    assert len(case["counts"]) == 6
    clean, fresh, independent = new_segment(case, mark, name="undamaged")
    research.initialize_research(fresh, independent)
    research.register_proposal(clean, proposal, grant=independent)
    assert research.advance_research(clean, grant=independent, stop_after=1)["started_attempts"] == 7
    assert len(case["counts"]) == len(set(case["counts"])) == 7


def test_checkpoint_never_refreshes_the_budget_or_selects_a_new_schedule(synthetic_execution: dict) -> None:
    case = synthetic_execution
    case["costs"][case["spec"].initial_baseline] = 0.96
    proposal, _ = interrupted_comparison(case, 4)
    mark = research.inspect_checkpoint(case["root"])
    for change in ("seed", "digest", "hypothesis", "original"):
        root, spec, grant = new_segment(case, mark, name=change)
        offer = dict(proposal)
        if change == "seed":
            spec = replace(spec, config=replace(spec.config, seed=spec.config.seed + 1))
        if change == "digest":
            spec = replace(spec, checkpoint=replace(mark, evidence_sha256="e" * 64))
        if change == "hypothesis":
            offer["hypothesis"] += " Altered."
        grant = replace(grant, research_id=spec.identity)
        research.initialize_research(spec, grant)
        research.register_proposal(root, offer, grant=grant)
        held = research.advance_research(root, grant=grant)
        assert held["state"] == "held"
        if change == "original":
            assert held["hold"] == "usage_allowance_exhausted"
            assert held["checkpoint"]["new_attempts"] == 0
        else:
            assert held["hold"] == "preparation_or_evidence_fault"
        assert len(case["counts"]) == 4


def test_a_new_interrupted_attempt_keeps_its_reservation_after_transfer(synthetic_execution: dict) -> None:
    case = synthetic_execution
    proposal, _ = interrupted_comparison(case, 3)
    root, spec, grant = new_segment(case, research.inspect_checkpoint(case["root"]))
    research.initialize_research(spec, grant)
    research.register_proposal(root, proposal, grant=grant)
    case["crash_after_start"] = True
    with pytest.raises(RuntimeError, match="synthetic crash after durable start"):
        research.advance_research(root, grant=grant)
    report = research.report_research(root)
    assert report["state"] == "held"
    assert report["started_attempts"] == 4 and report["completed_attempts"] == 3
    assert Decimal(report["reserved_api_equivalent_usd"]) == Decimal("0.1")
    assert report["checkpoint"]["new_attempts"] == 1
    assert Decimal(report["checkpoint"]["new_spent_usd"]) == 0
    with pytest.raises(RecordIntegrityError, match="unfinished"):
        research.inspect_checkpoint(root)
    assert research.advance_research(root, grant=grant)["state"] == "held"
    assert len(case["counts"]) == 4


def test_only_an_unambiguous_zero_work_weekly_refusal_can_leave_a_pending_key() -> None:
    from copy import deepcopy
    from bench.trial_records import AttemptKey, AttemptResult, ExecutionOutcome, Usage
    key = AttemptKey("a" * 64, "T1", "candidate", 0, 0)
    result = AttemptResult(key, "claude_cli", ExecutionOutcome("infrastructure_error", "receipt_integrity"),
        Grade("not_run", "receipt_integrity"), Usage(0, 0, 0, 0, 0, 1, 0, "claude_terminal", "partial"),
        {}, False, "a" * 64, requested_model="test-model", exit_code=-9)
    usage = dict(input_tokens=0, output_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                 server_tool_use=dict(web_search_requests=0, web_fetch_requests=0),
                 cache_creation=dict(ephemeral_1h_input_tokens=0, ephemeral_5m_input_tokens=0),
                 output_tokens_details=dict(thinking_tokens=0), iterations=[])
    events = [
        dict(type="system", subtype="init", apiKeySource="none", claude_code_version="2.1.283"),
        dict(type="rate_limit_event", rate_limit_info=dict(status="rejected", rateLimitType="seven_day",
             isUsingOverage=False, overageStatus="rejected", resetsAt=100,
             unifiedWindows=dict(seven_day=dict(utilization=1, resetsAt=100)))),
        dict(type="assistant", error="rate_limit", message=dict(model="<synthetic>", usage=deepcopy(usage),
             content=[dict(type="text", text="refused")])),
        dict(type="result", is_error=True, terminal_reason="api_error", subtype="success", permission_denials=[],
             api_error_status=429, modelUsage={}, total_cost_usd=0, duration_api_ms=0, usage=usage)]
    for event in events:
        event["session_id"] = "same-session"
    assert research._weekly_refusal(result, events) == 100
    for corrupt in (
        lambda e: e[-1].pop("permission_denials"),
        lambda e: e[-1].update(permission_denials=[{}]),
        lambda e: e[-1].update(modelUsage={"another": {}}),
        lambda e: e[-1].update(session_id="different-session"),
        lambda e: e[-1].update(api_error_status=503),
        lambda e: e[-1].update(total_cost_usd=0.001),
        lambda e: e[-1]["usage"].update(input_tokens=True),
        lambda e: e[-1]["usage"]["server_tool_use"].update(web_search_requests=1),
        lambda e: e[-1]["usage"].update(iterations=[{}]),
        lambda e: e[2]["message"]["usage"]["cache_creation"].update(ephemeral_1h_input_tokens=1),
        lambda e: e[2]["message"].update(model="real"),
        lambda e: e[2]["message"]["content"].append({"type": "tool_use"}),
        lambda e: e[1]["rate_limit_info"].update(rateLimitType="five_hour"),
        lambda e: e[1]["rate_limit_info"].update(isUsingOverage=True),
        lambda e: e[1]["rate_limit_info"].update(resetsAt=101),
        lambda e: e.insert(2, {"type": "stream_event"}),
        lambda e: e.append(dict(e[-1])),
    ):
        changed = deepcopy(events)
        corrupt(changed)
        with pytest.raises(RecordIntegrityError, match="zero-work weekly refusal"):
            research._weekly_refusal(result, changed)


def test_an_interruption_while_copying_an_attempt_is_not_a_new_call(synthetic_execution: dict, monkeypatch) -> None:
    case = synthetic_execution
    proposal, _ = interrupted_comparison(case, 4)
    mark = research.inspect_checkpoint(case["root"])
    root, spec, grant = new_segment(case, mark)
    research.initialize_research(spec, grant)
    research.register_proposal(root, proposal, grant=grant)
    write = harness._write_private
    copied = []

    def fail_during_transfer(path, data):
        if root in path.parents and "incoming" in path.parts and path.name == "result.json":
            copied.append(path)
            if len(copied) == 3:
                raise OSError("interrupted evidence copy")
        write(path, data)

    monkeypatch.setattr(harness, "_write_private", fail_during_transfer)
    held = research.advance_research(root, grant=grant)
    assert len(copied) == 3 and len(case["counts"]) == 4
    assert held["state"] == "held" and held["started_attempts"] == 0
    assert Decimal(held["spent_api_equivalent_usd"]) == 0
    assert not list(root.glob("iterations/*/*/campaign/attempts/*"))
    assert research.inspect_checkpoint(case["root"]) == mark
    assert research.report_research(root)["started_attempts"] == 0
