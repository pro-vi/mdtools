"""Exact H task-first/trial-second bootstrap compatibility checks, paired-estimation refusals and the fixed-horizon decision rule."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from functools import partial
import importlib.util
from itertools import permutations, product
import json
import math
from pathlib import Path
import random
import sys
from typing import Container, Sequence

import pytest
import tempfile

from bench import stats
from bench.manifest import canonical_json, sha256_text
from bench.stats import (CorruptPairingError, DecisionFault, InsufficientPairsError, Observation, Pair, UnknownMeasurementError,
                         classify, clears, cost_scores, decide, diagnostics, equal_task_mean, equal_task_mean_difference,
                         hierarchical_bootstrap_ci, MismatchedTaskSetError, pair_observations, paired_differences, receipt_amount,
                         stratified, task_outcomes)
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
BASELINE_ROLE, CANDIDATE_ROLE = ROLES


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
    with pytest.raises(InsufficientPairsError):
        paired_differences([], "cost").mean()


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


@pytest.mark.parametrize("fields", [dict(cost=float("nan")), dict(cost=float("inf")), dict(cost=-0.01), dict(cost=True),
                                    dict(cost="0.1"), dict(cost=Decimal("0.1")), dict(cost=10**400),
                                    dict(success=1), dict(success="pass"), dict(repetition=-1),
                                    dict(repetition=True), dict(repetition=1.0),
                                    dict(experiment=""), dict(experiment=1), dict(task=""), dict(task=None)])
def test_observation_refuses_corrupt_values(fields: dict) -> None:
    with pytest.raises(RecordIntegrityError):
        Observation(**{"experiment": "e", "task": "A", "repetition": 0, "role": ROLES[0], **fields})


TASKS24 = tuple(f"T{n}" for n in range(1, 25))
REPETITIONS = 12
RESOURCE_MARGIN, CORRECTNESS_MARGIN, TOLERANCE = Fraction(1, 10), Fraction(1, 20), Fraction(3, 16)
MARGINS = {"resource": RESOURCE_MARGIN, "correctness": CORRECTNESS_MARGIN}


def rectangle(pair_at, *, tasks: Sequence[str] = TASKS24, repetitions: int = REPETITIONS, experiment: str = "experiment") -> dict:
    """A complete panel: pair number n (numbered across the tasks in order) is pair_at(n) = (baseline cost, candidate cost,
    baseline success, candidate success)."""
    by_task, index = {}, 0
    for task in tasks:
        rows = []
        for repetition in range(repetitions):
            baseline_cost, candidate_cost, baseline_ok, candidate_ok = pair_at(index)
            rows.append(Pair(Observation(experiment, task, repetition, BASELINE_ROLE, cost=baseline_cost, success=baseline_ok),
                             Observation(experiment, task, repetition, CANDIDATE_ROLE, cost=candidate_cost, success=candidate_ok)))
            index += 1
        by_task[task] = rows
    return by_task


def judge(by_task: dict, route: str = "resource", *, tasks: Sequence[str] = TASKS24, repetitions: int = REPETITIONS,
          margin: Fraction | None = None, tolerance: Fraction = TOLERANCE):
    return decide(by_task, route=route, tasks=tasks, repetitions=repetitions, margin=margin or MARGINS[route], tolerance=tolerance)


def ties(baseline_cost: float, candidate_cost: float, ok: bool = True):
    """Every pair has the same success in both arms and the given costs, so no score varies."""
    return lambda n: (baseline_cost, candidate_cost, ok, ok)


def varied(baseline: int, candidate: int, *, gains: Container[int] = (0,), losses: Container[int] = (1,), wiggle: int = 5):
    """Costs in hundredths of a cent whose candidate side alternates by `wiggle` around its mean, and the pair numbers that are
    candidate-only and baseline-only successes. The defaults give one of each, so every score varies and no mean moves."""
    return lambda n: (baseline / 10000, (candidate + (wiggle if n % 2 else -wiggle)) / 10000, n not in gains, n not in losses)


def swapped(by_task: dict) -> dict:
    """The same measurements with the two roles exchanged."""
    return {task: [Pair(replace(pair.candidate, role=BASELINE_ROLE), replace(pair.baseline, role=CANDIDATE_ROLE)) for pair in pairs]
            for task, pairs in by_task.items()}


def exact(*values: int | str | Fraction) -> list[Fraction]:
    return [Fraction(value) for value in values]


def verdict(decision) -> tuple[str, str]:
    return decision.label, decision.reason


def passed(decision) -> dict[str, bool]:
    return {name: gate.passes for name, gate in decision.gates.items()}


def test_the_mean_and_squared_error_of_a_panel_computed_by_hand() -> None:
    # Task means 3 and 1; squared deviations 4 + 1 + 9 = 14 and 1 + 1 + 4 = 6, so sample variances 7 and 3.
    # Mean (3 + 1) / 2 = 2. Squared error (7 / 3 + 3 / 3) / 2 ** 2 = 5 / 6.
    assert stratified(exact(1, 2, 6, 0, 0, 3), 3) == (2, Fraction(5, 6))
    # The same six scores as three tasks of two: means 3/2, 3, 3/2, sample variances 1/2, 18, 9/2.
    assert stratified(exact(1, 2, 6, 0, 0, 3), 2) == (2, Fraction(23, 18))


def test_a_constant_offset_in_one_task_moves_the_mean_and_not_the_squared_error() -> None:
    first, second = exact(1, 2, 6), exact(0, 0, 3)
    mean, squared_error = stratified(first + second, 3)
    for offset in exact(-50, "1/7", 1000):
        assert stratified([score + offset for score in first] + second, 3) == (mean + offset / 2, squared_error)
        assert stratified(first + [score + offset for score in second], 3) == (mean + offset / 2, squared_error)


def test_every_task_weighs_the_same_whatever_its_place() -> None:
    strata = [exact(1, 2, 6), exact(0, 0, 3), exact(-9, 4, 5), exact(20, 21, 25)]
    results = {stratified([score for stratum in order for score in stratum], 3) for order in permutations(strata)}
    assert results == {(Fraction(13, 2), Fraction(7 + 3 + 61 + 7, 3 * 16))}
    quiet = exact(0, 0, 0)
    for place in range(4):  # one task's mean of 1 is a quarter of the panel's, wherever it stands
        scores = [quiet] * place + [exact(0, 1, 2)] + [quiet] * (3 - place)
        assert stratified([score for stratum in scores for score in stratum], 3) == (Fraction(1, 4), Fraction(1, 48))


@pytest.mark.parametrize("scores,repetitions", [
    ([], 2), (exact(1, 2, 3), 2), (exact(1, 2), 1), (exact(1, 2), 0), (exact(1, 2), 2.0), (exact(1), True), ([0.5, 1.5], 2), ([1, 2], 2)])
def test_a_spread_needs_exact_scores_and_two_or_more_repetitions_of_every_task(scores: list, repetitions: object) -> None:
    with pytest.raises(ValueError):
        stratified(scores, repetitions)


def test_the_required_numbers_of_standard_errors() -> None:
    assert (stats.NOMINATION_ERRORS, stats.REJECTION_ERRORS) == (Fraction(27, 10), 3)


@pytest.mark.parametrize("errors", [Fraction(27, 10), Fraction(3)])
def test_a_mean_exactly_at_the_threshold_clears_it_and_one_hair_below_does_not(errors: Fraction) -> None:
    hair = Fraction(1, 10**40)
    for root in exact(1, "1/3", "7/1000"):  # the squared error is root ** 2, so the threshold is the exact fraction errors * root
        for needs_spread in (True, False):
            passes = partial(clears, errors=errors, needs_spread=needs_spread)
            assert passes(errors * root, root**2)
            assert not passes(errors * root - hair, root**2)
            assert not passes(errors * root, root**2 + hair)
            assert not passes(-errors * root, root**2) and not passes(-100 * root, root**2)
            assert not passes(Fraction(0), Fraction(1)) and not passes(Fraction(0), Fraction(0))
    assert clears(hair, Fraction(0), errors, needs_spread=False) and not clears(Fraction(1), Fraction(0), errors, needs_spread=True)


def two_task_costs(mean: Fraction, *, rise: bool = False) -> dict:
    """Two tasks of two pairs whose savings (rises when `rise`) are mean +- .003 and mean +- .004 dollars. The variances .000018 and
    .000032 give a squared error of (.000009 + .000016) / 4, whose root is exactly .0025."""
    def pair_at(n: int):
        change = mean + Fraction((3, -3, 4, -4)[n], 1000)
        costs = (0.1, float(Fraction(1, 10) + change)) if rise else (float(Fraction(1, 10) + change), 0.1)
        return (*costs, True, True)
    return rectangle(pair_at, tasks=("A", "B"), repetitions=2)


def test_a_panel_exactly_at_a_threshold_passes_it_through_the_whole_decision() -> None:
    small, hair = {"tasks": ("A", "B"), "repetitions": 2}, Fraction(1, 10**9)
    # 2.7 * .0025 = .00675 nominates and 3 * .0025 = .0075 rejects.
    at = judge(two_task_costs(Fraction(675, 10**5)), **small).gates["nomination_cost"]
    assert (at.mean, at.squared_error, at.passes) == (Fraction(675, 10**5), Fraction(1, 400) ** 2, True)
    assert not judge(two_task_costs(Fraction(675, 10**5) - hair), **small).gates["nomination_cost"].passes
    rise = judge(two_task_costs(Fraction(75, 10**4), rise=True), **small)
    assert rise.gates["rejection_cost"].passes and verdict(rise) == ("rejected", stats.COST_INCREASE)
    below = judge(two_task_costs(Fraction(75, 10**4) - hair, rise=True), **small)
    assert below.gates["rejection_cost"].mean == Fraction(75, 10**4) - hair and not below.gates["rejection_cost"].passes
    assert verdict(below) == ("inconclusive", stats.NOT_ESTABLISHED)


def test_receipt_amounts_are_the_decimals_written_not_the_binary_float() -> None:
    assert receipt_amount(0.1) == Fraction(1, 10) != Fraction(0.1)
    assert receipt_amount(0.031712300000000006) == Fraction(31712300000000006, 10**18)
    assert receipt_amount(1e-05) == Fraction(1, 100000) and receipt_amount(0.0) == 0 and receipt_amount(3) == 3
    assert receipt_amount(1.5e20) == 15 * 10**19
    for bad in (True, "0.1", Decimal("0.1"), None):
        with pytest.raises(TypeError):
            receipt_amount(bad)


def test_the_four_cost_scores_have_their_sign_and_tolerance_in_plain_dollars() -> None:
    baseline, candidate = exact("16/100", "32/100"), exact("10/100", "50/100")
    scores = {kind: cost_scores(kind, baseline, candidate, tolerance=TOLERANCE) for kind in stats.COST_SCORES}
    assert scores == {"cost_improvement": exact("6/100", "-18/100"),  # b - c
                      "cost_increase": exact("-6/100", "18/100"),  # c - b
                      "cost_tolerance": exact("9/100", "-12/100"),  # 19/16 b - c, with 19/16 b = .19 and .38
                      "cost_excess": exact("-9/100", "12/100")}  # c - 19/16 b
    assert cost_scores("cost_improvement", exact(500), exact(1), tolerance=TOLERANCE) == [499]  # no ceiling on a cost
    with pytest.raises(ValueError, match="cost score"):
        cost_scores("cost_mean", baseline, candidate, tolerance=TOLERANCE)


def test_each_gate_reads_the_score_its_route_names() -> None:
    # 28 gains and 10 losses in 288 pairs: mean X = 18/288 = 1/16. Baseline cost .0160, candidate mean .0180.
    by_task = rectangle(varied(160, 180, gains=range(0, 280, 10), losses=range(5, 105, 10)))
    means = {route: {name: gate.mean for name, gate in judge(by_task, route).gates.items()} for route in stats.ROUTES}
    assert means == {
        "resource": {"nomination_success": Fraction(1, 16) + Fraction(1, 10), "nomination_cost": Fraction(-20, 10**4),
                     "rejection_success": Fraction(-1, 16) - Fraction(1, 10), "rejection_cost": Fraction(20, 10**4)},
        "correctness": {"nomination_success": Fraction(1, 16), "nomination_cost": Fraction(10, 10**4),
                        "rejection_success": Fraction(-1, 16) - Fraction(1, 20), "rejection_cost": Fraction(-10, 10**4)}}
    for route in stats.ROUTES:
        decision = judge(by_task, route)
        assert {name: gate.errors for name, gate in decision.gates.items()} == {
            "nomination_success": Fraction(27, 10), "nomination_cost": Fraction(27, 10), "rejection_success": 3, "rejection_cost": 3}
        # Alternating by .0005 within a task of twelve: variance 12/11 * .0005 ** 2, over 12 repetitions and 24 tasks.
        assert decision.gates["nomination_cost"].squared_error == Fraction(5, 10**4) ** 2 / (11 * 24)
        assert (decision.success_difference, decision.cost_difference) == (Fraction(1, 16), Fraction(20, 10**4))


def test_the_resource_route_nominates_a_saving_with_success_unchanged() -> None:
    decision = judge(rectangle(varied(200, 180)))
    assert verdict(decision) == ("nominated", stats.RESOURCE_ESTABLISHED)
    assert passed(decision) == {"nomination_success": True, "nomination_cost": True, "rejection_success": False, "rejection_cost": False}
    assert (decision.success_difference, decision.cost_difference) == (0, Fraction(-20, 10**4))
    few_lost = judge(rectangle(varied(200, 180, losses=range(0, 288, 24), gains=())))  # 12 of 288 lost, inside ten points
    assert verdict(few_lost) == ("nominated", stats.RESOURCE_ESTABLISHED)


def test_the_correctness_route_nominates_a_gain_at_a_cost_within_the_tolerance() -> None:
    gain = range(0, 288, 12)  # one gain in every task: 24 of 288
    decision = judge(rectangle(varied(160, 180, gains=gain)), "correctness")  # dearer by 1/8, less than 3/16
    assert verdict(decision) == ("nominated", stats.CORRECTNESS_ESTABLISHED)
    assert passed(decision) == {"nomination_success": True, "nomination_cost": True, "rejection_success": False, "rejection_cost": False}
    assert judge(rectangle(varied(160, 180, gains=gain)), "resource").reason == stats.COST_INCREASE  # there a rise is a rejection


def test_the_correctness_route_needs_superiority_and_not_a_loss_inside_its_margin() -> None:
    for gains, losses in (((0,), (1,)), ((), (1,)), ((0, 20), (1,))):  # no change, one lost, one net gain
        decision = judge(rectangle(varied(160, 160, gains=gains, losses=losses)), "correctness")
        assert decision.gates["nomination_cost"].passes and not decision.gates["nomination_success"].passes
        assert verdict(decision) == ("inconclusive", stats.NOT_ESTABLISHED)


def test_a_cost_rise_rejects_the_resource_route_and_a_cost_beyond_the_tolerance_the_correctness_route() -> None:
    assert verdict(judge(rectangle(varied(160, 180)))) == ("rejected", stats.COST_INCREASE)
    assert judge(rectangle(varied(160, 180)), "correctness").label == "inconclusive"  # within its tolerance
    assert verdict(judge(rectangle(varied(160, 200)), "correctness")) == ("rejected", stats.COST_BEYOND_TOLERANCE)
    at = judge(rectangle(varied(160, 190)), "correctness")  # exactly 19/16 of the baseline: both cost means are zero
    assert at.gates["nomination_cost"].mean == at.gates["rejection_cost"].mean == 0
    assert verdict(at) == ("inconclusive", stats.NOT_ESTABLISHED)


@pytest.mark.parametrize("route", stats.ROUTES)
def test_a_success_loss_beyond_the_margin_rejects_and_takes_precedence_over_cost(route: str) -> None:
    lost = range(0, 288, 3)  # a third of the pairs
    cheaper = judge(rectangle(varied(200, 100, gains=(), losses=lost)), route)  # half the cost cannot buy the loss back
    assert verdict(cheaper) == ("rejected", stats.SUCCESS_LOSS)
    assert cheaper.gates["nomination_cost"].passes and not cheaper.gates["rejection_cost"].passes
    dearer = judge(rectangle(varied(200, 400, gains=(), losses=lost)), route)
    assert verdict(dearer) == ("rejected", stats.SUCCESS_LOSS)
    assert dearer.gates["rejection_success"].passes and dearer.gates["rejection_cost"].passes  # both stay in the report
    assert dearer.gates["rejection_success"].detail == {"tested_mean": str(MARGINS[route]), "variable": "baseline_minus_candidate",
                                                        "gain_pairs": 96, "loss_pairs": 0, "tie_pairs": 192}


def test_each_route_rejects_a_loss_at_its_own_margin() -> None:
    by_task = rectangle(varied(200, 200, gains=(), losses=range(0, 288, 8)))  # 36 of 288: 12.5 points
    assert verdict(judge(by_task, "correctness")) == ("rejected", stats.SUCCESS_LOSS)  # 7.5 points beyond five
    resource = judge(by_task, "resource")  # 2.5 points beyond ten, not enough of its standard error
    assert resource.gates["rejection_success"].mean == Fraction(1, 40) and resource.label == "inconclusive"
    inside = judge(rectangle(varied(200, 200, gains=(), losses=(0, 30, 60))), "correctness")
    assert inside.gates["rejection_success"].mean < 0 and inside.label == "inconclusive"


def test_a_gain_in_one_endpoint_alone_is_inconclusive() -> None:
    cost_only = judge(rectangle(varied(200, 100, gains=(), losses=range(0, 288, 10))))  # 29 of 288 lost, on the ten-point margin
    assert cost_only.gates["nomination_cost"].passes and not cost_only.gates["nomination_success"].passes
    success_only = judge(rectangle(varied(200, 200)))
    assert success_only.gates["nomination_success"].passes and not success_only.gates["nomination_cost"].passes
    cost_only_correctness = judge(rectangle(varied(200, 100)), "correctness")
    assert cost_only_correctness.gates["nomination_cost"].passes and not cost_only_correctness.gates["nomination_success"].passes
    gain_only = judge(rectangle(varied(160, 190, gains=range(0, 288, 4))), "correctness")
    assert gain_only.gates["nomination_success"].passes and not gain_only.gates["nomination_cost"].passes
    for decision in (cost_only, success_only, cost_only_correctness, gain_only):
        assert verdict(decision) == ("inconclusive", stats.NOT_ESTABLISHED)


def test_swapping_the_roles_turns_a_clear_nomination_into_a_rejection() -> None:
    saving = rectangle(varied(200, 180))
    assert verdict(judge(saving)) == ("nominated", stats.RESOURCE_ESTABLISHED)
    assert verdict(judge(swapped(saving))) == ("rejected", stats.COST_INCREASE)
    forward, backward = judge(saving).gates, judge(swapped(saving)).gates
    assert (forward["nomination_cost"].mean, forward["nomination_cost"].squared_error) == (
        backward["rejection_cost"].mean, backward["rejection_cost"].squared_error)
    gain = rectangle(varied(200, 200, gains=range(0, 288, 4)))  # 25 points, far beyond the five a rejection must exceed
    assert verdict(judge(gain, "correctness")) == ("nominated", stats.CORRECTNESS_ESTABLISHED)
    assert verdict(judge(swapped(gain), "correctness")) == ("rejected", stats.SUCCESS_LOSS)


def test_a_nomination_that_clears_less_than_a_rejection_needs_swaps_to_inconclusive() -> None:
    by_task = rectangle(varied(200, 199, wiggle=5.7))  # 1 / (5.7 / sqrt(264)) = 2.85 standard errors
    assert 2.7 < judge(by_task).gates["nomination_cost"].statistic < 3
    assert judge(by_task).label == "nominated" and judge(swapped(by_task)).label == "inconclusive"
    small_gain = rectangle(varied(200, 200, gains=range(0, 288, 24)))  # superior, but its reverse is a loss inside five points
    assert judge(small_gain, "correctness").label == "nominated" and judge(swapped(small_gain), "correctness").label == "inconclusive"


def test_scores_that_never_vary_nominate_nothing() -> None:
    saving = judge(rectangle(ties(0.02, 0.01)))  # every pair ties on success and saves the same cent
    assert saving.gates["nomination_success"].mean == Fraction(1, 10) and saving.gates["nomination_cost"].mean == Fraction(1, 100)
    assert not any(passed(saving).values()) and verdict(saving) == ("inconclusive", stats.NOT_ESTABLISHED)
    assert all(gate.statistic is None and gate.squared_error == 0 for gate in saving.gates.values())
    no_flip = judge(rectangle(varied(200, 180, gains=(), losses=())))  # the cost varies and success does not: still no nomination
    assert no_flip.gates["nomination_cost"].passes and not no_flip.gates["nomination_success"].passes
    assert no_flip.label == "inconclusive"
    gained = judge(rectangle(lambda n: (0.02, 0.02, False, True)), "correctness")  # every pair is a gain
    assert not any(passed(gained).values()) and gained.label == "inconclusive"


def test_a_loss_or_a_rise_that_never_varies_is_rejected() -> None:
    for route in stats.ROUTES:
        worse = judge(rectangle(lambda n: (0.02, 0.05, True, False)), route)  # every pair is lost and costs two and a half times more
        assert worse.gates["rejection_success"].mean > 0 and worse.gates["rejection_cost"].mean > 0
        assert worse.gates["rejection_success"].squared_error == worse.gates["rejection_cost"].squared_error == 0
        assert passed(worse) == {"nomination_success": False, "nomination_cost": False, "rejection_success": True, "rejection_cost": True}
        assert verdict(worse) == ("rejected", stats.SUCCESS_LOSS)
        dearer = judge(rectangle(ties(0.02, 0.05)), route)
        assert verdict(dearer) == ("rejected", stats.COST_INCREASE if route == "resource" else stats.COST_BEYOND_TOLERANCE)
        assert judge(rectangle(ties(0.02, 0.02)), route).label == "inconclusive"
        broken_tasks = judge(rectangle(lambda n: (0.02, 0.02, True, n >= 144)), route)  # twelve tasks always lost, twelve never
        assert broken_tasks.success_difference == Fraction(-1, 2) and verdict(broken_tasks) == ("rejected", stats.SUCCESS_LOSS)
        one_kept = judge(rectangle(lambda n: (0.02, 0.02, True, n >= 144 or n == 0)), route)  # one pair of them varies
        assert verdict(one_kept) == ("rejected", stats.SUCCESS_LOSS)


def test_a_task_that_does_not_vary_still_counts_in_the_mean() -> None:
    assert stratified(exact(5, 5, 0, 2), 2) == (3, Fraction(1, 4))


def test_the_order_of_the_input_does_not_matter() -> None:
    by_task = rectangle(varied(200, 195, gains=(0, 40, 80), losses=(1, 100), wiggle=30))
    observations = [role for pairs in by_task.values() for pair in pairs for role in (pair.baseline, pair.candidate)]
    for route in stats.ROUTES:
        expected = judge(by_task, route)
        for seed in range(3):
            rng = random.Random(seed)
            mixed_observations, mixed_tasks = rng.sample(observations, len(observations)), rng.sample(TASKS24, len(TASKS24))
            assert judge(pair_observations(mixed_observations, mixed_tasks), route, tasks=rng.sample(TASKS24, 24)) == expected
            assert judge({task: rng.sample(by_task[task], REPETITIONS) for task in mixed_tasks}, route) == expected


def test_a_test_at_the_boundary_is_wrong_about_one_time_in_two_hundred() -> None:
    # Three equally noisy tasks stand for the few that carry most of the cost variance. Their true mean score is zero, on the boundary
    # of the null, although the tasks themselves differ by many times the noise. The sum of three equal sample variances has
    # 3 * 11 = 33 degrees of freedom, so with normal scores the exact rate at 2.7 is the upper tail of Student's t, .0054.
    # The scores are symmetric, so each draw gives two disjoint tests, of the mean and of its negative: 4000 tests from 2000 draws.
    # The Monte Carlo standard error is at most sqrt(.0054 * .9946 / 4000) = .00116, and the tolerance is three of them.
    rng, draws, wrong = random.Random(1729), 2000, 0
    for _ in range(draws):
        scores = [Fraction(offset + round(rng.gauss(0, 1000))) for offset in (30000, -10000, -20000) for _ in range(REPETITIONS)]
        mean, squared_error = stratified(scores, REPETITIONS)
        wrong += sum(clears(signed, squared_error, stats.NOMINATION_ERRORS, needs_spread=True) for signed in (mean, -mean))
    assert wrong / (2 * draws) == pytest.approx(0.0054, abs=0.0035)


CLASSIFY_TABLE = [
    # nominate_success, nominate_cost, reject_success, reject_cost, route, expected
    (True, True, False, False, "resource", ("nominated", "resource_requirements_established")),
    (True, True, False, False, "correctness", ("nominated", "correctness_requirements_established")),
    (True, False, False, False, "resource", ("inconclusive", "route_requirements_not_established")),
    (False, True, False, False, "correctness", ("inconclusive", "route_requirements_not_established")),
    (False, False, False, False, "resource", ("inconclusive", "route_requirements_not_established")),
    (False, True, True, False, "resource", ("rejected", "success_loss_beyond_margin")),
    (False, False, True, True, "correctness", ("rejected", "success_loss_beyond_margin")),  # success takes precedence
    (True, False, False, True, "resource", ("rejected", "cost_increase")),
    (False, False, False, True, "correctness", ("rejected", "cost_beyond_tolerance")),
]


@pytest.mark.parametrize("nominate_success,nominate_cost,reject_success,reject_cost,route,expected", CLASSIFY_TABLE)
def test_classification_table(nominate_success: bool, nominate_cost: bool, reject_success: bool, reject_cost: bool,
                              route: str, expected: tuple) -> None:
    assert classify(route, nominate_success=nominate_success, nominate_cost=nominate_cost, reject_success=reject_success,
                    reject_cost=reject_cost) == expected
    assert expected[0] in stats.LABELS and expected[1] in stats.REASONS


def test_every_reason_and_label_is_in_the_one_vocabulary() -> None:
    given = {classify(route, nominate_success=a, nominate_cost=b, reject_success=c, reject_cost=d)[1]
             for route in stats.ROUTES for a, b, c, d in product((True, False), repeat=4) if not (a and c) and not (b and d)}
    assert given == set(stats.REASONS) and len(set(stats.REASONS)) == len(stats.REASONS) == 6
    assert stats.ROUTES == ("resource", "correctness") and stats.LABELS == ("nominated", "rejected", "inconclusive")


def test_a_nomination_and_a_rejection_of_one_quantity_is_a_fault_not_an_ordering() -> None:
    for arguments in (dict(nominate_success=True, nominate_cost=True, reject_success=True, reject_cost=False),
                      dict(nominate_success=True, nominate_cost=True, reject_success=False, reject_cost=True),
                      dict(nominate_success=True, nominate_cost=False, reject_success=True, reject_cost=False)):
        for route in stats.ROUTES:
            with pytest.raises(DecisionFault):
                classify(route, **arguments)
    with pytest.raises(ValueError, match="route"):
        classify("both", nominate_success=True, nominate_cost=True, reject_success=False, reject_cost=False)


def test_decide_raises_when_its_own_tests_contradict_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stats, "clears", lambda *args, **kwargs: True)  # a broken comparison that passes in both directions
    with pytest.raises(DecisionFault):
        judge(rectangle(varied(200, 180)))


def test_a_partial_horizon_cannot_pass() -> None:
    clear = rectangle(varied(200, 180))
    with pytest.raises(CorruptPairingError, match="frozen 12 repetitions"):  # eleven of twelve repetitions of one task
        judge({**clear, "T5": clear["T5"][:11]})
    with pytest.raises(CorruptPairingError, match="frozen 12 repetitions"):  # the schedule stopped early: every task has eight
        judge({task: pairs[:8] for task, pairs in clear.items()})
    with pytest.raises(CorruptPairingError, match="frozen 12 repetitions"):  # more than the horizon is no better
        judge({**clear, "T5": clear["T5"] + clear["T6"][:1]})
    with pytest.raises(CorruptPairingError, match="frozen 12 repetitions"):  # right count, wrong repetitions
        judge({**clear, "T5": [Pair(replace(p.baseline, repetition=n + 1), replace(p.candidate, repetition=n + 1))
                              for n, p in enumerate(clear["T5"])]})
    with pytest.raises(CorruptPairingError, match="frozen tasks"):  # a dropped task
        judge({task: pairs for task, pairs in clear.items() if task != "T24"})
    with pytest.raises(CorruptPairingError, match="frozen tasks"):  # an extra task
        judge({**clear, "T25": [Pair(replace(p.baseline, task="T25"), replace(p.candidate, task="T25")) for p in clear["T1"]]})
    with pytest.raises(CorruptPairingError, match="another task"):
        judge({**clear, "T5": [clear["T6"][0], *clear["T5"][1:]]})
    for bad in (0, 1, -1, True, 12.0, "12"):
        with pytest.raises(ValueError, match="repetitions"):
            judge(clear, repetitions=bad)
    for tasks_ in ((), ("T1", "T1")):
        with pytest.raises(ValueError, match="distinct ids"):
            judge(clear, tasks=tasks_)
    assert judge(clear).label == "nominated"


def test_pairs_of_two_experiments_are_not_pooled() -> None:
    mixed = rectangle(ties(0.02, 0.01), tasks=("A", "B"), repetitions=4)
    mixed["A"] = [Pair(replace(p.baseline, experiment="other"), replace(p.candidate, experiment="other")) if n % 2 else p
                  for n, p in enumerate(mixed["A"])]
    with pytest.raises(CorruptPairingError, match="pool experiments"):
        judge(mixed, tasks=("A", "B"), repetitions=4)


def test_an_unknown_cost_or_success_is_refused_never_filled_or_left_out() -> None:
    clear = rectangle(varied(200, 180))
    for field_ in ("cost", "success"):
        broken_pair = Pair(replace(clear["T3"][0].baseline, **{field_: None}), clear["T3"][0].candidate)
        with pytest.raises(UnknownMeasurementError, match=f"1 of 12 pairs have an unknown {field_}"):
            judge({**clear, "T3": [broken_pair, *clear["T3"][1:]]})
        candidate_missing = Pair(clear["T3"][0].baseline, replace(clear["T3"][0].candidate, **{field_: None}))
        with pytest.raises(UnknownMeasurementError):
            judge({**clear, "T3": [candidate_missing, *clear["T3"][1:]]})


@pytest.mark.parametrize("change,message", [
    ({"route": "Resource"}, "route"), ({"route": None}, "route"), ({"margin": 0.1}, "exact fraction"),
    ({"margin": Fraction(0)}, "exact fraction"), ({"margin": Fraction(1)}, "exact fraction"), ({"margin": Fraction(-1, 10)}, "exact fraction"),
    ({"margin": 1}, "exact fraction"), ({"margin": True}, "exact fraction"), ({"tolerance": 0.1875}, "exact nonnegative"),
    ({"tolerance": Fraction(-1, 16)}, "exact nonnegative"), ({"tolerance": 3}, "exact nonnegative")])
def test_decide_refuses_a_bad_route_margin_or_tolerance(change: dict, message: str) -> None:
    arguments = {"route": "resource", "margin": RESOURCE_MARGIN, "tolerance": TOLERANCE, **change}
    with pytest.raises(ValueError, match=message):
        decide(rectangle(varied(200, 180)), tasks=TASKS24, repetitions=REPETITIONS, **arguments)


def test_a_zero_tolerance_and_a_tolerance_above_one_are_allowed() -> None:
    by_task = rectangle(varied(160, 180))
    zero, wide = (judge(by_task, "correctness", tolerance=tolerance).gates["nomination_cost"] for tolerance in exact(0, "3/2"))
    assert (zero.detail["tolerance"], zero.mean, zero.passes) == ("0", Fraction(-20, 10**4), False)
    assert (wide.detail["tolerance"], wide.mean, wide.passes) == ("3/2", Fraction(220, 10**4), True)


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


def test_the_label_is_the_classification_of_the_gates_on_random_studies() -> None:
    rng, labels = random.Random(5), set()
    for seed in range(80):
        by_task = study(seed, tasks=4, repetitions=6, success=rng.random(), candidate_success=rng.random(),
                        ratio=rng.choice([0.2, 0.7, 1.0, 1.1875, 1.5, 3.0]), spread=rng.choice([0.05, 0.4, 1.0]))
        for route in stats.ROUTES:
            decision = judge(by_task, route, tasks=list(by_task), repetitions=6)  # never raises DecisionFault
            gates = {name: clears(gate.mean, gate.squared_error, gate.errors, needs_spread=name.startswith("nomination")) for name, gate in decision.gates.items()}
            assert classify(route, nominate_success=gates["nomination_success"], nominate_cost=gates["nomination_cost"],
                            reject_success=gates["rejection_success"], reject_cost=gates["rejection_cost"]) == verdict(decision)
            labels.add((route, decision.label))
    assert labels == set(product(stats.ROUTES, stats.LABELS))


def test_a_decision_reports_its_tests_and_their_status_as_json_safe_values() -> None:
    reported = judge(rectangle(varied(200, 180))).as_dict()
    assert json.loads(json.dumps(reported, allow_nan=False)) == reported
    assert reported["route"] == "resource" and reported["label"] == "nominated"
    assert reported["guarantee"] == "approximate_error_by_simulation"
    assert reported["assumptions"] == {"complete_horizon": "verified", "pair_independence": "assumed", "error_rates": "simulated"}
    assert reported["coverage"] == {"tasks": 24, "pairs_per_task": 12, "pairs": 288}
    assert reported["success_margin"] == "1/10" and reported["cost_tolerance"] == "3/16"
    assert reported["success_difference"] == 0.0 and reported["cost_difference"] == -0.002
    assert set(reported["gates"]) == {"nomination_success", "nomination_cost", "rejection_success", "rejection_cost"}
    nomination, rejection = reported["gates"]["nomination_cost"], reported["gates"]["rejection_cost"]
    assert (nomination["kind"], nomination["required"], nomination["passes"]) == ("cost_improvement", "27/10", True)
    assert (rejection["kind"], rejection["required"], rejection["passes"]) == ("cost_increase", "3", False)
    assert nomination["metric"] == "usd_per_attempt" and nomination["mean_score"] == 0.002
    assert nomination["standard_error"] == pytest.approx(0.0005 / math.sqrt(264), rel=1e-12)
    assert nomination["statistic"] == pytest.approx(4 * math.sqrt(264), rel=1e-12) == -rejection["statistic"]
    assert reported["gates"]["nomination_success"]["tested_mean"] == "-1/10"
    constant = judge(rectangle(ties(0.02, 0.01))).as_dict()
    assert json.loads(json.dumps(constant, allow_nan=False)) == constant
    assert constant["gates"]["nomination_cost"]["statistic"] is None and constant["gates"]["nomination_cost"]["standard_error"] == 0.0


def stats_variant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str):
    """A copy of stats.py with one edit, imported under another name so its decision code hashes its own source."""
    source = Path(stats.__file__).read_text()
    assert source.count(old) == 1, old
    # A folder of its own: Python matches cached code by size and time, so an edit of the same length could load the variant before it.
    path = Path(tempfile.mkdtemp(dir=tmp_path)) / "stats_variant.py"
    path.write_text(source.replace(old, new))
    spec = importlib.util.spec_from_file_location("stats_variant", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "stats_variant", module)
    spec.loader.exec_module(module)
    return module


def test_the_rule_identity_binds_the_decision_source_and_every_constant() -> None:
    assert stats.RULE_SHA256 == sha256_text(canonical_json(stats.RULE))
    assert stats.RULE["decision_source_sha256"] == stats.source_digest(stats.DECISION_CODE)
    assert stats.RULE["standard_errors_required"] == {"nomination": "27/10", "rejection": "3"}
    assert stats.RULE["cost"]["metric"] == "usd_per_attempt" and set(stats.RULE["cost"]["scores"]) == set(stats.COST_SCORES)
    assert set(stats.RULE["contrasts"]) == set(stats.ROUTES)
    for name in stats.RULE:
        assert sha256_text(canonical_json({**stats.RULE, name: "changed"})) != stats.RULE_SHA256


@pytest.mark.parametrize("old,new", [
    ("NOMINATION_ERRORS = Fraction(27, 10)", "NOMINATION_ERRORS = Fraction(26, 10)"),
    ("REJECTION_ERRORS = Fraction(3)", "REJECTION_ERRORS = Fraction(2)"),
    ("mean * mean >= errors * errors * squared_error", "mean * mean > errors * errors * squared_error"),
    ("spread / ((repetitions - 1) * repetitions", "spread / (repetitions * repetitions"),
    ("scale = 1 + tolerance if", "scale = 1 if"),
    ("sign = 1 if kind in", "sign = -1 if kind in"),
    ("[sign * change - tested_mean for", "[sign * change + tested_mean for"),
    ("cost_scores(kind, panel.baseline_costs, panel.candidate_costs", "cost_scores(kind, panel.candidate_costs, panel.baseline_costs"),
    ("if reject_success:\n        return \"rejected\", SUCCESS_LOSS", "if reject_cost:\n        return \"rejected\", SUCCESS_LOSS"),
    ("return Fraction(repr(value))", "return Fraction(value)"),
    ("if set(by_task) != set(tasks):", "if False:"),
    ("(squared_error > 0 or not needs_spread)", "squared_error > 0"),
    ("-margin if resource else Fraction(0), nomination=True", "-margin, nomination=True"),
    ("needs_spread=nomination), detail)", "needs_spread=False), detail)"),
    ("errors = NOMINATION_ERRORS if nomination else REJECTION_ERRORS", "errors = REJECTION_ERRORS")])
def test_an_edit_to_the_decision_code_or_its_constants_is_another_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       old: str, new: str) -> None:
    assert stats_variant(tmp_path, monkeypatch, old, new).RULE_SHA256 != stats.RULE_SHA256
    assert stats_variant(tmp_path, monkeypatch, old, old).RULE_SHA256 == stats.RULE_SHA256  # the copy itself hashes the same


def test_the_diagnostics_and_task_outcomes_are_outside_the_rule_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for old, new in (('"label": "over the task effects; the tasks are not a random sample"', '"label": "changed"'),
                     ("return float(mean) / math.sqrt(squared_error) if squared_error else None", "return None"),
                     ('"baseline_mean_cost": statistics.mean(baseline_cost)', '"baseline_mean_cost": 0')):
        assert stats_variant(tmp_path, monkeypatch, old, new).RULE_SHA256 == stats.RULE_SHA256


def test_an_edit_to_a_gate_that_changes_a_label_is_another_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    panel = rectangle(varied(200, 200))  # no saving, so the cost test does not pass
    variant = stats_variant(tmp_path, monkeypatch, "clears(mean, squared_error, errors, needs_spread=nomination)",
                            "mean >= 0 and errors < 3")
    arguments = dict(route="resource", tasks=TASKS24, repetitions=REPETITIONS, margin=RESOURCE_MARGIN, tolerance=TOLERANCE)
    assert variant.decide(panel, **arguments).label != decide(panel, **arguments).label
    assert variant.RULE_SHA256 != stats.RULE_SHA256


def test_decide_does_not_call_the_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("the rule read a diagnostic")
    for name in ("diagnostics", "task_outcomes", "_clustered_se", "_mean_over_error", "_covariance_and_correlation"):
        monkeypatch.setattr(stats, name, forbidden)
    assert judge(rectangle(varied(200, 180))).label == "nominated"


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


def test_diagnostics_report_what_the_data_say_and_label_what_they_are() -> None:
    report = diagnostics(study(9, tasks=6), blocks=BLOCKS)
    assert set(report) == {"task_clustered_standard_error", "repetition_statistic", "pair_counts", "within_task_arm_dependence",
                           "time_blocks"}
    assert report["pair_counts"] == {f"T{task}": 8 for task in range(6)}
    assert "random sample" in report["task_clustered_standard_error"]["label"]
    assert [block["repetitions"] for block in report["time_blocks"]] == [[0, 1], [2, 3], [4, 5], [6, 7]]
    assert all(block["pairs"] == 12 for block in report["time_blocks"])
    assert set(report["within_task_arm_dependence"]["T0"]) == {"cost", "success"}
    assert report["task_clustered_standard_error"]["tasks"] == 6 and report["repetition_statistic"]["repetitions"] == 8
    assert "critical" not in json.dumps(report) and "minimum_detectable" not in json.dumps(report)


def test_undefined_diagnostics_stay_undefined() -> None:
    constant = {f"T{task}": pairs_of(f"T{task}", [{"cost": (1.0, 1.0), "success": (True, True)}] * 4) for task in range(3)}
    report = diagnostics(constant, blocks=((0, 1), (2, 3), (9, 10)))
    arm = report["within_task_arm_dependence"]["T0"]
    assert arm["cost"]["correlation"] is None and arm["success"]["correlation"] is None
    assert arm["cost"]["covariance"] == 0.0
    assert report["time_blocks"][2] == {"repetitions": [9, 10], "pairs": 0, "success_difference": None, "cost_difference": None}
    single = diagnostics({"A": pairs_of("A", [{"cost": (1.0, 2.0)}] * 2)}, blocks=((0,),))
    assert single["task_clustered_standard_error"]["cost_difference"] is None
    shorter = diagnostics({"A": pairs_of("A", [{"cost": (1.0, 2.0), "success": (True, False)}] * 2),
                           "B": pairs_of("B", [{"cost": (1.0, 2.0), "success": (True, False)}] * 2)}, blocks=((0, 1),))
    assert shorter["within_task_arm_dependence"]["A"]["cost"]["correlation"] is None


def cost_changes(**changes: Sequence[float]) -> dict:
    """Tasks whose pairs have these candidate-minus-baseline costs, repetition by repetition, and equal success."""
    return {task: pairs_of(task, [{"cost": (10.0, 10.0 + change)} for change in row]) for task, row in changes.items()}


def test_the_repetition_statistic_is_the_mean_of_the_repetition_differences_over_their_standard_error() -> None:
    # Per repetition over the two tasks: 1, 3, 3. Mean 7/3, sample variance 4/3, standard error sqrt(4/3 / 3) = 2/3, ratio 7/2.
    by_task = cost_changes(A=(1, 2, 3), B=(1, 4, 3))
    found = diagnostics(by_task, blocks=())["repetition_statistic"]
    assert (found["repetitions"], found["cost_difference"]) == (3, pytest.approx(3.5, rel=1e-12))
    assert found["success_difference"] is None  # success never differs, so it has no spread
    assert diagnostics(swapped(by_task), blocks=())["repetition_statistic"]["cost_difference"] == pytest.approx(-3.5, rel=1e-12)
    reordered = {task: pairs[::-1] for task, pairs in reversed(by_task.items())}
    assert diagnostics(reordered, blocks=())["repetition_statistic"] == found


def test_a_shift_of_whole_repetitions_shows_in_the_repetition_statistic() -> None:
    # Every task moves together, so the 24 tasks carry the information of one: the rule's statistic is sqrt(24) times too large.
    by_task = rectangle(lambda n: (0.02, (180 + 5 * (n % 12)) / 10000, True, True))
    rule = judge(by_task).gates["nomination_cost"].statistic
    assert judge(by_task).gates["rejection_cost"].statistic == -rule
    repetition = diagnostics(by_task, blocks=())["repetition_statistic"]["cost_difference"]
    assert abs(rule) == pytest.approx(math.sqrt(24) * abs(repetition), rel=1e-9)


def test_repetition_differences_equal_as_decimals_have_no_spread() -> None:
    by_task = {"A": pairs_of("A", [{"cost": (0.1, 0.3), "success": (True, True)}, {"cost": (0.0, 0.2), "success": (True, True)}])}
    assert diagnostics(by_task, blocks=())["repetition_statistic"]["cost_difference"] is None  # in binary the two differ


@pytest.mark.parametrize("changes", [
    {"A": (1,), "B": (3,)},  # one repetition has no spread
    {"A": (2, 2, 2), "B": (-7, -7, -7)},  # nothing varies between repetitions
    {"A": (1, 2, 3), "B": (3, 2, 1)}])  # the tasks vary, and their mean per repetition does not
def test_the_repetition_statistic_is_undefined_without_a_spread_between_repetitions(changes: dict) -> None:
    found = diagnostics(cost_changes(**changes), blocks=())["repetition_statistic"]
    assert found["cost_difference"] is None and found["success_difference"] is None and found["repetitions"] == len(changes["A"])
