"""Exact H task-first/trial-second bootstrap compatibility checks and paired-estimation refusals."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import importlib.util
import math
from pathlib import Path
import random
import statistics
import sys
from typing import Sequence

import pytest

from bench import stats
from bench.manifest import canonical_json, sha256_text
from bench.stats import (CRITICAL_VALUES, CorruptPairingError, InsufficientPairsError, Limits, NOMINAL_CRITICAL_VALUE, Observation,
                         Pair, UnknownMeasurementError, classify, decide, diagnostics, equal_task_mean,
                         equal_task_mean_difference, hierarchical_bootstrap_ci, mean_difference_limits,
                         MismatchedTaskSetError, pair_observations, paired_differences, smoothed_discordance, task_outcomes)
from bench.test_agg_util import views
from bench.trial_records import CliCondition, RecordIntegrityError


def test_exact_default_seed_reps_and_deterministic_equal_scores() -> None:
    a = views(passes=(True,))
    b = views(condition="legacy", passes=(True,))
    ci = hierarchical_bootstrap_ci(a, b)
    assert (ci.estimate, ci.low, ci.high, ci.seed, ci.reps) == (0, 0, 0, 1729, 10000)
    assert hierarchical_bootstrap_ci(a, b) == ci


def test_bootstrap_extreme_contrasts_and_semantic_failures() -> None:
    a = views(costs=(0, 0), passes=(True, True))
    b = views(condition="legacy", costs=(0, 0), passes=(False, False))
    ci = hierarchical_bootstrap_ci(a, b)
    assert (ci.estimate, ci.low, ci.high) == (1, 1, 1)
    reverse = hierarchical_bootstrap_ci(b, a)
    assert (reverse.estimate, reverse.low, reverse.high) == (-1, -1, -1)


def test_exact_historical_clustered_sampling_golden() -> None:
    # Independently run H c933520 stats.py with these invented outcomes. H
    # produced these exact percentiles; no historical result was consulted.
    a = views(task="A", costs=(0, 0, 0), passes=(True, True, False)) + views(task="B", costs=(0, 0, 0), passes=(True, False, False))
    b = views(task="A", condition="legacy", costs=(0, 0, 0), passes=(False, True, False)) + views(task="B", condition="legacy", costs=(0, 0, 0), passes=(False, False, False))
    ci = hierarchical_bootstrap_ci(a, b)
    assert (ci.estimate, ci.low, ci.high) == (0.3333333333333333, -0.16666666666666666, 0.8333333333333333)


def test_mismatched_task_repetition_and_experiment_reject() -> None:
    a = views(costs=(0, 0), passes=(True, False))
    b = views(condition="legacy")
    with pytest.raises(MismatchedTaskSetError):
        hierarchical_bootstrap_ci(a, b)
    with pytest.raises(MismatchedTaskSetError):
        hierarchical_bootstrap_ci(a, a + a)
    with pytest.raises(MismatchedTaskSetError):
        hierarchical_bootstrap_ci((), ())
    foreign = replace(b[0], trial=("0" * 64, *b[0].trial[1:]))
    with pytest.raises(MismatchedTaskSetError):
        hierarchical_bootstrap_ci(b, (foreign,))


@pytest.mark.parametrize("reps,seed", [(0, 1729), (True, 1729), (100, True), (100, -1)])
def test_invalid_frozen_statistics_reject(reps: int, seed: int) -> None:
    with pytest.raises(ValueError):
        hierarchical_bootstrap_ci(views(), views(condition="legacy"), reps=reps, seed=seed)


ROLES = (CliCondition.BASELINE.value, CliCondition.CANDIDATE.value)


def role_observations(task: str, repetition: int, *, cost: tuple = (1.0, 1.0), success: tuple = (True, True),
                      experiment: str = "experiment") -> list:
    """Baseline then candidate observation of one pair; cost and success are (baseline, candidate)."""
    return [Observation(experiment, task, repetition, role, cost=cost[n], success=success[n])
            for n, role in enumerate(ROLES)]


def pairs_of(task: str, outcomes: Sequence[dict]) -> list:
    """One pair per outcome, numbering repetitions in order; an outcome gives (baseline, candidate) cost or success."""
    return [Pair(*role_observations(task, n, **outcome)) for n, outcome in enumerate(outcomes)]


def test_pairs_are_keyed_by_experiment_task_and_repetition_independent_of_input_order() -> None:
    observations = [o for task in "AB" for experiment in ("x", "y") for n in range(3)
                    for o in role_observations(task, n, experiment=experiment)]
    expected = pair_observations(observations, ("A", "B"))
    assert [len(expected[task]) for task in "AB"] == [6, 6]
    assert {(p.baseline.experiment, p.baseline.repetition) for p in expected["A"]} == {(e, n) for e in "xy" for n in range(3)}
    shuffled = list(observations)
    random.Random(7).shuffle(shuffled)
    assert pair_observations(shuffled, ("A", "B")) == expected


def test_shuffled_or_mixed_roles_are_refused() -> None:
    base, cand = role_observations("A", 0)
    with pytest.raises(CorruptPairingError, match="swapped or mixed"):
        Pair(cand, base)
    with pytest.raises(CorruptPairingError, match="swapped or mixed"):
        Pair(base, base)
    with pytest.raises(CorruptPairingError, match="differ in experiment, task or repetition"):
        Pair(base, replace(cand, repetition=1))
    with pytest.raises(CorruptPairingError, match="unknown role"):
        Observation("experiment", "A", 0, "control")
    with pytest.raises(CorruptPairingError, match="unknown role"):
        Observation("experiment", "A", 0, "Candidate")


def test_corrupt_pairing_is_a_record_integrity_error() -> None:
    assert issubclass(CorruptPairingError, RecordIntegrityError)
    with pytest.raises(RecordIntegrityError):
        Observation("experiment", "A", 0, "control")


def test_duplicate_pair_is_refused() -> None:
    observations = [o for n in range(3) for o in role_observations("A", n)]
    with pytest.raises(CorruptPairingError, match="duplicate candidate"):
        pair_observations(observations + [observations[1]], ("A",))
    with pytest.raises(CorruptPairingError, match="duplicate baseline"):
        pair_observations(observations + role_observations("A", 2), ("A",))


def test_pair_missing_one_role_is_refused() -> None:
    observations = [o for n in range(3) for o in role_observations("A", n)]
    with pytest.raises(CorruptPairingError, match="missing its candidate"):
        pair_observations(observations[:-1], ("A",))
    with pytest.raises(CorruptPairingError, match="missing its baseline"):
        pair_observations(observations[1:], ("A",))
    with pytest.raises(CorruptPairingError, match="missing its"):
        pair_observations(role_observations("A", 0, experiment="x")[:1] + role_observations("A", 0, experiment="y")[1:], ("A",))


def test_task_without_pairs_is_refused_not_dropped() -> None:
    observations = [o for task in "AB" for o in role_observations(task, 0)]
    with pytest.raises(CorruptPairingError, match=r"tasks without pairs: \['C'\]"):
        pair_observations(observations, ("A", "B", "C"))
    with pytest.raises(CorruptPairingError, match="undeclared task"):
        pair_observations(observations, ("A",))
    with pytest.raises(ValueError, match="distinct ids"):
        pair_observations(observations, ("A", "A"))
    with pytest.raises(ValueError, match="distinct ids"):
        pair_observations(observations, ())
    with pytest.raises(InsufficientPairsError, match="no pair has a known value in both roles"):
        equal_task_mean_difference({"A": pairs_of("A", [{"cost": (1.0, 2.0)}]), "B": []}, "cost")
    with pytest.raises(ValueError, match="every task"):
        equal_task_mean({})
    with pytest.raises(ValueError, match="every task"):
        equal_task_mean({"A": 1.0, "B": float("nan")})


def test_missing_cost_is_unknown_never_zero() -> None:
    task = pairs_of("A", [{"cost": (1.0, 3.0)}, {"cost": (2.0, None)}, {"cost": (1.0, 5.0)}])
    with pytest.raises(UnknownMeasurementError, match="1 of 3 pairs have an unknown cost"):
        paired_differences(task, "cost")
    kept = paired_differences(task, "cost", exclude_unknown=True)
    assert (kept.values, kept.excluded, kept.mean()) == ((2.0, 4.0), 1, 3.0)
    free = pairs_of("A", [{"cost": (0.0, 0.0)}, {"cost": (0.0, 1.0)}])
    known_zero = paired_differences(free, "cost")
    assert (known_zero.values, known_zero.excluded) == ((0.0, 1.0), 0)
    both_missing = pairs_of("A", [{"cost": (None, None)}])
    assert paired_differences(both_missing, "cost", exclude_unknown=True).excluded == 1
    with pytest.raises(InsufficientPairsError, match="no pair has a known value in both roles"):
        paired_differences(both_missing, "cost", exclude_unknown=True).mean()
    with pytest.raises(InsufficientPairsError, match="no pair has a known value in both roles"):
        equal_task_mean_difference({"A": task, "B": both_missing}, "cost", exclude_unknown=True)


def test_unknown_value_and_too_few_known_pairs_are_different_refusals() -> None:
    assert issubclass(UnknownMeasurementError, ValueError) and issubclass(InsufficientPairsError, ValueError)
    assert not issubclass(UnknownMeasurementError, InsufficientPairsError)
    assert not issubclass(InsufficientPairsError, UnknownMeasurementError)
    one_unknown = pairs_of("A", [{"cost": (1.0, 2.0)}, {"cost": (1.0, None)}])
    with pytest.raises(UnknownMeasurementError):
        paired_differences(one_unknown, "cost").mean()
    with pytest.raises(UnknownMeasurementError):
        paired_differences(one_unknown, "cost").variance()
    with pytest.raises(InsufficientPairsError):
        paired_differences(one_unknown, "cost", exclude_unknown=True).variance()
    with pytest.raises(InsufficientPairsError):
        paired_differences([], "cost").mean()
    with pytest.raises(InsufficientPairsError):
        smoothed_discordance([])


def test_equal_task_mean_difference_weights_tasks_not_pairs() -> None:
    by_task = {"A": pairs_of("A", [{"cost": (1.0, 2.0)}] * 4),
               "B": pairs_of("B", [{"cost": (5.0, 2.0)}])}
    assert equal_task_mean_difference(by_task, "cost") == -1.0
    pooled = [d for pairs in by_task.values() for d in paired_differences(pairs, "cost").values]
    assert sum(pooled) / len(pooled) == pytest.approx(0.2)
    wins = {"A": pairs_of("A", [{"success": (False, True)}] * 2),
            "B": pairs_of("B", [{"success": (True, False)}])}
    assert equal_task_mean_difference(wins, "success") == 0.0
    with pytest.raises(ValueError, match="measure"):
        equal_task_mean_difference(wins, "tokens")


def test_within_task_variance_is_the_sample_variance_of_paired_differences() -> None:
    task = pairs_of("A", [{"cost": (1.0, 2.0)}, {"cost": (5.0, 9.0)}, {"cost": (3.0, 3.0)}])
    differences = paired_differences(task, "cost")
    assert differences.values == (1.0, 4.0, 0.0)
    assert differences.variance() == pytest.approx(13 / 3)
    assert differences.mean() == pytest.approx(5 / 3)
    with pytest.raises(InsufficientPairsError, match="two pairs"):
        paired_differences(task[:1], "cost").variance()
    one_known = pairs_of("A", [{"cost": (1.0, 2.0)}, {"cost": (1.0, None)}])
    with pytest.raises(InsufficientPairsError, match="two pairs"):
        paired_differences(one_known, "cost", exclude_unknown=True).variance()


def test_success_variance_is_refused_because_concordant_pairs_give_zero() -> None:
    concordant = pairs_of("A", [{"success": (True, True)}, {"success": (False, False)}, {"success": (True, True)}])
    differences = paired_differences(concordant, "success")
    assert differences.values == (0.0, 0.0, 0.0)
    with pytest.raises(ValueError, match="smoothed_discordance"):
        differences.variance()
    assert differences.mean() == 0.0
    assert smoothed_discordance(concordant) == 1 / 5


def test_baseline_weight_scales_the_baseline_through_the_same_unknown_handling() -> None:
    task = pairs_of("A", [{"cost": (10.0, 12.0)}, {"cost": (20.0, 21.0)}, {"cost": (30.0, None)}])
    weighted = paired_differences(task, "cost", exclude_unknown=True, baseline_weight=1.5)
    assert (weighted.values, weighted.excluded) == ((-3.0, -9.0), 1)
    with pytest.raises(UnknownMeasurementError, match="1 of 3 pairs have an unknown cost"):
        paired_differences(task, "cost", baseline_weight=1.5)
    assert paired_differences(task, "cost", exclude_unknown=True).values == (2.0, 1.0)
    assert paired_differences(task, "cost", exclude_unknown=True, baseline_weight=0).values == (12.0, 21.0)


@pytest.mark.parametrize("weight", [-0.5, float("nan"), float("inf"), True, None, "1.5", Decimal("1.5")])
def test_baseline_weight_must_be_a_finite_nonnegative_number(weight: object) -> None:
    with pytest.raises(RecordIntegrityError, match="baseline weight"):
        paired_differences(pairs_of("A", [{"cost": (10.0, 12.0)}]), "cost", baseline_weight=weight)


def test_smoothed_discordance_is_discordant_plus_one_over_known_pairs_plus_two() -> None:
    steady = pairs_of("A", [{"success": (True, True)}] * 10)
    assert smoothed_discordance(steady) == 1 / 12
    mixed = pairs_of("A", [{"success": success} for success in
                           [(True, True), (False, False), (True, False), (False, True), (True, False)] * 2])
    assert smoothed_discordance(mixed) == (6 + 1) / (10 + 2)
    unknown = mixed + pairs_of("A", [{"success": (True, None)}])
    with pytest.raises(UnknownMeasurementError, match="1 of 11 pairs have an unknown success"):
        smoothed_discordance(unknown)
    assert smoothed_discordance(unknown, exclude_unknown=True) == (6 + 1) / (10 + 2)
    with pytest.raises(InsufficientPairsError, match="no pair has a known value in both roles"):
        smoothed_discordance(pairs_of("A", [{"success": (None, True)}]), exclude_unknown=True)


@pytest.mark.parametrize("fields", [dict(cost=float("nan")), dict(cost=float("inf")), dict(cost=-0.01), dict(cost=True),
                                    dict(cost="0.1"), dict(cost=Decimal("0.1")), dict(cost=10**400),
                                    dict(success=1), dict(success="pass"), dict(repetition=-1),
                                    dict(repetition=True), dict(repetition=1.0),
                                    dict(experiment=""), dict(experiment=1), dict(task=""), dict(task=None)])
def test_observation_refuses_corrupt_values(fields: dict) -> None:
    with pytest.raises(RecordIntegrityError):
        Observation(**{"experiment": "e", "task": "A", "repetition": 0, "role": ROLES[0], **fields})


MARGIN, TOLERANCE = 0.05, 0.1875
SHARED = CRITICAL_VALUES["cost"]  # the value the cost, correctness-success and contrast requirements share


def study(seed: int, *, tasks: int = 6, repetitions: int = 8, success: float = 0.8, candidate_success: float = 0.8,
          cost: float = 0.02, ratio: float = 1.0, spread: float = 0.4) -> dict:
    """Invented complete study: log-normal costs, independent Bernoulli successes, a candidate cost ratio."""
    rng = random.Random(seed)
    by_task = {}
    for task in range(tasks):
        rows = []
        for repetition in range(repetitions):
            base = rng.lognormvariate(math.log(cost), spread)
            changed = ratio * rng.lognormvariate(math.log(cost), spread)
            rows.append(Pair(*role_observations(f"T{task}", repetition, cost=(base, changed),
                                                success=(rng.random() < success, rng.random() < candidate_success))))
        by_task[f"T{task}"] = rows
    return by_task


def stats_variant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str):
    """A copy of stats.py with one edit, imported under another name so its decision code hashes its own source."""
    source = Path(stats.__file__).read_text()
    assert source.count(old) == 1, old
    path = tmp_path / "stats_variant.py"
    path.write_text(source.replace(old, new))
    spec = importlib.util.spec_from_file_location("stats_variant", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "stats_variant", module)
    spec.loader.exec_module(module)
    return module


def test_the_rule_identity_binds_the_decision_source_and_the_critical_value() -> None:
    assert stats.RULE_SHA256 == sha256_text(canonical_json(stats.RULE))
    assert set(stats.RULE) == {"decision_source_sha256", "critical_values"} and stats.RULE["critical_values"] == dict(CRITICAL_VALUES)
    assert stats.RULE["decision_source_sha256"] == stats.source_digest(stats.DECISION_CODE)
    assert {item.__name__ for item in stats.DECISION_CODE} == {
        "pair_observations", "PairedDifferences", "paired_differences", "smoothed_discordance", "equal_task_mean", "Limits",
        "_require_critical_value", "mean_difference_limits", "undefined_uncertainty", "classify", "decide"}
    assert min(CRITICAL_VALUES.values()) >= NOMINAL_CRITICAL_VALUE == pytest.approx(2.5758293035489)
    assert dict(CRITICAL_VALUES) == {"resource_success": 2.64, "cost": 3.04, "correctness_success": 3.04, "cost_tolerance": 3.04}
    assert stats.ENDPOINTS == tuple(CRITICAL_VALUES) and set(stats.ROUTE_ENDPOINTS) == set(stats.ROUTES)
    assert stats.POWER_VALUE == pytest.approx(0.8416212335729)
    assert stats.NOMINAL_CRITICAL_VALUE == statistics.NormalDist().inv_cdf(1 - stats.SCREENING_LEVEL)
    for name in stats.RULE:
        assert sha256_text(canonical_json({**stats.RULE, name: "changed"})) != stats.RULE_SHA256
    assert stats.ROUTES == ("resource", "correctness") and stats.LABELS == ("nominated", "rejected", "inconclusive")


@pytest.mark.parametrize("old,new", [
    ("if success.high < -margin:", "if success.high <= -margin:"),
    ("if route == \"resource\" and resource_success.low > -margin and cost.high < 0:",
     "if route == \"resource\" and resource_success.low > -margin and cost.high <= 0:"),
    ("if route == \"correctness\" and success.low > 0 and contrast.high < 0:", "if route == \"correctness\" and success.low >= 0 and contrast.high < 0:"),
    ("return (sum(value != 0 for value in values) + 1) / (len(values) + 2)", "return (sum(value != 0 for value in values) + 1) / (len(values) + 1)"),
    ("margin = critical_value * standard_error", "margin = critical_value * standard_error * 1.01"),
    ("critical_value=critical_values[\"resource_success\"])", "critical_value=critical_values[\"cost\"])"),
    ("\"resource_success\": 2.64,", "\"resource_success\": 2.65,"),
    ("\"cost\": 3.04, \"correctness_success\"", "\"cost\": 3.05, \"correctness_success\""),
    ("\"correctness_success\": 3.04,", "\"correctness_success\": 3.05,"),
    ("\"cost_tolerance\": 3.04})", "\"cost_tolerance\": 3.05})")])
def test_an_edit_to_the_decision_code_or_the_critical_values_is_another_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                          old: str, new: str) -> None:
    assert stats_variant(tmp_path, monkeypatch, old, new).RULE_SHA256 != stats.RULE_SHA256
    assert stats_variant(tmp_path, monkeypatch, old, old).RULE_SHA256 == stats.RULE_SHA256  # the copy itself hashes the same


def test_the_diagnostics_and_report_views_are_outside_the_rule_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for old, new in (('"label": "conditional on these tasks; limits at the route\'s critical values"', '"label": "changed"'),
                     ('"baseline_mean_cost": statistics.mean(baseline_cost)', '"baseline_mean_cost": 0'),
                     ("(success_value + POWER_VALUE) * success.standard_error", "(success_value + POWER_VALUE) * success.standard_error + 0")):
        assert stats_variant(tmp_path, monkeypatch, old, new).RULE_SHA256 == stats.RULE_SHA256


def test_every_reason_classify_gives_is_in_the_one_vocabulary() -> None:
    given = {classify(route, MARGIN, success, cost, contrast, success)[1]
             for route in stats.ROUTES
             for success in (limits(0.1, 0.01), limits(-0.2, 0.01), limits(0.0, 0.01, 0.0), Limits(0.0, math.nan, math.nan, math.nan))
             for cost in (limits(-1.0, 0.1), limits(1.0, 0.1), limits(0.0, 0.0, 0.0))
             for contrast in (limits(-2.0, 0.1), limits(0.5, 0.1, 0.1), limits(0.0, 0.1, 0.0))}
    assert given == set(stats.REASONS) and len(set(stats.REASONS)) == len(stats.REASONS) == 6
    assert {label for label, _ in (classify("resource", MARGIN, limits(0.1, 0.01), limits(-1.0, 0.1), limits(-2.0, 0.1), limits(0.1, 0.01)),
                                   classify("resource", MARGIN, limits(-0.2, 0.01), limits(-1.0, 0.1), limits(-2.0, 0.1), limits(-0.2, 0.01)),
                                   classify("resource", MARGIN, limits(0.0, 0.01), limits(0.0, 0.1, 0.0), limits(-2.0, 0.1), limits(0.0, 0.01)))
            } == set(stats.LABELS)


def test_limits_follow_the_documented_formulas_exactly() -> None:
    by_task = {"A": pairs_of("A", [{"cost": (1.0, 2.0), "success": (True, True)}, {"cost": (2.0, 3.0), "success": (False, True)},
                                   {"cost": (3.0, 5.0), "success": (True, True)}]),
               "B": pairs_of("B", [{"cost": (2.0, 2.0), "success": (False, False)}, {"cost": (4.0, 6.0), "success": (False, False)},
                                   {"cost": (2.0, 3.0), "success": (True, False)}])}
    cost = mean_difference_limits(by_task, "cost", critical_value=3.0)
    # task A differences 1, 1, 2: mean 4/3, variance 1/3; task B 0, 2, 1: mean 1, variance 1
    assert cost.estimate == pytest.approx((4 / 3 + 1) / 2)
    assert cost.standard_error == pytest.approx(math.sqrt(((1 / 3) / 3 + 1 / 3) / 4))
    assert (cost.low, cost.high) == (pytest.approx(cost.estimate - 3 * cost.standard_error),
                                     pytest.approx(cost.estimate + 3 * cost.standard_error))
    success = mean_difference_limits(by_task, "success", critical_value=3.0)
    # task A: one discordant pair of three, smoothed (1 + 1) / (3 + 2); task B likewise
    assert success.estimate == pytest.approx(((1 / 3) + (-1 / 3)) / 2)
    assert success.standard_error == pytest.approx(math.sqrt((0.4 / 3 + 0.4 / 3) / 4))
    contrast = mean_difference_limits(by_task, "cost", baseline_weight=1.5, critical_value=3.0)
    # per-pair candidate - 1.5 * baseline: A 0.5, 0, 0.5 (mean 1/3, variance 1/12) and B -1, 0, 0 (mean -1/3, variance 1/3).
    # The baseline varies inside a task, so the contrast has its own variance and its own standard error.
    assert contrast.estimate == pytest.approx((1 / 3 - 1 / 3) / 2)
    assert contrast.standard_error == pytest.approx(math.sqrt(((1 / 12) / 3 + (1 / 3) / 3) / 4))
    assert contrast.standard_error == pytest.approx(math.sqrt(5) / 12) and cost.standard_error == pytest.approx(1 / 3)
    assert contrast.standard_error != pytest.approx(cost.standard_error)


def test_a_baseline_weight_is_refused_for_success() -> None:
    with pytest.raises(ValueError, match="cost only"):
        mean_difference_limits({"A": pairs_of("A", [{}] * 3)}, "success", baseline_weight=1.5, critical_value=SHARED)


@pytest.mark.parametrize("value", [NOMINAL_CRITICAL_VALUE - 0.001, 0, 1.96, -1.0, float("nan"), float("inf"), True, "3", None])
def test_a_critical_value_below_the_nominal_value_is_refused_everywhere(value: object) -> None:
    by_task = study(1)
    calls = [lambda: mean_difference_limits(by_task, "cost", critical_value=value)]
    for endpoint in CRITICAL_VALUES:
        calls.append(lambda endpoint=endpoint: decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE,
                                                       critical_values={**CRITICAL_VALUES, endpoint: value}))
    calls += [lambda route=route: diagnostics(by_task, blocks=((0, 1),), route=route, critical_values={**CRITICAL_VALUES, "cost": value})
              for route in stats.ROUTES]
    for call in calls:
        with pytest.raises(ValueError, match="critical value"):
            call()
    mean_difference_limits(by_task, "cost", critical_value=NOMINAL_CRITICAL_VALUE)


def test_every_endpoint_needs_its_own_critical_value() -> None:
    by_task = study(1)
    for values in ({}, {"cost": 3.04}, {**CRITICAL_VALUES, "extra": 3.0}, {name: 3.04 for name in list(CRITICAL_VALUES)[:3]}):
        with pytest.raises(ValueError, match="critical value is needed"):
            decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE, critical_values=values)
    decision = decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE)
    assert decision.critical_values == dict(CRITICAL_VALUES)
    uniform = {name: 3.04 for name in CRITICAL_VALUES}
    assert decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE, critical_values=uniform).critical_values == uniform


def limits(estimate: float, error: float = 1.0, critical: float = 1.0) -> Limits:
    return Limits(estimate, error, estimate - critical * error, estimate + critical * error)


@pytest.mark.parametrize("route,success,cost,contrast,expected", [
    # resource: L(S) > -margin and U(C) < 0
    ("resource", limits(0.0, 0.01), limits(-1.0, 0.1), limits(-2.0, 0.1), ("nominated", "resource_requirements_established")),
    ("resource", limits(-0.04, 0.01, 0.5), limits(-1.0, 0.1), limits(-2.0, 0.1), ("nominated", "resource_requirements_established")),
    ("resource", limits(-0.05, 0.01, 0.0), limits(-1.0, 0.1), limits(-2.0, 0.1), ("inconclusive", "route_requirements_not_established")),
    ("resource", limits(0.0, 0.01), limits(0.0, 0.1, 0.0), limits(-2.0, 0.1), ("inconclusive", "route_requirements_not_established")),
    ("resource", limits(0.0, 0.01), limits(-0.002, 0.1, 0.01), limits(-2.0, 0.1), ("nominated", "resource_requirements_established")),
    # correctness: L(S) > 0 and U(E) < 0
    ("correctness", limits(0.1, 0.01), limits(0.5, 0.1), limits(-0.5, 0.1), ("nominated", "correctness_requirements_established")),
    ("correctness", limits(0.0, 0.01, 0.0), limits(0.5, 0.1), limits(-0.5, 0.1), ("inconclusive", "route_requirements_not_established")),
    ("correctness", limits(0.1, 0.01), limits(0.5, 0.1), limits(0.0, 0.1, 0.0), ("inconclusive", "route_requirements_not_established")),
    ("correctness", limits(0.1, 0.01), limits(-1.0, 0.1), limits(0.05, 0.1, 1.0), ("inconclusive", "route_requirements_not_established")),
    # the correctness route does not nominate on the resource requirement, nor the resource route on the correctness one
    ("correctness", limits(0.0, 0.01), limits(-1.0, 0.1), limits(-2.0, 0.1), ("inconclusive", "route_requirements_not_established")),
    ("resource", limits(0.1, 0.01), limits(0.2, 0.1, 0.0), limits(-0.5, 0.1), ("inconclusive", "route_requirements_not_established")),
    # either route rejects on U(S) < -margin or L(E) > 0
    ("resource", limits(-0.2, 0.01), limits(-1.0, 0.1), limits(-2.0, 0.1), ("rejected", "success_loss_beyond_margin")),
    ("correctness", limits(-0.2, 0.01), limits(-1.0, 0.1), limits(-2.0, 0.1), ("rejected", "success_loss_beyond_margin")),
    ("resource", limits(-0.05, 0.01, 0.0), limits(-1.0, 0.1), limits(-2.0, 0.1), ("inconclusive", "route_requirements_not_established")),
    ("resource", limits(0.0, 0.01), limits(1.0, 0.1), limits(0.5, 0.1, 0.1), ("rejected", "cost_beyond_tolerance")),
    ("correctness", limits(0.5, 0.01), limits(1.0, 0.1), limits(0.5, 0.1, 0.1), ("rejected", "cost_beyond_tolerance")),
    ("correctness", limits(0.5, 0.01), limits(1.0, 0.1), limits(0.0, 0.1, 0.0), ("inconclusive", "route_requirements_not_established")),
])
def test_classification_table(route: str, success: Limits, cost: Limits, contrast: Limits, expected: tuple) -> None:
    assert classify(route, MARGIN, success, cost, contrast, success) == expected  # one critical value for both success limits


def test_the_resource_route_reads_its_success_requirement_at_its_own_critical_value() -> None:
    cost, contrast = limits(-1.0, 0.1), limits(-2.0, 0.1)
    narrow, wide = limits(0.0, 0.03, 2.64), limits(0.0, 0.03, 3.04)  # the same estimate and error at two critical values
    margin = 0.085  # between the two lower limits: -2.64 * 0.03 = -0.079 and -3.04 * 0.03 = -0.091
    assert narrow.low > -margin >= wide.low
    assert classify("resource", margin, wide, cost, contrast, narrow) == ("nominated", "resource_requirements_established")
    assert classify("resource", margin, wide, cost, contrast, wide) == ("inconclusive", "route_requirements_not_established")
    # the correctness route reads only the other success limits, so the resource-success limits never move it
    assert classify("correctness", margin, wide, cost, contrast, narrow) == classify("correctness", margin, wide, cost, contrast, wide)
    # and rejection reads the correctness-success limits too: a loss beyond the margin at that value rejects
    lost = limits(-0.2, 0.03, 3.04)
    assert classify("resource", margin, lost, cost, contrast, limits(-0.2, 0.03, 2.64)) == ("rejected", "success_loss_beyond_margin")


def test_a_study_can_be_nominated_at_the_resource_value_and_not_at_the_shared_one() -> None:
    by_task = study(3, tasks=24, repetitions=8, ratio=0.5, success=0.9, candidate_success=0.9, spread=0.2)
    error = mean_difference_limits(by_task, "success", critical_value=NOMINAL_CRITICAL_VALUE).standard_error
    estimate = mean_difference_limits(by_task, "success", critical_value=NOMINAL_CRITICAL_VALUE).estimate
    margin = (2.64 + 3.04) / 2 * error - estimate  # the success lower limit clears it at 2.64 and not at 3.04
    own = decide(by_task, route="resource", margin=margin, tolerance=TOLERANCE)
    assert own.resource_success.low > -margin >= own.success.low
    assert (own.label, own.reason) == ("nominated", "resource_requirements_established")
    shared = decide(by_task, route="resource", margin=margin, tolerance=TOLERANCE,
                    critical_values={**CRITICAL_VALUES, "resource_success": SHARED})
    assert (shared.label, shared.reason) == ("inconclusive", "route_requirements_not_established")
    assert decide(by_task, route="correctness", margin=margin, tolerance=TOLERANCE).critical_values["resource_success"] == 2.64
    # the resource-success value touches the resource nomination only: the correctness route's label does not depend on it
    a = decide(by_task, route="correctness", margin=margin, tolerance=TOLERANCE)
    b = decide(by_task, route="correctness", margin=margin, tolerance=TOLERANCE, critical_values={**CRITICAL_VALUES, "resource_success": 12.0})
    assert (a.label, a.reason) == (b.label, b.reason)


@pytest.mark.parametrize("which", ["success", "resource_success", "cost", "contrast"])
@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_undefined_uncertainty_is_inconclusive_never_a_label(which: str, bad: float) -> None:
    good = {"success": limits(0.2, 0.01), "resource_success": limits(0.2, 0.01), "cost": limits(-1.0, 0.1), "contrast": limits(-2.0, 0.1)}
    for route in stats.ROUTES:
        assert classify(route, MARGIN, **good)[0] in ("nominated", "inconclusive")
        broken = {**good, which: Limits(good[which].estimate, bad, bad, bad)}
        assert classify(route, MARGIN, **broken) == ("inconclusive", "undefined_uncertainty")
        broken = {**good, which: Limits(good[which].estimate, 0.1, math.nan, math.nan)}
        assert classify(route, MARGIN, **broken) == ("inconclusive", "undefined_uncertainty")


@pytest.mark.parametrize("which", ["cost", "contrast"])
def test_zero_cost_standard_error_is_inconclusive_even_when_the_limits_would_pass(which: str) -> None:
    good = {"success": limits(0.5, 0.01), "resource_success": limits(0.5, 0.01), "cost": limits(-1.0, 0.1), "contrast": limits(-2.0, 0.1)}
    for route in stats.ROUTES:
        assert classify(route, MARGIN, **good)[0] == "nominated"
        flat = {**good, which: Limits(good[which].estimate, 0.0, good[which].estimate, good[which].estimate)}
        assert classify(route, MARGIN, **flat) == ("inconclusive", "undefined_uncertainty")


def test_constant_costs_give_zero_cost_standard_error_and_an_inconclusive_label() -> None:
    by_task = {f"T{task}": pairs_of(f"T{task}", [{"cost": (1.0, 0.5), "success": (False, True)}] * 8) for task in range(4)}
    assert mean_difference_limits(by_task, "cost", critical_value=SHARED).standard_error == 0.0
    for route in stats.ROUTES:
        decision = decide(by_task, route=route, margin=MARGIN, tolerance=TOLERANCE)
        assert (decision.label, decision.reason) == ("inconclusive", "undefined_uncertainty")


def test_a_spread_too_large_for_a_float_is_undefined_uncertainty() -> None:
    huge = 1e200
    by_task = {f"T{task}": pairs_of(f"T{task}", [{"cost": (0.0, huge * (n % 3))} for n in range(6)]) for task in range(3)}
    assert not mean_difference_limits(by_task, "cost", critical_value=SHARED).defined
    assert decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE).reason == "undefined_uncertainty"
    assert decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE).as_dict()["cost_difference"]["standard_error"] is None


def test_a_nomination_and_a_rejection_cannot_both_hold_on_any_study() -> None:
    rng = random.Random(5)
    for seed in range(120):
        by_task = study(seed, tasks=4, repetitions=6, success=rng.random(), candidate_success=rng.random(),
                        ratio=rng.choice([0.2, 0.7, 1.0, 1.1875, 1.5, 3.0]), spread=rng.choice([0.05, 0.4, 1.0]))
        found = {route: decide(by_task, route=route, margin=MARGIN, tolerance=TOLERANCE) for route in stats.ROUTES}
        decision = found["resource"]
        s, rs, c, e = decision.success, decision.resource_success, decision.cost, decision.cost_tolerance
        reject = s.high < -MARGIN or e.low > 0
        for route, outcome in found.items():
            nominate = (rs.low > -MARGIN and c.high < 0) if route == "resource" else (s.low > 0 and e.high < 0)
            assert not (nominate and reject)
            assert (outcome.label == "nominated") == nominate and (outcome.label == "rejected") == reject


def test_decide_refuses_an_unknown_route_a_bad_margin_and_unknown_values() -> None:
    by_task = study(2, tasks=3, repetitions=4)
    for route in ("Resource", "", None, "both"):
        with pytest.raises(ValueError, match="route"):
            decide(by_task, route=route, margin=MARGIN, tolerance=TOLERANCE)
    for margin in (0, -0.05, math.nan, math.inf, True, "5"):
        with pytest.raises(ValueError):
            decide(by_task, route="resource", margin=margin, tolerance=TOLERANCE)
    for tolerance in (-0.1, math.nan, math.inf, "0.1875"):
        with pytest.raises(ValueError, match="tolerance"):
            decide(by_task, route="resource", margin=MARGIN, tolerance=tolerance)
    unknown = {**by_task, "T0": pairs_of("T0", [{"cost": (1.0, None)}, {"cost": (1.0, 2.0)}])}
    with pytest.raises(UnknownMeasurementError):
        decide(unknown, route="resource", margin=MARGIN, tolerance=TOLERANCE)
    one_pair = {**by_task, "T0": pairs_of("T0", [{"cost": (1.0, 2.0)}])}
    with pytest.raises(InsufficientPairsError):
        decide(one_pair, route="resource", margin=MARGIN, tolerance=TOLERANCE)


def test_a_clear_resource_cut_is_nominated_and_a_clear_cost_increase_is_rejected() -> None:
    cheaper = study(3, tasks=24, repetitions=8, ratio=0.5, success=0.95, candidate_success=0.98, spread=0.2)
    assert decide(cheaper, route="resource", margin=MARGIN, tolerance=TOLERANCE).label == "nominated"
    assert decide(cheaper, route="correctness", margin=MARGIN, tolerance=TOLERANCE).label != "rejected"
    dearer = study(3, tasks=24, repetitions=8, ratio=2.0, spread=0.2)
    for route in stats.ROUTES:
        assert decide(dearer, route=route, margin=MARGIN, tolerance=TOLERANCE).reason == "cost_beyond_tolerance"
    broken = study(4, tasks=24, repetitions=8, success=0.9, candidate_success=0.4, spread=0.2)
    for route in stats.ROUTES:
        assert decide(broken, route=route, margin=MARGIN, tolerance=TOLERANCE).reason == "success_loss_beyond_margin"


def test_an_unlabelled_no_change_study_is_inconclusive_not_equal() -> None:
    same = study(6, tasks=24, repetitions=8)
    for route in stats.ROUTES:
        assert decide(same, route=route, margin=MARGIN, tolerance=TOLERANCE).label == "inconclusive"


def test_task_outcomes_keep_every_task_and_the_direction_of_each_difference() -> None:
    by_task = {"A": pairs_of("A", [{"cost": (1.0, 2.0), "success": (False, True)}, {"cost": (3.0, 3.0), "success": (True, True)}]),
               "B": pairs_of("B", [{"cost": (2.0, 1.0), "success": (True, False)}, {"cost": (2.0, 1.0), "success": (False, False)}])}
    rows = task_outcomes(by_task)
    assert [row["task"] for row in rows] == ["A", "B"]
    assert rows[0] == {"task": "A", "pairs": 2, "baseline_successes": 1, "candidate_successes": 2, "candidate_only_successes": 1,
                       "baseline_only_successes": 0, "success_difference": 0.5, "baseline_mean_cost": 2.0,
                       "candidate_mean_cost": 2.5, "cost_difference": 0.5}
    assert rows[1]["baseline_only_successes"] == 1 and rows[1]["success_difference"] == -0.5 and rows[1]["cost_difference"] == -1.0


BLOCKS = ((0, 1), (2, 3), (4, 5), (6, 7))


def test_diagnostics_report_what_the_task_says_and_label_what_they_are() -> None:
    report = diagnostics(study(9, tasks=6), blocks=BLOCKS, route="resource")
    assert report["pair_counts"] == {f"T{task}": 8 for task in range(6)}
    assert "random sample" in report["task_clustered_standard_error"]["label"]
    assert "not achieved power" in report["conditional_minimum_detectable_effect"]["label"]
    mde = report["conditional_minimum_detectable_effect"]
    uncertainty = report["fixed_task_paired_uncertainty"]
    assert mde["cost_difference"] == pytest.approx((CRITICAL_VALUES["cost"] + stats.POWER_VALUE) * uncertainty["cost_difference"]["standard_error"])
    assert mde["success_difference"] == pytest.approx(
        (CRITICAL_VALUES["resource_success"] + stats.POWER_VALUE) * uncertainty["success_difference"]["standard_error"])
    other = diagnostics(study(9, tasks=6), blocks=BLOCKS, route="correctness")["conditional_minimum_detectable_effect"]["success_difference"]
    assert other == pytest.approx((CRITICAL_VALUES["correctness_success"] + stats.POWER_VALUE) * uncertainty["success_difference"]["standard_error"])
    with pytest.raises(ValueError, match="route"):
        diagnostics(study(9, tasks=6), blocks=BLOCKS, route="both")
    assert [block["repetitions"] for block in report["time_blocks"]] == [[0, 1], [2, 3], [4, 5], [6, 7]]
    assert all(block["pairs"] == 12 for block in report["time_blocks"])
    assert set(report["within_task_arm_dependence"]["T0"]) == {"cost", "success"}
    assert report["task_clustered_standard_error"]["tasks"] == 6


def test_undefined_diagnostics_stay_undefined() -> None:
    constant = {f"T{task}": pairs_of(f"T{task}", [{"cost": (1.0, 1.0), "success": (True, True)}] * 4) for task in range(3)}
    report = diagnostics(constant, blocks=((0, 1), (2, 3), (9, 10)), route="resource")
    arm = report["within_task_arm_dependence"]["T0"]
    assert arm["cost"]["correlation"] is None and arm["success"]["correlation"] is None
    assert arm["cost"]["covariance"] == 0.0
    assert report["time_blocks"][2] == {"repetitions": [9, 10], "pairs": 0, "success_difference": None, "cost_difference": None}
    assert report["conditional_minimum_detectable_effect"]["cost_difference"] == 0.0
    single = diagnostics({"A": pairs_of("A", [{"cost": (1.0, 2.0)}] * 2)}, blocks=((0,),), route="resource")
    assert single["task_clustered_standard_error"]["cost_difference"] is None
    shorter = diagnostics({"A": pairs_of("A", [{"cost": (1.0, 2.0), "success": (True, False)}] * 2),
                           "B": pairs_of("B", [{"cost": (1.0, 2.0), "success": (True, False)}] * 2)}, blocks=((0, 1),), route="resource")
    assert shorter["within_task_arm_dependence"]["A"]["cost"]["correlation"] is None


def test_decide_does_not_call_the_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("the rule read a diagnostic")
    for name in ("diagnostics", "task_outcomes", "_clustered_se", "_covariance_and_correlation"):
        monkeypatch.setattr(stats, name, forbidden)
    assert decide(study(1), route="resource", margin=MARGIN, tolerance=TOLERANCE).label


def test_a_decision_reports_as_json_safe_values() -> None:
    import json
    decision = decide(study(1), route="correctness", margin=MARGIN, tolerance=TOLERANCE)
    reported = decision.as_dict()
    assert json.loads(json.dumps(reported, allow_nan=False)) == reported
    assert reported["critical_values"] == dict(CRITICAL_VALUES) and reported["cost_tolerance"] == TOLERANCE
    assert set(reported["success_difference"]) == {"estimate", "standard_error", "low", "high"}
    assert set(reported["resource_success_difference"]) == {"estimate", "standard_error", "low", "high"}


@pytest.mark.parametrize("ratio,expected", [(1.1, "route_requirements_not_established"), (1.1875, "route_requirements_not_established"),
                                            (1.3, "cost_beyond_tolerance"), (2.0, "cost_beyond_tolerance")])
def test_the_tolerance_allows_a_cost_rise_up_to_one_point_one_eight_seven_five_times_the_baseline(ratio: float, expected: str) -> None:
    by_task = study(21, tasks=24, repetitions=8, ratio=ratio, spread=0.05)
    for route in stats.ROUTES:
        assert decide(by_task, route=route, margin=MARGIN, tolerance=TOLERANCE).reason == expected
    # The contrast is candidate - (1 + tolerance) * baseline per pair, not the plain cost difference.
    contrast = decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE).cost_tolerance
    assert contrast.estimate == pytest.approx(mean_difference_limits(by_task, "cost", baseline_weight=1.1875, critical_value=SHARED).estimate)
    assert contrast.estimate != pytest.approx(decide(by_task, route="resource", margin=MARGIN, tolerance=TOLERANCE).cost.estimate)
