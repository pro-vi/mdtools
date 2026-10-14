"""Exact H task-first/trial-second bootstrap compatibility checks and paired-estimation refusals."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import random
from typing import Sequence

import pytest

from bench.stats import (CorruptPairingError, InsufficientPairsError, Observation, Pair, UnknownMeasurementError,
                         equal_task_mean, equal_task_mean_difference, hierarchical_bootstrap_ci,
                         MismatchedTaskSetError, pair_observations, paired_differences, smoothed_discordance)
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
