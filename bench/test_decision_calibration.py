"""The calibration simulator on invented attempts: exact effects, the shared rule code path and the selection arithmetic."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import random
import statistics

import pytest

from bench import decision_calibration as calibration
from bench import research, stats
from bench.manifest import CORE_TASK_IDS, canonical_json
from bench.decision_calibration import (Attempt, Cell, Ceilings, binomial_cdf, build_world, calibrate, draw_study, exceed_count,
                                        nominated, plan_candidate, read_attempts, run_cell, select_critical_value,
                                        select_critical_values, seed_of, study_ceilings, upper_bound)
from bench.stats import CRITICAL_VALUES, ENDPOINTS, NOMINAL_CRITICAL_VALUE, decide

TASKS = ("T1", "T2", "T3", "T4")
MARGIN, TOLERANCE = 0.05, 0.1875


def invented_attempts() -> list[Attempt]:
    """Four tasks: always passes, mostly passes, half passes, never passes; costs differ between tasks."""
    rng = random.Random(3)
    rates = {"T1": 1.0, "T2": 0.8, "T3": 0.5, "T4": 0.0}
    return [Attempt(task, rng.lognormvariate(math.log(0.01 * (index + 1)), 0.3), rng.random() < rates[task])
            for index, task in enumerate(TASKS) for _ in range(30)]


def test_attempt_records_leave_unknown_values_out_and_count_them() -> None:
    attempts, unknown = read_attempts([{"task": "T1", "cost": 0.01, "success": True}, {"task": "T1", "cost": None, "success": True},
                                       {"task": "T2", "cost": 0.02, "success": None}, {"task": "T2", "cost": 0, "success": False}])
    assert attempts == [Attempt("T1", 0.01, True), Attempt("T2", 0.0, False)] and unknown == 2
    # The rule's own checks refuse a malformed record: it is not simulated.
    for bad in ({"task": 1, "cost": 0.1, "success": True}, {"task": "T1", "cost": -1, "success": True},
                {"task": "T1", "cost": math.nan, "success": True}, {"task": "T1", "cost": 0.1, "success": "pass"},
                {"task": "T1", "cost": 0.1, "success": 1}, {"task": "T1", "cost": True, "success": True},
                {"task": "T1", "cost": "0.1", "success": True}, {"cost": 0.1, "success": True}):
        with pytest.raises(ValueError):
            read_attempts([bad])


def test_the_upper_bound_is_the_exact_binomial_bound() -> None:
    assert upper_bound(0, 1000) == pytest.approx(1 - 0.05 ** (1 / 1000), abs=1e-9)
    for successes, trials in [(1, 1000), (5, 2000), (40, 20000), (300, 1000)]:
        bound = upper_bound(successes, trials)
        assert binomial_cdf(successes, trials, bound) == pytest.approx(0.05, abs=1e-6)
        assert bound > successes / trials
        assert upper_bound(successes, trials, 0.99) > bound
    assert upper_bound(7, 7) == 1.0
    assert upper_bound(5, 1000) < upper_bound(6, 1000)
    assert upper_bound(5, 900) > upper_bound(5, 1000)
    for arguments in ((-1, 10), (11, 10), (1, 0)):
        with pytest.raises(ValueError):
            upper_bound(*arguments)
    with pytest.raises(ValueError):
        upper_bound(1, 10, 1.0)
    assert binomial_cdf(3, 10, 0.0) == 1.0 and binomial_cdf(3, 10, 1.0) == 0.0 and binomial_cdf(10, 10, 1.0) == 1.0


def uniform(value: float) -> dict:
    return dict.fromkeys(ENDPOINTS, value)


def test_a_ceiling_equal_to_the_critical_value_does_not_pass() -> None:
    assert exceed_count([1.0, 2.0, 3.0, 3.0, 4.0], 3.0) == 1
    assert exceed_count([1.0, 2.0, 3.0, 3.0, 4.0], 2.9999) == 3
    assert exceed_count([-math.inf, -math.inf], -1e9) == 0
    assert nominated(Ceilings(5.0, 5.0, 3.0, 3.0), "resource", uniform(2.99)) and not nominated(Ceilings(5.0, 5.0, 3.0, 3.0), "resource", uniform(3.0))
    assert not nominated(Ceilings(5.0, 1.0, 5.0, 5.0), "correctness", uniform(2.0)) and nominated(Ceilings(5.0, 1.0, 5.0, 5.0), "resource", uniform(2.0))


def test_each_requirement_of_a_route_passes_at_its_own_critical_value() -> None:
    ceilings = Ceilings(resource_success=2.8, correctness_success=2.8, cost=3.1, cost_tolerance=3.1)
    values = {"resource_success": 2.7, "cost": 3.0, "correctness_success": 3.0, "cost_tolerance": 3.0}
    assert nominated(ceilings, "resource", values)  # resource success clears 2.7, cost clears 3.0
    assert not nominated(ceilings, "correctness", values)  # correctness success 2.8 does not clear 3.0
    assert not nominated(ceilings, "resource", {**values, "resource_success": 2.8})
    assert not nominated(ceilings, "resource", {**values, "cost": 3.1})
    assert nominated(ceilings, "correctness", {**values, "correctness_success": 2.79})


def test_selection_takes_the_smallest_grid_value_that_clears_every_cell() -> None:
    quiet = [0.0] * 20000
    noisy = [0.0] * 19990 + [2.9, 2.95, 3.0, 3.05, 3.1, 3.15, 3.2, 3.3, 3.4, 3.5]
    chosen = select_critical_value({"quiet": ("resource", quiet), "noisy": ("resource", noisy)}, target=0.0005)
    assert chosen is not None and 3.1 <= chosen <= 3.2
    assert upper_bound(exceed_count(sorted(noisy), chosen), 20000) <= 0.0005
    assert upper_bound(exceed_count(sorted(noisy), round(chosen - 0.01, 10)), 20000) > 0.0005 or chosen == NOMINAL_CRITICAL_VALUE
    assert select_critical_value({"quiet": ("resource", quiet)}, target=0.001) >= NOMINAL_CRITICAL_VALUE
    assert select_critical_value({"noisy": ("resource", [100.0] * 20000)}, target=0.001) is None


def test_selection_never_goes_below_the_floor_and_follows_the_grid() -> None:
    chosen = select_critical_value({"quiet": ("resource", [-math.inf] * 5000)}, target=0.01)
    assert chosen == pytest.approx(2.58) and chosen >= NOMINAL_CRITICAL_VALUE
    assert select_critical_value({"quiet": ("resource", [-math.inf] * 5000)}, target=0.01, floor=3.0, step=0.5) == 3.0


ROUTE_OF_LABEL = {"resource success boundary": "resource", "resource cost boundary": "resource",
                  "correctness success boundary": "correctness", "correctness cost boundary": "correctness"}
FAR = -math.inf


def null_cells_with(**replaced: list) -> dict:
    """The 16 null cells as selection reads them, each quiet (no study ever passes) unless its label is replaced;
    a replaced label is given as the label with underscores."""
    quiet = [Ceilings(FAR, FAR, FAR, FAR)] * 5000
    found = {}
    for label, route in ROUTE_OF_LABEL.items():
        for scenario in calibration.SCENARIOS:
            found[f"{label} / {scenario}"] = (label, route, replaced.get(label.replace(" ", "_"), quiet))
    return found


def test_the_resource_success_endpoint_is_selected_on_its_own_cells_and_the_rest_share_one_value() -> None:
    # Ten of 5000 studies pass the resource-success requirement up to 2.7 and the cost requirements up to 3.1.
    own = [Ceilings(2.7 if n < 10 else FAR, 10.0, 10.0, 10.0) for n in range(5000)]
    costly = [Ceilings(10.0, 10.0, 3.1 if n < 10 else FAR, 3.1 if n < 10 else FAR) for n in range(5000)]
    values = select_critical_values(null_cells_with(resource_success_boundary=own, resource_cost_boundary=costly,
                                                    correctness_cost_boundary=costly), target=0.001)
    assert values == {"resource_success": 2.7, "cost": 3.1, "correctness_success": 3.1, "cost_tolerance": 3.1}
    assert select_critical_values(null_cells_with(), target=0.001) == dict.fromkeys(ENDPOINTS, 2.58)  # the grid point above the floor
    # A cell nothing can quiet leaves no value at all, never a lower one for the endpoints that did select.
    assert select_critical_values(null_cells_with(resource_success_boundary=[Ceilings(100.0, FAR, FAR, FAR)] * 5000),
                                  target=0.001) is None  # its own selection fails; the shared one would have held
    assert select_critical_values(null_cells_with(correctness_cost_boundary=[Ceilings(100.0, 100.0, 100.0, 100.0)] * 5000),
                                  target=0.001) is None  # the shared selection fails


def test_a_seed_is_reproducible_and_depends_on_every_part() -> None:
    assert seed_of("a", 1, "b") == seed_of("a", 1, "b")
    assert len({seed_of("a", 1, "b"), seed_of("a", 2, "b"), seed_of("b", 1, "b"), seed_of("a", 1, "c")}) == 4


@pytest.mark.parametrize("scenario", calibration.SCENARIOS)
def test_the_candidate_effect_is_exact_on_the_equal_task_means(scenario: str) -> None:
    world = build_world(scenario, invented_attempts(), TASKS)
    headroom = statistics.mean(1 - model.success_probability for model in world.models.values())
    mean_success = statistics.mean(model.success_probability for model in world.models.values())
    for difference, ratio in [(0.0, 1.0), (-0.05, 0.5), (0.8 * headroom, 1.1875), (-0.1, 0.7), (0.5 * headroom, 1.0)]:
        plan = plan_candidate(world, Cell(scenario, difference, ratio), random.Random(1))
        candidate = statistics.mean(plan.success_probability.values())
        assert candidate - mean_success == pytest.approx(difference, abs=1e-12)
        assert all(0.0 <= value <= 1.0 for value in plan.success_probability.values())
        baseline_cost = statistics.mean(model.mean_cost(model.success_probability) for model in world.models.values())
        candidate_cost = statistics.mean(plan.cost_scale[task] * model.mean_cost(plan.success_probability[task])
                                         for task, model in world.models.items())
        assert candidate_cost / baseline_cost == pytest.approx(ratio, rel=1e-12)


def test_a_success_gain_the_headroom_cannot_give_is_refused_not_clipped() -> None:
    world = build_world("empirical_aa", invented_attempts(), TASKS)
    headroom = statistics.mean(1 - model.success_probability for model in world.models.values())
    with pytest.raises(ValueError, match="headroom"):
        plan_candidate(world, Cell("empirical_aa", headroom * 1.01, 1.0), random.Random(1))
    with pytest.raises(ValueError, match="headroom"):
        plan_candidate(world, Cell("empirical_aa", -0.9, 1.0), random.Random(1))


def test_scenarios_differ_where_they_claim_to() -> None:
    attempts = invented_attempts()
    empirical = build_world("empirical_aa", attempts, TASKS)
    cheap = build_world("cheap_failures", attempts, TASKS)
    shocks = build_world("shared_run_shocks", attempts, TASKS)
    smoothed = build_world("smoothed_aa", attempts, TASKS)
    assert empirical.models["T3"].success_probability == statistics.mean(a.success for a in attempts if a.task == "T3")
    assert cheap.models["T3"].failure_cost.mean == pytest.approx(0.3 * empirical.models["T3"].failure_cost.mean)
    assert cheap.models["T3"].success_cost.mean == empirical.models["T3"].success_cost.mean
    assert (shocks.pair_sigma, shocks.block_sigma, shocks.task_effect_sigma) == (
        calibration.PAIR_SHOCK_SIGMA, calibration.BLOCK_SHOCK_SIGMA, calibration.TASK_EFFECT_SIGMA)
    assert (empirical.pair_sigma, empirical.block_sigma, smoothed.pair_sigma) == (0.0, 0.0, 0.0)
    wins, total = sum(a.success for a in attempts if a.task == "T4"), sum(a.task == "T4" for a in attempts)
    assert smoothed.models["T4"].success_probability == (wins + 1) / (total + 2) > 0
    assert smoothed.models["T1"].success_probability < 1
    with pytest.raises(ValueError, match="scenario"):
        build_world("neither", attempts, TASKS)
    with pytest.raises(ValueError, match="no recorded attempt"):
        build_world("empirical_aa", attempts, (*TASKS, "T9"))


def test_a_simulated_study_has_every_pair_of_every_task_and_is_reproducible() -> None:
    world = build_world("shared_run_shocks", invented_attempts(), TASKS)
    plan = plan_candidate(world, Cell("shared_run_shocks", 0.0, 1.0), random.Random(1))
    first = draw_study(world, plan, random.Random(9), 6)
    again = draw_study(world, plan, random.Random(9), 6)
    other = draw_study(world, plan, random.Random(10), 6)
    assert list(first) == list(TASKS) and all(len(pairs) == 6 for pairs in first.values())
    assert [pair.baseline.repetition for pair in first["T1"]] == list(range(6))
    assert first == again and first != other
    assert all(pair.baseline.cost >= 0 and pair.candidate.cost >= 0 for pairs in first.values() for pair in pairs)


def test_both_arms_of_a_pair_share_the_pair_shock() -> None:
    attempts = [Attempt(task, 0.01, True) for task in TASKS for _ in range(5)]
    world = build_world("shared_run_shocks", attempts, TASKS)
    plan = plan_candidate(world, Cell("shared_run_shocks", 0.0, 1.0), random.Random(1))
    study = draw_study(world, plan, random.Random(2), 4)
    for pairs in study.values():
        for pair in pairs:  # constant underlying cost, so any difference between arms comes only from the task effect
            assert pair.candidate.cost / pair.baseline.cost == pytest.approx(plan.cost_scale[pair.baseline.task])
    assert len({pair.baseline.cost for pairs in study.values() for pair in pairs}) > 4


def test_the_ceilings_agree_with_the_rule_at_every_critical_value() -> None:
    rng = random.Random(8)
    world = build_world("empirical_aa", invented_attempts(), TASKS)
    for index in range(40):
        plan = plan_candidate(world, Cell("empirical_aa", rng.uniform(-0.05, 0.1), rng.choice([0.4, 0.8, 1.0, 1.1875, 1.4])),
                              random.Random(index))
        study = draw_study(world, plan, random.Random(index), 6)
        ceilings = study_ceilings(study, margin=MARGIN, tolerance=TOLERANCE)
        for route, (first, second) in calibration.ROUTE_ENDPOINTS.items():
            def around(endpoint: str) -> list[float]:
                ceiling = getattr(ceilings, endpoint)
                candidates = [NOMINAL_CRITICAL_VALUE, 2.64, 3.04, 4.0, 6.0]
                if math.isfinite(ceiling):
                    candidates += [ceiling - 0.01, ceiling + 0.01, ceiling - 1e-6]
                return [c for c in candidates if c >= NOMINAL_CRITICAL_VALUE]
            for one in around(first):
                for other in around(second):  # each requirement of the route at its own value, the rest at the shared one
                    values = {**CRITICAL_VALUES, first: one, second: other}
                    label = decide(study, route=route, margin=MARGIN, tolerance=TOLERANCE, critical_values=values).label
                    assert (label == "nominated") == nominated(ceilings, route, values), (index, route, values, ceilings)


def test_a_study_with_no_cost_spread_has_no_ceiling() -> None:
    attempts = [Attempt(task, 0.01, True) for task in TASKS for _ in range(5)]
    world = build_world("empirical_aa", attempts, TASKS)
    plan = plan_candidate(world, Cell("empirical_aa", 0.0, 1.0), random.Random(1))
    ceilings = study_ceilings(draw_study(world, plan, random.Random(2), 4), margin=MARGIN, tolerance=TOLERANCE)
    assert ceilings == Ceilings(-math.inf, -math.inf, -math.inf, -math.inf)
    assert not nominated(ceilings, "resource", uniform(NOMINAL_CRITICAL_VALUE))


def test_a_cell_run_is_reproducible_and_changes_with_its_seed() -> None:
    cell = Cell("empirical_aa", 0.0, 1.0)
    options = {"repetitions": 4, "margin": MARGIN, "tolerance": TOLERANCE}
    first = run_cell(invented_attempts(), TASKS, cell, draws=6, seed=1, **options)
    assert first == run_cell(invented_attempts(), TASKS, cell, draws=6, seed=1, **options)
    assert first != run_cell(invented_attempts(), TASKS, cell, draws=6, seed=2, **options)
    assert len(first) == 6 and all(isinstance(row, Ceilings) for row in first)


def test_the_cells_cover_both_routes_and_both_endpoints_for_every_scenario() -> None:
    cells = calibration.null_cells(0.17, margin=MARGIN, tolerance=TOLERANCE)
    assert len(cells) == 16 and {cell.scenario for _, _, cell in cells} == set(calibration.SCENARIOS)
    for scenario in calibration.SCENARIOS:
        mine = {label: (route, cell) for label, route, cell in cells if cell.scenario == scenario}
        assert set(mine) == {"resource success boundary", "resource cost boundary", "correctness success boundary",
                             "correctness cost boundary"}
        assert mine["resource success boundary"][1].success_difference == -MARGIN
        assert mine["resource cost boundary"][1].cost_ratio == 1.0
        assert mine["correctness success boundary"][1].success_difference == 0.0
        assert mine["correctness cost boundary"][1].cost_ratio == 1 + TOLERANCE
        for label in ("resource success boundary", "correctness success boundary"):
            assert mine[label][1].cost_ratio < 1  # the other endpoint is strongly favourable
        for label in ("resource cost boundary", "correctness cost boundary"):
            assert mine[label][1].success_difference > 0.1
    powers = calibration.power_cells(0.17, task_count=24)
    assert len(powers) == 28
    assert {cell.cost_ratio for label, cell in powers if label.startswith("cost cut")} == {0.9, 0.8, 0.7}
    assert max(cell.success_difference for _, cell in powers) <= 0.99 * 0.17 + 1e-12
    assert {round(cell.success_difference, 6) for label, cell in powers if "1 task" in label} == {round(1 / 24, 6)}
    assert not any("limited" in label for label, _ in powers)
    narrow = calibration.power_cells(0.1, task_count=24)
    assert [label for label, cell in narrow if cell.scenario == "empirical_aa" and "fix" in label] == [
        "correctness fix of 1 task(s)", "correctness fix of 2 task(s)",
        "correctness fix of 3 task(s) limited by headroom", "correctness fix of 4 task(s) limited by headroom"]


def test_calibration_reports_its_selection_validation_and_power(tmp_path: Path) -> None:
    attempts = invented_attempts()
    options = {"margin": MARGIN, "tolerance": TOLERANCE, "repetitions": 4, "calibration_draws": 40, "validation_draws": 40,
               "target": 0.5, "seed": 3}
    report = calibrate(attempts, TASKS, **options)
    selected = report["selected_critical_values"]
    assert set(selected) == set(ENDPOINTS) and all(value >= NOMINAL_CRITICAL_VALUE for value in selected.values())
    assert report["evaluated_critical_values"] == selected
    assert len(report["null_cells"]) == 16 and len(report["joint_cells"]) == 8 and len(report["power"]) == 28
    for cell in (*report["null_cells"], *report["joint_cells"]):
        assert cell["draws"] == 40 and 0 <= cell["nominations"] <= 40
        assert cell["within_screening_level"] == (cell["upper_bound"] <= calibration.SCREENING_LEVEL)
    for cell in report["null_cells"]:  # the endpoint on its boundary, alone, is no rarer a pass than the route's joint pass
        assert cell["endpoint"] == calibration.BOUNDARY_ENDPOINT[cell["cell"]] and cell["endpoint_alone_nominations"] >= cell["nominations"]
    assert {cell["cell"] for cell in report["joint_cells"]} == {"resource both boundaries", "correctness both boundaries"}
    assert report["all_within_screening_level"] == all(cell["within_screening_level"] for cell in (*report["null_cells"], *report["joint_cells"]))
    assert json.loads(json.dumps(report, allow_nan=False, sort_keys=True)) == report
    assert calibrate(attempts, TASKS, **options) == report
    assert set(report["power"][0]) >= {*ENDPOINTS, "resource_joint", "correctness_joint"}
    assert report["rule_sha256"] == stats.RULE_SHA256
    assert report["parameters"] == {"seed": 3, "calibration_draws": 40, "validation_draws": 40, "repetitions": 4,
                                    "resource_margin": MARGIN, "tolerance": TOLERANCE,
                                    "scenarios": list(calibration.SCENARIOS), "tasks": list(TASKS)}
    # a target no cell can meet leaves the values unselected and the check failed, never a quietly lowered rule
    failed = calibrate(attempts, TASKS, **{**options, "target": 0.0, "calibration_draws": 20})
    assert failed["selected_critical_values"] is None and failed["all_within_screening_level"] is False
    assert failed["evaluated_critical_values"] == dict.fromkeys(ENDPOINTS, NOMINAL_CRITICAL_VALUE)


def test_a_cell_with_both_endpoints_on_their_boundaries_sits_on_each_boundary_exactly() -> None:
    cells = calibration.joint_cells(margin=0.1, tolerance=TOLERANCE)
    assert len(cells) == 8 and {cell.scenario for _, _, cell in cells} == set(calibration.SCENARIOS)
    for label, route, cell in cells:
        assert (route, label) in (("resource", "resource both boundaries"), ("correctness", "correctness both boundaries"))
        assert (cell.success_difference, cell.cost_ratio) == ((-0.1, 1.0) if route == "resource" else (0.0, 1 + TOLERANCE))


def test_worker_processes_return_what_one_process_computes() -> None:
    options = {"margin": MARGIN, "tolerance": TOLERANCE, "repetitions": 4, "calibration_draws": 12, "validation_draws": 12,
               "target": 0.5, "seed": 5}
    assert calibrate(invented_attempts(), TASKS, workers=2, **options) == calibrate(invented_attempts(), TASKS, **options)


def power_row(scenario: str, cell: str, joint: float, cost: float = 1.0) -> dict:
    return {"scenario": scenario, "cell": cell, "resource_joint": joint, "cost": cost}


def test_the_joint_power_review_flags_a_resource_route_below_eighty_percent() -> None:
    other = power_row("empirical_aa", "cost cut 10%", 0.0)
    clear = [power_row(name, "cost cut 20%", 0.9, 0.99) for name in calibration.SCENARIOS]
    review = calibration.joint_power_review([other, *clear])
    assert review["hold_for_review"] is False and review["worlds_below_threshold"] == [] and review["minimum_resource_route_joint_power"] == 0.9
    assert review["true_cost_cut"] == 0.2 and review["threshold"] == 0.8 and set(review["resource_route_joint_power"]) == set(calibration.SCENARIOS)
    weak = [*clear[:3], power_row("shared_run_shocks", "cost cut 20%", 0.79, 0.99)]
    review = calibration.joint_power_review(weak)
    assert review["hold_for_review"] is True and review["worlds_below_threshold"] == ["shared_run_shocks"]
    assert review["minimum_resource_route_joint_power"] == 0.79
    assert calibration.joint_power_review([power_row("empirical_aa", "cost cut 20%", 0.8)])["hold_for_review"] is False
    with pytest.raises(ValueError, match="review cost cut"):
        calibration.joint_power_review([other])


def test_no_selected_value_is_never_reported_as_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even if every null cell looked clean at the nominal value, no selection means the rule was not calibrated."""
    monkeypatch.setattr(calibration, "select_critical_values", lambda *args, **kwargs: None)
    monkeypatch.setattr(calibration, "evaluate", lambda *args, **kwargs: {"draws": 1, "nominations": 0, "rate": 0.0, "upper_bound": 0.0})
    report = calibrate(invented_attempts(), TASKS, margin=MARGIN, tolerance=TOLERANCE, repetitions=4, calibration_draws=5,
                       validation_draws=5, target=0.004, seed=1)
    assert all(cell["within_screening_level"] for cell in report["null_cells"])
    assert report["selected_critical_values"] is None and report["all_within_screening_level"] is False


def test_the_command_line_reads_records_by_argument(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    records = tmp_path / "records.json"
    text = canonical_json([{"task": a.task, "cost": a.cost, "success": a.success} for a in invented_attempts()] +
                          [{"task": "T1", "cost": None, "success": True}])
    records.write_text(text)
    status = calibration.main([str(records), "--tasks", *TASKS, "--repetitions", "4", "--calibration-draws", "20",
                               "--validation-draws", "20", "--target", "0.5"])
    report = json.loads(capsys.readouterr().out)
    assert status in (0, 1) and report["attempts"] == 120 and report["unknown_attempts_left_out"] == 1
    assert status == (0 if report["all_within_screening_level"] else 1)
    assert report["records_sha256"] == hashlib.sha256(text.encode()).hexdigest()


def test_the_defaults_are_the_policy_and_the_recorded_calibration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(calibration, "calibrate", lambda attempts, tasks, **options: seen.update(tasks=tasks, **options) or {
        "all_within_screening_level": True})
    records = tmp_path / "records.json"
    records.write_text(canonical_json([{"task": "T1", "cost": 0.01, "success": True}]))
    calibration.main([str(records)])
    assert seen["tasks"] == list(CORE_TASK_IDS)
    assert (seen["margin"], seen["tolerance"], seen["repetitions"]) == (
        research.POLICY["success_margin_points"]["resource"] / 100,
        research.POLICY["cost_tolerance"][0] / research.POLICY["cost_tolerance"][1], research.POLICY["repetitions"])
    recorded = json.loads(SUMMARY.read_text())["parameters"]
    assert (seen["seed"], seen["calibration_draws"], seen["validation_draws"], seen["repetitions"], seen["margin"], seen["tolerance"]) == (
        recorded["seed"], recorded["calibration_draws"], recorded["validation_draws"], recorded["repetitions"],
        recorded["resource_margin"], recorded["tolerance"])
    assert seen["target"] == json.loads(SUMMARY.read_text())["selection_target"]


# The calibration evidence the critical value rests on, committed beside the rule.
SUMMARY = Path(stats.__file__).parent / "calibration/decision-rule.json"


def test_the_critical_values_are_the_ones_the_committed_calibration_selected_and_checked() -> None:
    summary = json.loads(SUMMARY.read_text())
    assert summary["selected_critical_values"] == summary["evaluated_critical_values"] == dict(stats.CRITICAL_VALUES)
    assert summary["rule_sha256"] == stats.RULE_SHA256, "the decision code or the values changed: rerun the calibration"
    assert summary["all_within_screening_level"] is True and summary["screening_level"] == stats.SCREENING_LEVEL
    assert summary["nominal_critical_value"] == stats.NOMINAL_CRITICAL_VALUE
    assert min(stats.CRITICAL_VALUES.values()) >= stats.NOMINAL_CRITICAL_VALUE
    parameters = summary["parameters"]
    assert parameters["scenarios"] == list(calibration.SCENARIOS) and parameters["tasks"] == list(CORE_TASK_IDS)
    assert (parameters["calibration_draws"], parameters["validation_draws"], parameters["seed"]) == (
        calibration.CALIBRATION_DRAWS, calibration.VALIDATION_DRAWS, calibration.SEED)
    assert parameters["resource_margin"] == research.POLICY["success_margin_points"]["resource"] / 100
    assert parameters["repetitions"] == research.POLICY["repetitions"]
    assert summary["selection_target"] == calibration.SELECTION_TARGET
    assert len(summary["records_sha256"]) == 64 and summary["attempts"] > 0
    cells = summary["null_cells"]
    assert len(cells) == 16 and {cell["scenario"] for cell in cells} == set(calibration.SCENARIOS)
    assert len(summary["joint_cells"]) == 8
    for cell in (*cells, *summary["joint_cells"]):  # the bound is recomputed from the counts, not read back as a claim
        assert cell["draws"] == parameters["validation_draws"]
        assert cell["upper_bound"] == pytest.approx(upper_bound(cell["nominations"], cell["draws"]), abs=1e-12)
        assert cell["upper_bound"] <= stats.SCREENING_LEVEL and cell["within_screening_level"] is True
    assert len(summary["power"]) == 28
    assert summary["review"] == calibration.joint_power_review(summary["power"])
