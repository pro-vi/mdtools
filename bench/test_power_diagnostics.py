"""The power diagnostics on invented attempts: exact effects, the expected effect after the cap, separate endpoint and joint power."""
from __future__ import annotations

import json
import math
from fractions import Fraction
from pathlib import Path
import random
import statistics

import pytest

from bench import power_diagnostics as diagnostics_tool
from bench import research, stats
from bench.manifest import canonical_json, sha256_text
from bench.power_diagnostics import (Attempt, Cell, build_world, diagnose, draw_study, expected_effects, joint_power_review,
                                     plan_candidate, power, power_cells, read_attempts, run_cell, seed_of, study_passes,
                                     wilson_interval)

TASKS = ("T1", "T2", "T3", "T4")
MARGINS = {"resource": Fraction(1, 10), "correctness": Fraction(1, 20)}
TOLERANCE = Fraction(3, 16)
SUPPORT = stats.CostSupport(stats.CAPPED_DEVELOPMENT_UTILITY, Fraction(1, 10), stats.APPROVED_BOUNDED_METRIC)


def invented_attempts() -> list[Attempt]:
    """Four tasks: always passes, mostly passes, half passes, never passes; costs differ between tasks."""
    rng = random.Random(3)
    rates = {"T1": 1.0, "T2": 0.8, "T3": 0.5, "T4": 0.0}
    return [Attempt(task, rng.lognormvariate(math.log(0.01 * (index + 1)), 0.3), rng.random() < rates[task])
            for index, task in enumerate(TASKS) for _ in range(30)]


def costly_attempts() -> list[Attempt]:
    """Costs well above the cap of ten cents in half the attempts, so that the cap changes the effect a cell tests."""
    rng = random.Random(4)
    return [Attempt(task, rng.choice([0.03, 0.06, 0.2, 0.4]), rng.random() < (0.9, 0.7, 0.5, 0.3)[index])
            for index, task in enumerate(TASKS) for _ in range(40)]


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


def test_a_seed_is_reproducible_and_depends_on_every_part() -> None:
    assert seed_of("a", 1, "b") == seed_of("a", 1, "b")
    assert len({seed_of("a", 1, "b"), seed_of("a", 2, "b"), seed_of("b", 1, "b"), seed_of("a", 1, "c")}) == 4


def test_the_wilson_interval_is_the_score_interval_and_rejects_bad_counts() -> None:
    low, high = wilson_interval(0, 1000)
    assert low == 0.0 and high == pytest.approx(0.0038, abs=1e-4)
    low, high = wilson_interval(500, 1000)
    assert (low, high) == pytest.approx((0.4691, 0.5309), abs=1e-4) and low < 0.5 < high
    low, high = wilson_interval(1000, 1000)
    assert high == 1.0 and low == pytest.approx(0.9962, abs=1e-4)
    for arguments in ((-1, 10), (11, 10), (1, 0)):
        with pytest.raises(ValueError):
            wilson_interval(*arguments)
    row = power(30, 1200)
    assert row["power"] == 0.025 and row["passed"] == 30 and row["draws"] == 1200
    assert row["monte_carlo_standard_error"] == pytest.approx(math.sqrt(0.025 * 0.975 / 1200))
    assert row["wilson_95"] == wilson_interval(30, 1200)


@pytest.mark.parametrize("scenario", diagnostics_tool.SCENARIOS)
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
        diagnostics_tool.PAIR_SHOCK_SIGMA, diagnostics_tool.BLOCK_SHOCK_SIGMA, diagnostics_tool.TASK_EFFECT_SIGMA)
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


def capped_mean(costs: list[float], scale: float, cap: float) -> float:
    return statistics.mean(min(cost * scale, cap) for cost in costs)


def test_the_expected_effect_after_the_cap_is_exact_in_a_world_without_shocks() -> None:
    attempts = costly_attempts()
    world = build_world("empirical_aa", attempts, TASKS)
    cell = Cell("empirical_aa", 0.05, 0.8)
    plan = plan_candidate(world, cell, random.Random(1))
    expected = expected_effects(world, plan, cell, 0.1)
    baseline, candidate, exceed = [], [], []
    for task in TASKS:  # an independent computation from the recorded costs, attempt by attempt
        rows = [a for a in attempts if a.task == task]
        wins, losses = [a.cost for a in rows if a.success], [a.cost for a in rows if not a.success]
        p, q, scale = world.models[task].success_probability, plan.success_probability[task], plan.cost_scale[task]
        baseline.append(p * capped_mean(wins, 1.0, 0.1) + (1 - p) * capped_mean(losses, 1.0, 0.1))
        candidate.append(q * capped_mean(wins, scale, 0.1) + (1 - q) * capped_mean(losses, scale, 0.1))
        exceed += [p * statistics.mean(c > 0.1 for c in wins) + (1 - p) * statistics.mean(c > 0.1 for c in losses),
                   q * statistics.mean(c * scale > 0.1 for c in wins) + (1 - q) * statistics.mean(c * scale > 0.1 for c in losses)]
    assert expected["baseline_capped_mean_usd"] == pytest.approx(statistics.mean(baseline), rel=1e-12)
    assert expected["candidate_capped_mean_usd"] == pytest.approx(statistics.mean(candidate), rel=1e-12)
    assert expected["capped_cost_cut"] == pytest.approx(1 - statistics.mean(candidate) / statistics.mean(baseline), rel=1e-12)
    assert expected["cap_exceedance_probability"] == pytest.approx(statistics.mean(exceed), rel=1e-12)
    assert expected["success_difference_points"] == pytest.approx(5.0, abs=1e-9)
    assert expected["nominal_raw_cost_cut"] == 0.2 and 0 < expected["capped_cost_cut"] < 0.2  # the cap shrinks the tested cut


def test_a_cap_that_never_bites_leaves_the_tested_cut_at_the_nominal_one() -> None:
    world = build_world("empirical_aa", invented_attempts(), TASKS)
    cell = Cell("empirical_aa", 0.0, 0.7)
    expected = expected_effects(world, plan_candidate(world, cell, random.Random(1)), cell, 10.0)
    assert expected["capped_cost_cut"] == pytest.approx(0.3, rel=1e-12) and expected["cap_exceedance_probability"] == 0.0
    tight = expected_effects(world, plan_candidate(world, cell, random.Random(1)), cell, 0.0001)
    assert tight["capped_cost_cut"] == pytest.approx(0.0, abs=1e-12) and tight["cap_exceedance_probability"] > 0.99  # everything is capped


def test_a_cost_exactly_at_the_cap_does_not_exceed_it() -> None:
    capped = diagnostics_tool._capped_moments
    assert capped(diagnostics_tool.Empirical([0.1]), 1.0, 0.0, 0.1) == (0.1, 0.0)
    assert capped(diagnostics_tool.Empirical([0.05]), 2.0, 0.0, 0.1) == (0.1, 0.0)  # scaled onto the cap
    assert capped(diagnostics_tool.Scaled(diagnostics_tool.Empirical([0.2]), 0.5), 1.0, 0.0, 0.1) == (0.1, 0.0)
    assert capped(diagnostics_tool.Empirical([0.1 + 1e-12]), 1.0, 0.0, 0.1) == (0.1, 1.0)  # just above it does
    assert capped(diagnostics_tool.Empirical([0.1 - 1e-12]), 1.0, 0.0, 0.1) == (0.1 - 1e-12, 0.0)
    # A world whose every attempt costs exactly the cap: nothing exceeds it, as a drawn study confirms.
    world = build_world("empirical_aa", [Attempt(task, 0.1, index % 2 == 0) for task in TASKS for index in range(10)], TASKS)
    cell = Cell("empirical_aa", 0.0, 1.0)
    plan = plan_candidate(world, cell, random.Random(1))
    expected = expected_effects(world, plan, cell, 0.1)
    assert expected["cap_exceedance_probability"] == 0.0 and expected["baseline_capped_mean_usd"] == pytest.approx(0.1, rel=1e-12)
    study = draw_study(world, plan, random.Random(2), 8)
    assert not any(pair.baseline.cost > 0.1 or pair.candidate.cost > 0.1 for pairs in study.values() for pair in pairs)


@pytest.mark.parametrize("scenario", ["smoothed_aa", "cheap_failures", "shared_run_shocks"])
def test_the_expected_effect_matches_a_large_simulation_in_the_worlds_with_shocks_and_log_normal_costs(scenario: str) -> None:
    attempts = costly_attempts()
    world = build_world(scenario, attempts, TASKS)
    cell = Cell(scenario, 0.0, 0.8)
    plan = plan_candidate(world, cell, random.Random(5))
    expected = expected_effects(world, plan, cell, 0.1)
    study = draw_study(world, plan, random.Random(6), 5000)
    pairs = [pair for rows in study.values() for pair in rows]
    baseline = statistics.mean(min(pair.baseline.cost, 0.1) for pair in pairs)
    candidate = statistics.mean(min(pair.candidate.cost, 0.1) for pair in pairs)
    exceeded = statistics.mean([pair.baseline.cost > 0.1 for pair in pairs] + [pair.candidate.cost > 0.1 for pair in pairs])
    assert baseline == pytest.approx(expected["baseline_capped_mean_usd"], rel=0.03)
    assert candidate == pytest.approx(expected["candidate_capped_mean_usd"], rel=0.03)
    assert exceeded == pytest.approx(expected["cap_exceedance_probability"], abs=0.015)
    assert 1 - candidate / baseline == pytest.approx(expected["capped_cost_cut"], abs=0.04) and expected["capped_cost_cut"] < 0.2


def test_the_cells_state_their_true_effects_as_mean_points_and_raw_cost_cuts() -> None:
    cells = power_cells(0.17, task_count=24)
    assert len(cells) == 32
    assert {kind for kind, _, _ in cells} == {"success_gain", "cost_cut"}
    gains = [(label, cell) for kind, label, cell in cells if kind == "success_gain" and cell.scenario == "empirical_aa"]
    assert [round(cell.success_difference * 100, 4) for _, cell in gains] == [4.1667, 8.3333, 12.5, 16.6667]
    assert [label for label, _ in gains] == ["mean success gain 4.1667 points", "mean success gain 8.3333 points",
                                             "mean success gain 12.5000 points", "mean success gain 16.6667 points"]
    cuts = [(label, cell) for kind, label, cell in cells if kind == "cost_cut" and cell.scenario == "empirical_aa"]
    assert [label for label, _ in cuts] == ["nominal raw cost cut 0%", "nominal raw cost cut 10%", "nominal raw cost cut 20%",
                                            "nominal raw cost cut 30%"]
    assert [cell.cost_ratio for _, cell in cuts] == [1.0, 0.9, 0.8, 0.7] and all(cell.success_difference == 0.0 for _, cell in cuts)
    limited = power_cells(0.1, task_count=24)  # a world with only ten points of headroom cannot give 12.5 or 16.7
    labels = [label for kind, label, cell in limited if kind == "success_gain" and cell.scenario == "empirical_aa"]
    assert labels == ["mean success gain 4.1667 points", "mean success gain 8.3333 points",
                      "mean success gain 9.9000 points limited by headroom"]  # 16.7 is limited to the same cell, run once
    assert max(cell.success_difference for kind, _, cell in limited if kind == "success_gain") <= 0.099 + 1e-12


def test_a_study_is_judged_by_the_rule_and_a_route_never_passes_jointly_what_an_endpoint_fails() -> None:
    world = build_world("empirical_aa", invented_attempts(), TASKS)
    plan = plan_candidate(world, Cell("empirical_aa", 0.1, 0.5), random.Random(1))
    rng = random.Random(2)
    for _ in range(30):
        study = draw_study(world, plan, rng, 6)
        passes = study_passes(study, tasks=TASKS, repetitions=6, margins=MARGINS, tolerance=TOLERANCE, support=SUPPORT)
        assert set(passes) == set(diagnostics_tool.ENDPOINTS) | {"resource_joint", "correctness_joint"}
        for route in stats.ROUTES:
            assert passes[f"{route}_joint"] <= (passes[f"{route}_success"] and passes[f"{route}_cost"])
            decision = stats.decide(study, route=route, tasks=TASKS, repetitions=6, margin=MARGINS[route], tolerance=TOLERANCE,
                                    cost_support=SUPPORT)  # the same code path the controller runs
            assert passes[f"{route}_joint"] == (decision.label == "nominated")
            assert passes[f"{route}_success"] == decision.gates["nomination_success"].passes


OPTIONS = {"repetitions": 4, "margins": MARGINS, "tolerance": TOLERANCE, "support": SUPPORT}


def test_a_cell_run_is_reproducible_and_changes_with_its_seed() -> None:
    cell = Cell("empirical_aa", 0.0, 0.5)
    first = run_cell(invented_attempts(), TASKS, cell, draws=8, seed=1, **OPTIONS)
    assert first == run_cell(invented_attempts(), TASKS, cell, draws=8, seed=1, **OPTIONS)
    assert first["draws"] == 8 and set(first["counts"]) == set(diagnostics_tool.ENDPOINTS) | {"resource_joint", "correctness_joint"}
    assert all(0 <= count <= 8 for count in first["counts"].values())
    assert first["expected"]["success_difference_points"] == pytest.approx(0.0, abs=1e-9)
    moderate = Cell("empirical_aa", 0.2, 0.5)  # twelve repetitions of four tasks: powers between none and all
    options = {**OPTIONS, "repetitions": 12}
    base = run_cell(invented_attempts(), TASKS, moderate, draws=30, seed=1, **options)["counts"]
    assert 0 < base["resource_success"] < 30
    assert any(run_cell(invented_attempts(), TASKS, moderate, draws=30, seed=seed, **options)["counts"] != base for seed in (2, 3, 4))


def test_the_report_separates_endpoint_power_from_joint_power_and_states_what_it_is() -> None:
    attempts = invented_attempts()
    report = diagnose(attempts, TASKS, draws=30, seed=3, **OPTIONS)
    assert report["label"] == diagnostics_tool.LABEL and "no claim of validity" in report["label"]
    # four scenarios of two distinct gains (the headroom limits the larger two to one cell) and four cost cuts
    assert report["rule_sha256"] == stats.RULE_SHA256 and len(report["cells"]) == 4 * (2 + 4)
    for cell in report["cells"]:
        assert cell["draws"] == 30 and set(cell["endpoint_power"]) == set(diagnostics_tool.ENDPOINTS)
        assert set(cell["joint_power"]) == set(stats.ROUTES)
        for route in stats.ROUTES:  # a route's joint power cannot exceed either of its endpoints
            joint = cell["joint_power"][route]["passed"]
            assert joint <= min(cell["endpoint_power"][f"{route}_success"]["passed"], cell["endpoint_power"][f"{route}_cost"]["passed"])
        for row in (*cell["endpoint_power"].values(), *cell["joint_power"].values()):
            assert row["power"] == row["passed"] / 30 and row["wilson_95"][0] <= row["power"] <= row["wilson_95"][1]
            assert row["monte_carlo_standard_error"] >= 0
        assert cell["independence_proof_applies"] == (cell["scenario"] != "shared_run_shocks")
        if cell["kind"] == "success_gain":
            assert cell["nominal_raw_cost_cut"] == 0.0 and cell["mean_success_gain_points"] > 0
        else:
            assert cell["mean_success_gain_points"] == 0.0 and cell["expected"]["success_difference_points"] == 0.0
        assert cell["expected"]["nominal_raw_cost_cut"] == cell["nominal_raw_cost_cut"]
    assert json.loads(json.dumps(report, allow_nan=False, sort_keys=True)) == report
    assert diagnose(attempts, TASKS, draws=30, seed=3, **OPTIONS) == report
    assert report["parameters"] == {"seed": 3, "draws_per_cell": 30, "repetitions": 4,
                                    "margins": {"resource": "1/10", "correctness": "1/20"}, "cost_tolerance": "3/16",
                                    "cost_support": SUPPORT.as_dict(), "scenarios": list(diagnostics_tool.SCENARIOS), "tasks": list(TASKS)}
    gains = [cell for cell in report["cells"] if cell["kind"] == "success_gain"]
    assert [round(cell["mean_success_gain_points"], 4) for cell in gains if cell["scenario"] == "empirical_aa"] == [
        round(100 * gain, 4) for gain in dict.fromkeys(min(k / 4, 0.99 * report["headroom"]) for k in diagnostics_tool.GAIN_SHARES)]


def test_worker_processes_return_what_one_process_computes() -> None:
    options = {"draws": 6, "seed": 5, **OPTIONS}
    assert diagnose(invented_attempts(), TASKS, workers=2, **options) == diagnose(invented_attempts(), TASKS, **options)


def power_row(scenario: str, cut: float, joint: float, cost: float = 1.0) -> dict:
    return {"kind": "cost_cut", "scenario": scenario, "nominal_raw_cost_cut": cut, "joint_power": {"resource": {"power": joint}},
            "endpoint_power": {"resource_cost": {"power": cost}}}


def test_the_joint_power_review_flags_a_resource_route_below_eighty_percent() -> None:
    other = power_row("empirical_aa", 0.1, 0.0)
    clear = [power_row(name, 0.2, 0.9, 0.99) for name in diagnostics_tool.SCENARIOS]
    review = joint_power_review([other, *clear])
    assert review["hold_for_review"] is False and review["worlds_below_threshold"] == [] and review["minimum_resource_route_joint_power"] == 0.9
    assert review["nominal_raw_cost_cut"] == 0.2 and review["threshold"] == 0.8
    assert set(review["resource_route_joint_power"]) == set(diagnostics_tool.SCENARIOS)
    weak = [*clear[:3], power_row("shared_run_shocks", 0.2, 0.79, 0.99)]
    review = joint_power_review(weak)
    assert review["hold_for_review"] is True and review["worlds_below_threshold"] == ["shared_run_shocks"]
    assert review["minimum_resource_route_joint_power"] == 0.79 and review["cost_endpoint_power"]["shared_run_shocks"] == 0.99
    assert joint_power_review([power_row("empirical_aa", 0.2, 0.8)])["hold_for_review"] is False
    with pytest.raises(ValueError, match="review cost cut"):
        joint_power_review([other])
    gain = {**power_row("empirical_aa", 0.0, 1.0), "kind": "success_gain"}
    with pytest.raises(ValueError, match="review cost cut"):
        joint_power_review([gain])


def test_the_command_line_reads_records_by_argument(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    records = tmp_path / "records.json"
    text = canonical_json([{"task": a.task, "cost": a.cost, "success": a.success} for a in invented_attempts()] +
                          [{"task": "T1", "cost": None, "success": True}])
    records.write_text(text)
    status = diagnostics_tool.main([str(records), "--tasks", *TASKS, "--repetitions", "4", "--draws", "4", "--resource-margin", "1/20"])
    report = json.loads(capsys.readouterr().out)
    assert status == 0 and report["attempts"] == 120 and report["unknown_attempts_left_out"] == 1
    assert report["records_sha256"] == sha256_text(text)
    assert report["parameters"]["margins"] == {"resource": "1/20", "correctness": "1/20"} and report["label"] == diagnostics_tool.LABEL


def test_the_defaults_are_the_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(diagnostics_tool, "diagnose", lambda attempts, tasks, **options: seen.update(tasks=tasks, **options) or {"cells": []})
    records = tmp_path / "records.json"
    records.write_text(canonical_json([{"task": "T1", "cost": 0.01, "success": True}]))
    diagnostics_tool.main([str(records)])
    assert seen["tasks"] == list(research.POLICY["tasks"])
    assert seen["repetitions"] == research.POLICY["repetitions"] and seen["tolerance"] == Fraction(3, 16)
    assert seen["margins"] == {"resource": Fraction(1, 10), "correctness": Fraction(1, 20)}
    assert seen["support"] == research.policy_cost_support() and seen["support"].cap == Fraction(1, 10)
    with pytest.raises(SystemExit):  # the cap is the approved policy's; a different one would print as approved too
        diagnostics_tool.main([str(records), "--cap", "1/50"])
    assert (seen["draws"], seen["seed"]) == (diagnostics_tool.DRAWS, diagnostics_tool.SEED)
