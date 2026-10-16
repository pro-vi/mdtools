"""Exact H task-first/trial-second bootstrap compatibility checks, paired-estimation refusals and the fixed-horizon decision rule."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
import importlib.util
from itertools import product
import json
import math
from pathlib import Path
import random
import sys
from typing import Sequence

import pytest

from bench import stats
from bench.manifest import canonical_json, sha256_text
from bench.stats import (APPROVED_BOUNDED_METRIC, CAPPED_DEVELOPMENT_UTILITY, CorruptPairingError, CostSupport, DecisionFault, Gate,
                         InsufficientPairsError, Observation, Pair, UnknownMeasurementError, classify, cost_evidence, cost_scores,
                         decide, diagnostics, equal_task_mean, equal_task_mean_difference, evidence_text, hierarchical_bootstrap_ci,
                         MismatchedTaskSetError, pair_observations, paired_differences, receipt_amount, success_evidence, task_outcomes)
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
RESOURCE_MARGIN, CORRECTNESS_MARGIN, TOLERANCE = Fraction(1, 10), Fraction(1, 20), Fraction(3, 16)
CAP = Fraction(1, 10)
SUPPORT = CostSupport(CAPPED_DEVELOPMENT_UTILITY, CAP, APPROVED_BOUNDED_METRIC)
MARGINS = {"resource": RESOURCE_MARGIN, "correctness": CORRECTNESS_MARGIN}


def rectangle(pair_at, *, tasks: Sequence[str] = TASKS24, repetitions: int = 8, experiment: str = "experiment") -> dict:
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


def judge(by_task: dict, route: str = "resource", *, tasks: Sequence[str] = TASKS24, repetitions: int = 8,
          margin: Fraction | None = None, tolerance: Fraction = TOLERANCE, support: CostSupport | None = SUPPORT):
    return decide(by_task, route=route, tasks=tasks, repetitions=repetitions, margin=margin or MARGINS[route],
                  tolerance=tolerance, cost_support=support)


def ties(baseline_cost: float, candidate_cost: float, ok: bool = True):
    """Every pair has the same success in both arms and the given costs."""
    return lambda n: (baseline_cost, candidate_cost, ok, ok)


def test_the_exact_mixture_equals_an_independent_reference_computation() -> None:
    def reference(gains: int, losses: int, tie_count: int, mu0: Fraction) -> Fraction:
        products = []
        for j in range(1, 17):
            bet = Fraction(j, 16) / (1 + mu0)
            products.append((1 + bet * (1 - mu0)) ** gains * (1 + bet * (-1 - mu0)) ** losses * (1 + bet * (0 - mu0)) ** tie_count)
        return sum(products) / 16
    for mu0 in (Fraction(-1, 10), Fraction(-1, 20), Fraction(0), Fraction(1, 20), Fraction(1, 10), Fraction(-3, 7), Fraction(2, 3)):
        for counts in ((0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1), (5, 3, 7), (40, 20, 10), (0, 192, 0), (192, 0, 0), (0, 0, 192),
                       (113, 79, 0), (30, 2, 160)):
            assert success_evidence(*counts, mu0) == reference(*counts, mu0), (mu0, counts)


def test_the_sixteen_bets_are_averaged_not_maximized() -> None:
    def single(gains: int, losses: int, tie_count: int, mu0: Fraction, j: int) -> Fraction:
        bet = Fraction(j, 16) / (1 + mu0)
        return (1 + bet * (1 - mu0)) ** gains * (1 + bet * (-1 - mu0)) ** losses * (1 + bet * (0 - mu0)) ** tie_count
    mu0 = Fraction(-1, 10)
    singles = [single(40, 20, 10, mu0, j) for j in range(1, 17)]
    assert len(set(singles)) == 16 and max(singles) > sum(singles) / 16  # the maximum is a different, larger number
    assert success_evidence(40, 20, 10, mu0) == sum(singles) / 16 < max(singles)


def test_a_zero_factor_makes_its_product_zero_and_a_zero_count_makes_it_one() -> None:
    # A loss under the last bet at mean zero has factor exactly zero; with no losses that factor is raised to the zeroth power.
    assert success_evidence(0, 3, 0, Fraction(0)) == sum(Fraction(16 - j, 16) ** 3 for j in range(1, 16)) / 16
    assert success_evidence(3, 0, 0, Fraction(0)) == sum(Fraction(16 + j, 16) ** 3 for j in range(1, 17)) / 16
    assert success_evidence(0, 0, 0, Fraction(0)) == 1
    assert 0 < success_evidence(0, 192, 0, Fraction(0)) < Fraction(1, 10**5)
    assert cost_evidence([Fraction(-1)] + [Fraction(1)] * 191) == 0  # one zero factor, however large the rest: never an epsilon
    assert cost_evidence([Fraction(-1)] * 192) == 0 and cost_evidence([Fraction(0)] * 192) == 1


@pytest.mark.parametrize("bad", [(-1, 0, 0), (0, True, 0), (0, 0, 1.0), (0, 0, "1")])
def test_the_counts_must_be_nonnegative_integers(bad: tuple) -> None:
    with pytest.raises(ValueError, match="counts"):
        success_evidence(*bad, Fraction(0))


@pytest.mark.parametrize("mean", [-1, 1, Fraction(-1), Fraction(1), Fraction(3, 2), Fraction(-2), 0.0, -0.1, "0", None, True])
def test_the_tested_mean_is_an_exact_fraction_strictly_inside_the_range(mean: object) -> None:
    with pytest.raises(ValueError, match="tested mean"):
        success_evidence(1, 1, 1, mean)


def test_an_evidence_value_exactly_at_the_threshold_passes_and_one_hair_below_does_not() -> None:
    assert Gate("test", Fraction(200), 200, {}).passes and not Gate("test", Fraction(200) - Fraction(1, 10**40), 200, {}).passes
    assert Gate("test", Fraction(400), 400, {}).passes and not Gate("test", Fraction(399), 400, {}).passes
    # A real panel whose cost evidence is exactly 200: seven pairs of the largest saving (factor 2) and one factor 25/16. The
    # comparison is on exact fractions, so neither rounding nor an epsilon can move it across.
    def panel(candidate: float):
        return rectangle(lambda n: (0.1, candidate if n == 7 else 0.0, True, True), tasks=("A", "B"), repetitions=4)
    exact = judge(panel(0.04375), tasks=("A", "B"), repetitions=4)
    assert exact.gates["nomination_cost"].evidence == 200 and exact.gates["nomination_cost"].passes
    below = judge(panel(0.043751), tasks=("A", "B"), repetitions=4)
    assert below.gates["nomination_cost"].evidence < 200 and not below.gates["nomination_cost"].passes
    above = judge(panel(0.043749), tasks=("A", "B"), repetitions=4)
    assert above.gates["nomination_cost"].evidence > 200 and above.gates["nomination_cost"].passes


def test_cost_evidence_is_the_product_of_the_factors_not_a_power_of_their_mean() -> None:
    scores = [Fraction(1, 2)] * 4 + [Fraction(-1, 2)] * 4  # mean zero
    assert cost_evidence(scores) == Fraction(81, 256) and (1 + sum(scores) / 8) ** 8 == 1
    mixed = [Fraction(1, 10), Fraction(-1, 5), Fraction(3, 10), Fraction(0), Fraction(-9, 10)]
    assert cost_evidence(mixed) == math.prod(1 + score for score in mixed) < (1 + sum(mixed) / 5) ** 5
    assert cost_evidence([Fraction(1)] * 8) == 256 and cost_evidence([Fraction(1, 10)] * 3) == Fraction(11, 10) ** 3
    for bad in ([], [0.5], [Fraction(-11, 10)], [Fraction(1, 2), 1]):
        with pytest.raises(ValueError, match="cost scores"):
            cost_evidence(bad)


def test_receipt_amounts_are_the_decimals_written_not_the_binary_float() -> None:
    assert receipt_amount(0.1) == Fraction(1, 10) != Fraction(0.1)
    assert receipt_amount(0.031712300000000006) == Fraction(31712300000000006, 10**18)
    assert receipt_amount(1e-05) == Fraction(1, 100000) and receipt_amount(0.0) == 0 and receipt_amount(3) == 3
    assert receipt_amount(1.5e20) == 15 * 10**19
    for bad in (True, "0.1", Decimal("0.1"), None):
        with pytest.raises(TypeError):
            receipt_amount(bad)


def test_cost_scores_have_the_signs_and_denominators_the_four_tests_name() -> None:
    cap, baseline, candidate = Fraction(1, 10), [Fraction(4, 100)], [Fraction(3, 100)]
    assert cost_scores("cost_improvement", baseline, candidate, cap=cap, tolerance=TOLERANCE) == [Fraction(1, 10)]
    assert cost_scores("cost_increase", baseline, candidate, cap=cap, tolerance=TOLERANCE) == [Fraction(-1, 10)]
    assert cost_scores("cost_improvement", candidate, baseline, cap=cap, tolerance=TOLERANCE) == [Fraction(-1, 10)]  # arms swapped
    exactly_at_tolerance = [Fraction(4, 100) * Fraction(19, 16)]
    assert cost_scores("cost_tolerance", baseline, exactly_at_tolerance, cap=cap, tolerance=TOLERANCE) == [0]
    assert cost_scores("cost_excess", baseline, exactly_at_tolerance, cap=cap, tolerance=TOLERANCE) == [0]
    assert cost_scores("cost_tolerance", baseline, baseline, cap=cap, tolerance=TOLERANCE) == [Fraction(4, 100) * Fraction(3, 16) / cap]
    assert cost_scores("cost_excess", baseline, [Fraction(5, 100)], cap=cap, tolerance=TOLERANCE) == [
        (Fraction(5, 100) - Fraction(19, 16) * Fraction(4, 100)) / (Fraction(19, 16) * cap)]
    with pytest.raises(ValueError, match="cost score"):
        cost_scores("cost_mean", baseline, candidate, cap=cap, tolerance=TOLERANCE)


def test_every_score_is_at_least_minus_one_once_costs_are_capped() -> None:
    amounts = [Fraction(0), Fraction(1, 100), Fraction(1, 10), Fraction(11, 100), Fraction(3, 10), Fraction(50), Fraction(10**6)]
    for kind in stats.COST_SCORES:
        scores = cost_scores(kind, [b for b in amounts for _ in amounts], [c for _ in amounts for c in amounts], cap=CAP, tolerance=TOLERANCE)
        assert min(scores) >= -1 and max(scores) <= 2
        assert cost_evidence(scores[:1]) >= 0


def test_a_cost_above_the_cap_counts_as_the_cap_and_changes_no_raw_total() -> None:
    # An attempt may cost more than its allowance (a receipt of .11 under a .10 allowance is complete evidence): the raw
    # difference keeps every cent, the capped score the tests read does not.
    by_task = rectangle(ties(0.12, 0.11))
    decision = judge(by_task)
    assert decision.cost_difference == Fraction(-1, 100) and decision.capped_cost_difference == 0
    assert decision.gates["nomination_cost"].evidence == 1 and decision.gates["rejection_cost"].evidence == 1
    report = decision.as_dict()
    assert report["cost_difference"] == -0.01 and report["capped_cost_difference"] == 0.0
    cheaper = judge(rectangle(ties(0.12, 0.09)))  # below the cap the saving is counted: .12 is capped to .10, .09 stays
    assert cheaper.cost_difference == Fraction(-3, 100) and cheaper.capped_cost_difference == Fraction(-1, 100)


# Two null panels on which a rule built on an estimated mean, an estimated variance and a normal limit nominates too often:
# about .67% of the time (more than .005) on the first, and on the second whenever its rare expensive attempt is not observed.
def test_every_pair_discordant_at_the_boundary_has_null_nomination_probability_below_alpha() -> None:
    rng = random.Random(7)
    costs = [(0.01, 0.005 + rng.uniform(-1e-5, 1e-5)) for _ in range(192)]  # the cost endpoint is strongly favourable
    def panel(gains: int) -> dict:
        outcomes = [(False, True)] * gains + [(True, False)] * (192 - gains)
        return rectangle(lambda n: (*costs[n], *outcomes[n]))
    nominated = [gains for gains in range(193) if judge(panel(gains)).label == "nominated"]
    # True mean difference is exactly -0.10: P(candidate-only success) = .45 and P(baseline-only success) = .55 in every pair.
    probability = sum(Fraction(math.comb(192, k) * 9**k * 11 ** (192 - k), 20**192) for k in nominated)
    assert probability < Fraction(1, 200)
    assert nominated == list(range(113, 193))
    assert float(probability) == pytest.approx(0.0000797031917896, rel=1e-12)
    for gains in (0, 100, 192):  # the success test alone decided each of these, not the cost test
        assert judge(panel(gains)).gates["nomination_cost"].passes and judge(panel(gains)).cost_difference < 0


def test_a_zero_saving_candidate_is_not_nominated_when_its_rare_expensive_run_goes_unobserved() -> None:
    rng = random.Random(7)
    for _ in range(192):  # skip the first panel's draws, so this panel's noise does not repeat it
        rng.uniform(-1e-5, 1e-5)
    # Baseline .01; candidate .0098 plus noise, with a rare run at .0298 that raises its true mean to the baseline's. With
    # probability .99 ** 192 = .145 no rare run is observed, and a normal limit on the sample trusts the thin tail.
    costs = [(0.01, 0.0098 + rng.uniform(-1e-5, 1e-5)) for _ in range(192)]
    decision = judge(rectangle(lambda n: (*costs[n], True, True)))
    assert decision.label != "nominated" and (decision.label, decision.reason) == ("inconclusive", stats.NOT_ESTABLISHED)
    evidence = decision.gates["nomination_cost"].evidence
    assert 1.4 < evidence < 1.5 and not decision.gates["nomination_cost"].passes  # nowhere near 200
    favourable = judge(rectangle(ties(0.01, 0.0098 - 1e-5))).gates["nomination_cost"].evidence  # the most favourable noise there is
    assert float(favourable) == pytest.approx(1.495973599153734, rel=1e-12) and favourable < 1.5
    rare = [(0.01, 0.0298) if n == 17 else costs[n] for n in range(192)]  # observing the rare run only lowers the evidence
    assert judge(rectangle(lambda n: (*rare[n], True, True))).gates["nomination_cost"].evidence < evidence


def test_the_all_ties_panel_and_the_loss_budget_of_each_margin() -> None:
    def passes(gains: int, losses: int, mean: Fraction) -> bool:
        return success_evidence(gains, losses, 192 - gains - losses, mean) >= 200
    assert passes(0, 0, Fraction(-1, 10)) and passes(0, 0, Fraction(-1, 20)) and not passes(0, 0, Fraction(0))
    assert not passes(0, 1, Fraction(-1, 20)) and passes(1, 1, Fraction(-1, 20))
    assert max(losses for losses in range(193) if passes(0, losses, Fraction(-1, 10))) == 6
    assert min(gains for gains in range(193) if passes(gains, 0, Fraction(0))) == 10
    for mean in (Fraction(-1, 10), Fraction(-1, 20), Fraction(0)):  # more gains never hurt and more losses never help
        for losses in range(0, 40, 3):
            row = [passes(gains, losses, mean) for gains in range(193 - losses)]
            assert row == sorted(row)


def test_a_deterministic_panel_whose_mean_is_at_the_null_never_reaches_even_one() -> None:
    # By the arithmetic-geometric mean inequality every single bet is at most one when the sample mean is at most mu0.
    for mean in (Fraction(-1, 10), Fraction(-1, 20), Fraction(0), Fraction(1, 20), Fraction(1, 10)):
        for gains in range(193):
            for losses in range(193 - gains):
                if Fraction(gains - losses, 192) <= mean:
                    assert success_evidence(gains, losses, 192 - gains - losses, mean) <= 1


def outcome_distribution(laws: Sequence[tuple[Fraction, Fraction]]) -> dict:
    """The exact distribution of (gains, losses) of independent pairs with these (P(gain), P(loss)); a tie takes the rest."""
    distribution = {(0, 0): Fraction(1)}
    for gain, loss in laws:
        step: dict = {}
        for (gains, losses), probability in distribution.items():
            for key, weight in (((gains + 1, losses), gain), ((gains, losses + 1), loss), ((gains, losses), 1 - gain - loss)):
                step[key] = step.get(key, 0) + probability * weight
        distribution = step
    return distribution


def null_laws(mean: Fraction) -> dict[str, list]:
    """Independent but different pair laws, as (P(gain), P(loss)), whose expected X averages exactly `mean`: the boundary of the
    null, in four shapes. Two of them put opposite means on different tasks, and one is deterministic with many ties."""
    deterministic = {Fraction(-1, 10): (3, 5, 12), Fraction(-1, 20): (4, 5, 11), Fraction(0): (5, 5, 10)}[mean]
    one, zero = Fraction(1), Fraction(0)
    return {
        "identical pairs": [(mean + Fraction(1, 5), Fraction(1, 5))] * 12,
        "opposite means": [(Fraction(1, 2), zero)] * 6 + [(zero, Fraction(1, 2) - 2 * mean)] * 6,
        "strongly different means": [(Fraction(9, 10), zero)] * 4 + [(zero, (Fraction(18, 5) - 12 * mean) / 8)] * 8,
        "deterministic with ties": [(one, zero)] * deterministic[0] + [(zero, one)] * deterministic[1] + [(zero, zero)] * deterministic[2]}


def test_enumerated_heterogeneous_nulls_never_have_expected_evidence_above_one() -> None:
    checked = 0
    tests = {"resource non-inferiority": (Fraction(-1, 10), lambda g, l, t: success_evidence(g, l, t, Fraction(-1, 10))),
             "five-point non-inferiority": (Fraction(-1, 20), lambda g, l, t: success_evidence(g, l, t, Fraction(-1, 20))),
             "superiority": (Fraction(0), lambda g, l, t: success_evidence(g, l, t, Fraction(0))),
             "resource rejection": (Fraction(-1, 10), lambda g, l, t: success_evidence(l, g, t, Fraction(1, 10))),
             "correctness rejection": (Fraction(-1, 20), lambda g, l, t: success_evidence(l, g, t, Fraction(1, 20)))}
    for name, (mean, evidence) in tests.items():
        for shape, laws in null_laws(mean).items():
            assert sum(gain - loss for gain, loss in laws) / len(laws) == mean, (name, shape)
            distribution = outcome_distribution(laws)
            assert sum(distribution.values()) == 1 and all(p >= 0 for p in distribution.values())
            expected = sum(p * evidence(g, l, len(laws) - g - l) for (g, l), p in distribution.items())
            assert expected <= 1, (name, shape, float(expected))
            if shape == "identical pairs":
                assert expected == 1  # independent identical pairs on the boundary make the bound tight, not merely true
            for threshold in (2, 4, 8, 16):  # Markov's inequality, read off the exact distribution
                reaching = sum(p for (g, l), p in distribution.items() if evidence(g, l, len(laws) - g - l) >= threshold)
                assert reaching <= Fraction(1, threshold), (name, shape, threshold)
            checked += 1
    assert checked == 20


def test_a_true_effect_inside_the_alternative_has_expected_evidence_above_one() -> None:
    laws = [(Fraction(4, 10), Fraction(1, 10))] * 12  # mean +0.3, far from the boundary -1/10
    distribution = outcome_distribution(laws)
    expected = sum(probability * success_evidence(g, l, 12 - g - l, Fraction(-1, 10)) for (g, l), probability in distribution.items())
    assert expected > 10


def pair_laws(*groups: tuple[int, list]) -> list:
    """Per-pair laws as lists of (value, probability): `groups` repeat a law count times."""
    return [law for count, law in groups for _ in range(count)]


def enumerate_expectation(laws: Sequence[Sequence[tuple[Fraction, Fraction]]], evidence) -> tuple[Fraction, dict]:
    """E[evidence] and the exact distribution of evidence values over independent pairs with these (score, probability) laws."""
    expected, values = Fraction(0), {}
    for combination in product(*laws):
        probability = math.prod(weight for _, weight in combination)
        value = evidence([score for score, _ in combination])
        expected += probability * value
        values[value] = values.get(value, 0) + probability
    return expected, values


def test_enumerated_cost_nulls_with_opposite_task_means_stay_at_or_below_one() -> None:
    gamble = [(Fraction(1), Fraction(1, 4)), (Fraction(-1, 3), Fraction(3, 4))]  # mean 0
    reverse = [(Fraction(-1), Fraction(1, 10)), (Fraction(1, 9), Fraction(9, 10))]  # mean 0
    rich, poor = [(Fraction(1, 2), Fraction(1))], [(Fraction(-1), Fraction(1, 2)), (Fraction(0), Fraction(1, 2))]  # mean +1/2, -1/2
    wild = [(Fraction(-1), Fraction(1, 2)), (Fraction(1, 5), Fraction(1, 2))]  # mean -2/5
    cases = {"mean zero gambles": pair_laws((4, gamble), (4, reverse)),
             "opposite means with a zero factor": pair_laws((4, rich), (4, poor)),
             "ties and opposite means": pair_laws((3, rich), (2, [(Fraction(0), Fraction(1))]), (3, poor)),
             "one favourable pair among unfavourable": pair_laws((1, [(Fraction(1), Fraction(1))]), (7, [(Fraction(-1, 7), Fraction(1))])),
             "unfavourable on the whole": pair_laws((4, wild), (4, [(Fraction(0), Fraction(1))]))}
    for name, laws in cases.items():
        mean = sum(sum(score * weight for score, weight in law) for law in laws) / len(laws)
        assert mean <= 0, name
        expected, values = enumerate_expectation(laws, cost_evidence)
        assert expected <= 1, (name, float(expected))
        for threshold in (2, 4, 8, 16):
            assert sum(p for value, p in values.items() if value >= threshold) <= Fraction(1, threshold), (name, threshold)


def test_strong_dependence_between_success_and_cost_cannot_raise_the_joint_pass_probability() -> None:
    # In every pair a candidate-only success comes with a saving and a baseline-only success with a cost rise, so the two
    # endpoints are as dependent as they can be. The endpoint whose null holds passes with probability at most 1/threshold
    # however the other behaves, and passing both is no more likely than passing it.
    def joint(gain: Fraction, loss: Fraction) -> list:
        return [((1, Fraction(1, 2)), gain), ((-1, Fraction(-1, 2)), loss), ((0, Fraction(0)), 1 - gain - loss)]
    # success on its boundary (mean X = -1/10); the cost endpoint is then unfavourable on average
    on_success_boundary = [joint(Fraction(1, 10), Fraction(1, 5)), joint(Fraction(1, 5), Fraction(3, 10)), joint(Fraction(0), Fraction(1, 10))] * 3
    # cost on its boundary (mean saving 0, hence mean X = 0); success is then comfortably above -1/10
    on_cost_boundary = [joint(Fraction(1, 5), Fraction(1, 5)), joint(Fraction(1, 10), Fraction(1, 10)), joint(Fraction(3, 10), Fraction(3, 10))] * 3
    for laws, null_mean_x, at_null in ((on_success_boundary, Fraction(-1, 10), 1), (on_cost_boundary, Fraction(0), 2)):
        assert sum(sum(outcome[0] * weight for outcome, weight in law) for law in laws) / len(laws) == null_mean_x
        reached = {2: [Fraction(0)] * 3, 4: [Fraction(0)] * 3, 8: [Fraction(0)] * 3}  # threshold -> (both, success, cost)
        for combination in product(*laws):
            probability = math.prod(weight for _, weight in combination)
            gains = sum(outcome[0] == 1 for outcome, _ in combination)
            losses = sum(outcome[0] == -1 for outcome, _ in combination)
            success = success_evidence(gains, losses, len(laws) - gains - losses, Fraction(-1, 10))
            cost = cost_evidence([Fraction(outcome[1]) for outcome, _ in combination])
            for threshold, found in reached.items():
                found[0] += probability * (success >= threshold and cost >= threshold)
                found[1] += probability * (success >= threshold)
                found[2] += probability * (cost >= threshold)
        for threshold, found in reached.items():
            assert found[at_null] <= Fraction(1, threshold), threshold
            assert found[0] <= found[at_null]


def test_the_resource_route_nominates_a_clear_saving_with_success_unchanged() -> None:
    decision = judge(rectangle(ties(0.02, 0.01)))  # a halved cost, capped score +0.1 per pair: evidence 1.1 ** 192
    assert (decision.label, decision.reason) == ("nominated", stats.RESOURCE_ESTABLISHED)
    assert decision.guarantee == stats.GUARANTEE
    assert decision.gates["nomination_success"].kind == "non_inferiority" and decision.gates["nomination_success"].passes
    assert decision.gates["nomination_cost"].evidence == Fraction(11, 10) ** 192 and decision.gates["nomination_cost"].passes
    assert not decision.gates["rejection_success"].passes and not decision.gates["rejection_cost"].passes
    assert (decision.success_difference, decision.cost_difference, decision.capped_cost_difference) == (0, Fraction(-1, 100), Fraction(-1, 100))
    other = judge(rectangle(ties(0.02, 0.01)), "correctness")  # success unchanged is not a gain; the saving is within the tolerance
    assert (other.label, other.reason) == ("inconclusive", stats.NOT_ESTABLISHED)
    assert other.gates["nomination_success"].kind == "superiority" and not other.gates["nomination_success"].passes
    assert other.gates["nomination_cost"].kind == "cost_tolerance" and other.gates["nomination_cost"].passes


def test_the_correctness_route_nominates_a_gain_at_a_cost_inside_the_tolerance() -> None:
    gain = lambda n: (0.02, 0.02, n % 4 != 0, True)  # one pair in four is a candidate-only success: 48 gains, 144 ties
    decision = judge(rectangle(gain), "correctness")
    assert (decision.label, decision.reason) == ("nominated", stats.CORRECTNESS_ESTABLISHED)
    assert decision.gates["nomination_cost"].evidence == (1 + Fraction(3, 16) * Fraction(1, 5)) ** 192  # b = c = .02: score .0375
    dearer = judge(rectangle(lambda n: (0.02, 0.025, n % 4 != 0, True)), "correctness")  # c = 1.25 b: beyond 1.1875 b
    assert dearer.label != "nominated" and dearer.gates["nomination_success"].passes and not dearer.gates["nomination_cost"].passes


def test_a_supported_cost_increase_rejects_the_resource_route_and_a_small_unsupported_one_does_not() -> None:
    assert (judge(rectangle(ties(0.02, 0.03))).label, judge(rectangle(ties(0.02, 0.03))).reason) == ("rejected", stats.COST_INCREASE)
    twenty = judge(rectangle(ties(0.02, 0.024)))  # +20%: score +.04, evidence 1.04 ** 192 is about 1860
    assert twenty.gates["rejection_cost"].passes and twenty.reason == stats.COST_INCREASE
    ten = judge(rectangle(ties(0.02, 0.022)))  # +10%: score +.02, evidence 1.02 ** 192 is about 45: a rise, not a supported one
    assert not ten.gates["rejection_cost"].passes and (ten.label, ten.reason) == ("inconclusive", stats.NOT_ESTABLISHED)
    same = judge(rectangle(ties(0.02, 0.02)))
    assert same.gates["rejection_cost"].evidence == 1 and same.gates["nomination_cost"].evidence == 1 and same.label == "inconclusive"
    for route in stats.ROUTES:  # a saving never rejects, and the rejection component is a different test from the nomination
        saving = judge(rectangle(ties(0.02, 0.01)), route)
        assert not saving.gates["rejection_cost"].passes and saving.label != "rejected"
        assert saving.gates["rejection_cost"].kind == ("cost_increase" if route == "resource" else "cost_excess")


def test_a_cost_beyond_the_tolerance_rejects_the_correctness_route_and_a_cost_at_the_tolerance_does_not() -> None:
    beyond = judge(rectangle(ties(0.02, 0.03)), "correctness")
    assert (beyond.label, beyond.reason) == ("rejected", stats.COST_BEYOND_TOLERANCE) and beyond.gates["rejection_cost"].passes
    at = judge(rectangle(ties(0.02, 0.02375)), "correctness")  # exactly 1.1875 * baseline: both scores are zero
    assert at.gates["nomination_cost"].evidence == 1 and at.gates["rejection_cost"].evidence == 1
    assert (at.label, at.reason) == ("inconclusive", stats.NOT_ESTABLISHED)
    inside = judge(rectangle(ties(0.02, 0.02)), "correctness")  # a cost inside the tolerance nominates nothing without a gain
    assert inside.gates["nomination_cost"].passes and inside.label == "inconclusive" and not inside.gates["rejection_cost"].passes
    just = judge(rectangle(ties(0.02, 0.024)), "correctness")  # 1.2 * baseline is beyond the tolerance but too little evidence
    assert just.gates["rejection_cost"].evidence > 1 and not just.gates["rejection_cost"].passes and just.label == "inconclusive"
    assert stats.COST_BEYOND_TOLERANCE != stats.COST_INCREASE


def broken(tasks: int):
    """The candidate fails every repetition of the first `tasks` tasks that the baseline passes; the rest are ties."""
    return lambda n: (0.02, 0.01, True, n >= tasks * 8)


@pytest.mark.parametrize("route,margin", [("resource", RESOURCE_MARGIN), ("correctness", CORRECTNESS_MARGIN)])
def test_a_supported_success_loss_beyond_the_margin_rejects_whatever_the_cost_does(route: str, margin: Fraction) -> None:
    decision = judge(rectangle(broken(6)), route)  # 48 of 192 pairs lost: mean -0.25, and the cost is halved
    assert (decision.label, decision.reason) == ("rejected", stats.SUCCESS_LOSS)
    assert decision.gates["rejection_success"].passes and decision.gates["nomination_cost"].passes
    assert decision.gates["rejection_success"].detail["tested_mean"] == str(margin)
    assert decision.gates["rejection_success"].detail["variable"] == "baseline_minus_candidate"
    assert decision.gates["rejection_success"].detail["gain_pairs"] == 48 and decision.gates["rejection_success"].detail["loss_pairs"] == 0
    both = judge(rectangle(lambda n: (0.02, 0.04, True, n >= 48)), route)  # a loss and a cost rise: success takes precedence
    assert (both.label, both.reason) == ("rejected", stats.SUCCESS_LOSS)
    assert both.gates["rejection_success"].passes and both.gates["rejection_cost"].passes  # and both outcomes stay visible


def test_a_loss_inside_the_margin_is_not_rejected_and_each_route_reads_its_own_margin() -> None:
    small = judge(rectangle(broken(1)), "correctness")  # 8 of 192 lost: mean -4.2 points, inside both margins
    assert small.gates["rejection_success"].evidence < 400 and small.label != "rejected"
    four = rectangle(broken(4))  # 32 of 192 lost: mean -16.7 points
    five, ten = judge(four, "correctness"), judge(four, "resource")
    assert (five.label, five.reason) == ("rejected", stats.SUCCESS_LOSS)  # the five-point margin has 57421 against 400
    assert ten.gates["rejection_success"].evidence < five.gates["rejection_success"].evidence
    assert not ten.gates["rejection_success"].passes and ten.label != "rejected"  # the ten-point margin has about 33 against 400
    assert judge(rectangle(broken(5)), "resource").label == "rejected"  # 40 lost: about 3090
    only_five = judge(rectangle(broken(3)), "correctness")  # 24 lost: evidence about 380, one step short of 400
    assert 300 < only_five.gates["rejection_success"].evidence < 400 and only_five.label != "rejected"


def test_a_missing_or_unapproved_cost_support_never_nominates() -> None:
    clear = rectangle(ties(0.02, 0.01))
    assert judge(clear).label == "nominated"
    for support in (None, CostSupport(CAPPED_DEVELOPMENT_UTILITY, CAP, "unreviewed")):
        for route in stats.ROUTES:
            decision = judge(clear, route, support=support)
            assert (decision.label, decision.reason) == ("inconclusive", stats.COST_SUPPORT_NOT_ESTABLISHED)
            assert decision.gates["nomination_cost"] is None and decision.gates["rejection_cost"] is None
            assert decision.capped_cost_difference is None and decision.guarantee == stats.EXPLORATORY
            assert decision.gates["nomination_success"] is not None and decision.cost_difference == Fraction(-1, 100)
    lost = judge(rectangle(broken(6)), support=None)  # a supported success loss is still a rejection without cost support
    assert (lost.label, lost.reason) == ("rejected", stats.SUCCESS_LOSS)
    report = judge(clear, support=None).as_dict()
    assert report["guarantee"] == "exploratory mechanism diagnostic; not nomination-eligible" and report["cost_support"] is None
    assert report["gates"]["nomination_cost"] is None and report["capped_cost_difference"] is None
    assert report["assumptions"] == {"complete_horizon": "verified", "pair_independence": "assumed",
                                     "bounded_cost_support": "not_established"}
    assert judge(clear).as_dict()["assumptions"]["bounded_cost_support"] == "approved"


def test_the_cost_support_is_checked_and_never_inferred() -> None:
    assert SUPPORT.approved and not CostSupport(CAPPED_DEVELOPMENT_UTILITY, CAP, "unreviewed").approved
    assert SUPPORT.as_dict() == {"metric": "capped_development_utility", "cap_usd": "1/10", "provenance": "approved_bounded_metric"}
    for bad in (dict(metric="raw_mean_dollars"), dict(cap=0.1), dict(cap=Fraction(0)), dict(cap=Fraction(-1, 10)), dict(cap=1)):
        with pytest.raises(ValueError):
            CostSupport(**{"metric": CAPPED_DEVELOPMENT_UTILITY, "cap": CAP, "provenance": APPROVED_BOUNDED_METRIC, **bad})
    with pytest.raises(RecordIntegrityError):
        CostSupport(CAPPED_DEVELOPMENT_UTILITY, CAP, "")
    with pytest.raises(TypeError):  # there is no default cap: not from an attempt allowance, not from the largest cost seen
        decide(rectangle(ties(0.02, 0.01)), route="resource", tasks=TASKS24, repetitions=8, margin=RESOURCE_MARGIN, tolerance=TOLERANCE)
    with pytest.raises(ValueError, match="cost support"):
        judge(rectangle(ties(0.02, 0.01)), support=0.1)


def test_swapping_the_arms_swaps_the_direction_of_every_cost_test() -> None:
    cheaper, dearer = rectangle(ties(0.02, 0.01)), rectangle(ties(0.01, 0.02))
    assert judge(cheaper).label == "nominated" and (judge(dearer).label, judge(dearer).reason) == ("rejected", stats.COST_INCREASE)
    assert judge(cheaper).gates["nomination_cost"].evidence == judge(dearer).gates["rejection_cost"].evidence == Fraction(11, 10) ** 192
    assert judge(dearer).gates["nomination_cost"].evidence == judge(cheaper).gates["rejection_cost"].evidence == Fraction(9, 10) ** 192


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
    (True, None, False, None, "resource", ("inconclusive", "cost_support_not_established")),
    (False, None, False, None, "correctness", ("inconclusive", "cost_support_not_established")),
    (False, None, True, None, "resource", ("rejected", "success_loss_beyond_margin")),
]


@pytest.mark.parametrize("nominate_success,nominate_cost,reject_success,reject_cost,route,expected", CLASSIFY_TABLE)
def test_classification_table(nominate_success: bool, nominate_cost: bool | None, reject_success: bool, reject_cost: bool | None,
                              route: str, expected: tuple) -> None:
    assert classify(route, nominate_success=nominate_success, nominate_cost=nominate_cost, reject_success=reject_success,
                    reject_cost=reject_cost) == expected
    assert expected[0] in stats.LABELS and expected[1] in stats.REASONS


def test_every_reason_and_label_is_in_the_one_vocabulary() -> None:
    given = {classify(route, nominate_success=a, nominate_cost=b, reject_success=c, reject_cost=d)[1]
             for route in stats.ROUTES for a in (True, False) for b in (True, False, None) for c in (True, False)
             for d in ((True, False) if b is not None else (None,)) if not (a and c) and not (b and d)}
    assert given == set(stats.REASONS) and len(set(stats.REASONS)) == len(stats.REASONS) == 7
    assert stats.ROUTES == ("resource", "correctness") and stats.LABELS == ("nominated", "rejected", "inconclusive")


def test_a_nomination_and_a_rejection_of_one_quantity_is_a_fault_not_an_ordering() -> None:
    for arguments in (dict(nominate_success=True, nominate_cost=True, reject_success=True, reject_cost=False),
                      dict(nominate_success=True, nominate_cost=True, reject_success=False, reject_cost=True),
                      dict(nominate_success=True, nominate_cost=False, reject_success=True, reject_cost=False)):
        for route in stats.ROUTES:
            with pytest.raises(DecisionFault):
                classify(route, **arguments)
    with pytest.raises(ValueError, match="both given or both missing"):
        classify("resource", nominate_success=True, nominate_cost=True, reject_success=False, reject_cost=None)
    with pytest.raises(ValueError, match="route"):
        classify("both", nominate_success=True, nominate_cost=True, reject_success=False, reject_cost=False)


def test_decide_raises_when_its_own_tests_contradict_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stats, "success_evidence", lambda *args: Fraction(10**9))  # a broken test that passes in both directions
    with pytest.raises(DecisionFault):
        judge(rectangle(ties(0.02, 0.01)))


def test_success_nomination_and_rejection_are_never_both_true_for_any_counts_of_the_real_panel() -> None:
    for route, nominate_mean, reject_mean in (("resource", Fraction(-1, 10), Fraction(1, 10)),
                                              ("correctness", Fraction(0), Fraction(1, 20))):
        both = 0
        for gains in range(193):
            for losses in range(193 - gains):
                ties_ = 192 - gains - losses
                both += (success_evidence(gains, losses, ties_, nominate_mean) >= 200 and
                         success_evidence(losses, gains, ties_, reject_mean) >= 400)
        assert both == 0, route


def test_cost_nomination_and_rejection_evidence_multiply_to_at_most_a_small_constant() -> None:
    rng = random.Random(11)
    for _ in range(60):
        baseline = [Fraction(rng.randint(0, 150), 1000) for _ in range(192)]
        candidate = [Fraction(rng.randint(0, 150), 1000) for _ in range(192)]
        for nominate, reject, bound in (("cost_improvement", "cost_increase", 1), ("cost_tolerance", "cost_excess", 5)):
            product_ = (cost_evidence(cost_scores(nominate, baseline, candidate, cap=CAP, tolerance=TOLERANCE)) *
                        cost_evidence(cost_scores(reject, baseline, candidate, cap=CAP, tolerance=TOLERANCE)))
            assert product_ <= bound < 200 * 400


def test_a_partial_horizon_cannot_pass() -> None:
    clear = rectangle(ties(0.02, 0.01))
    with pytest.raises(CorruptPairingError, match="frozen 8 repetitions"):  # seven of eight repetitions of one task
        judge({**clear, "T5": clear["T5"][:7]})
    with pytest.raises(CorruptPairingError, match="frozen 8 repetitions"):  # the schedule stopped early: every task has four
        judge({task: pairs[:4] for task, pairs in clear.items()})
    with pytest.raises(CorruptPairingError, match="frozen 8 repetitions"):  # more than the horizon is no better
        judge({**clear, "T5": clear["T5"] + clear["T6"][:1]})
    with pytest.raises(CorruptPairingError, match="frozen 8 repetitions"):  # right count, wrong repetitions
        judge({**clear, "T5": [Pair(replace(p.baseline, repetition=n + 1), replace(p.candidate, repetition=n + 1))
                              for n, p in enumerate(clear["T5"])]})
    with pytest.raises(CorruptPairingError, match="frozen tasks"):  # a dropped task
        judge({task: pairs for task, pairs in clear.items() if task != "T24"})
    with pytest.raises(CorruptPairingError, match="frozen tasks"):  # an extra task
        judge({**clear, "T25": [Pair(replace(p.baseline, task="T25"), replace(p.candidate, task="T25")) for p in clear["T1"]]})
    with pytest.raises(CorruptPairingError, match="another task"):
        judge({**clear, "T5": [clear["T6"][0], *clear["T5"][1:]]})
    for bad in (0, -1, True, 8.0, "8"):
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
    clear = rectangle(ties(0.02, 0.01))
    for field_ in ("cost", "success"):
        broken_pair = Pair(replace(clear["T3"][0].baseline, **{field_: None}), clear["T3"][0].candidate)
        with pytest.raises(UnknownMeasurementError, match=f"1 of 8 pairs have an unknown {field_}"):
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
        decide(rectangle(ties(0.02, 0.01)), tasks=TASKS24, repetitions=8, cost_support=SUPPORT, **arguments)


def test_a_zero_tolerance_and_a_tolerance_above_one_are_allowed() -> None:
    clear = rectangle(ties(0.02, 0.01))
    assert judge(clear, "correctness", tolerance=Fraction(0)).gates["nomination_cost"].detail["tolerance"] == "0"
    assert judge(clear, "correctness", tolerance=Fraction(3, 2)).gates["nomination_cost"].passes


def test_a_nomination_needs_both_endpoints_and_neither_alone_is_enough() -> None:
    success_only = judge(rectangle(ties(0.02, 0.02)))
    assert success_only.gates["nomination_success"].passes and not success_only.gates["nomination_cost"].passes
    assert success_only.label == "inconclusive"
    cost_only = judge(rectangle(lambda n: (0.02, 0.01, True, n >= 40)))  # 40 of 192 pairs lose: the saving cannot buy it back
    assert cost_only.gates["nomination_cost"].passes and not cost_only.gates["nomination_success"].passes
    assert cost_only.label != "nominated"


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
    rng = random.Random(5)
    for seed in range(80):
        by_task = study(seed, tasks=4, repetitions=6, success=rng.random(), candidate_success=rng.random(),
                        ratio=rng.choice([0.2, 0.7, 1.0, 1.1875, 1.5, 3.0]), spread=rng.choice([0.05, 0.4, 1.0]))
        for route in stats.ROUTES:
            decision = judge(by_task, route, tasks=list(by_task), repetitions=6)  # never raises DecisionFault
            passed = {name: gate.passes for name, gate in decision.gates.items()}
            assert classify(route, nominate_success=passed["nomination_success"], nominate_cost=passed["nomination_cost"],
                            reject_success=passed["rejection_success"], reject_cost=passed["rejection_cost"]) == (
                decision.label, decision.reason)


def test_a_study_with_no_effect_is_inconclusive_not_equal() -> None:
    same = study(6, tasks=24, repetitions=8)
    for route in stats.ROUTES:
        assert judge(same, route, tasks=list(same)).label == "inconclusive"


def test_a_decision_reports_the_target_the_tests_and_the_status_as_json_safe_values() -> None:
    decision = judge(rectangle(ties(0.02, 0.01)))
    reported = decision.as_dict()
    assert json.loads(json.dumps(reported, allow_nan=False)) == reported
    assert reported["route"] == "resource" and reported["label"] == "nominated" and reported["guarantee"] == "fixed_panel_guarantee_conditional"
    assert reported["coverage"] == {"tasks": 24, "pairs_per_task": 8, "pairs": 192}
    assert reported["success_margin"] == "1/10" and reported["cost_tolerance"] == "3/16"
    assert reported["cost_support"] == SUPPORT.as_dict()
    assert reported["success_difference"] == 0.0 and reported["cost_difference"] == -0.01
    assert reported["capped_cost_difference"] == -0.01
    assert set(reported["gates"]) == {"nomination_success", "nomination_cost", "rejection_success", "rejection_cost"}
    nomination = reported["gates"]["nomination_cost"]
    assert nomination["threshold"] == 200 and nomination["passes"] is True and nomination["kind"] == "cost_improvement"
    assert nomination["metric"] == "capped_development_utility" and nomination["cap_usd"] == "1/10" and nomination["bet"] == 1
    assert reported["gates"]["rejection_cost"]["threshold"] == 400 and reported["gates"]["rejection_success"]["threshold"] == 400
    assert reported["gates"]["nomination_success"]["tested_mean"] == "-1/10" and reported["gates"]["nomination_success"]["bets"] == 16
    assert nomination["evidence"] == "8.85922130095752E+7" == evidence_text(Fraction(11, 10) ** 192)
    for forbidden in ("critical_values", "standard_error", "low", "high", "cost_tolerance_contrast"):
        assert forbidden not in json.dumps(reported)


def test_evidence_text_is_scientific_with_fifteen_digits_and_zero_is_plain() -> None:
    assert evidence_text(Fraction(0)) == "0"
    assert evidence_text(Fraction(3, 2)) == "1.50000000000000E+0"
    assert evidence_text(Fraction(10**30)) == "1.00000000000000E+30"
    assert evidence_text(Fraction(1, 3)) == "3.33333333333333E-1"
    assert evidence_text(Fraction(1, 10**60)) == "1.00000000000000E-60"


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


def test_the_rule_identity_binds_the_decision_source_and_every_constant() -> None:
    assert stats.RULE_SHA256 == sha256_text(canonical_json(stats.RULE))
    assert set(stats.RULE) == {"kind", "decision_source_sha256", "thresholds", "success", "cost", "contrasts"}
    assert stats.RULE["decision_source_sha256"] == stats.source_digest(stats.DECISION_CODE)
    assert {item.__name__ for item in stats.DECISION_CODE} == {
        "pair_observations", "PairedDifferences", "paired_differences", "receipt_amount", "CostSupport", "_panel", "success_evidence",
        "cost_scores", "cost_evidence", "reaches", "_success_gate", "_cost_gate", "classify", "decide"}
    assert stats.RULE["thresholds"] == {"nomination": 200, "rejection": 400} and stats.RULE["success"]["bets"] == 16
    assert stats.RULE["cost"]["metric"] == "capped_development_utility" and stats.RULE["cost"]["bet"] == 1
    assert (stats.NOMINATION_THRESHOLD, stats.REJECTION_THRESHOLD, stats.SUCCESS_BETS) == (200, 400, 16)
    for name in stats.RULE:
        assert sha256_text(canonical_json({**stats.RULE, name: "changed"})) != stats.RULE_SHA256


@pytest.mark.parametrize("old,new", [
    ("NOMINATION_THRESHOLD = 200", "NOMINATION_THRESHOLD = 199"), ("REJECTION_THRESHOLD = 400", "REJECTION_THRESHOLD = 399"),
    ("SUCCESS_BETS = 16", "SUCCESS_BETS = 17"), ("return evidence >= threshold", "return evidence > threshold"),
    ("math.prod(score.numerator", "max(score.numerator"), ("scores.append((b - c) / cap)", "scores.append((c - b) / cap)"),
    ("scores.append((scale * b - c) / cap)", "scores.append((b - c) / cap)"),
    ("if reject_success:\n        return \"rejected\", SUCCESS_LOSS", "if reject_cost:\n        return \"rejected\", SUCCESS_LOSS"),
    ("b, c = min(raw_baseline, cap), min(raw_candidate, cap)", "b, c = raw_baseline, raw_candidate"),
    ("return Fraction(repr(value))", "return Fraction(value)"),
    ("if set(by_task) != set(tasks):", "if False:"), ("for j in range(1, SUCCESS_BETS + 1))", "for j in range(1, SUCCESS_BETS))")])
def test_an_edit_to_the_decision_code_or_its_constants_is_another_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       old: str, new: str) -> None:
    assert stats_variant(tmp_path, monkeypatch, old, new).RULE_SHA256 != stats.RULE_SHA256
    assert stats_variant(tmp_path, monkeypatch, old, old).RULE_SHA256 == stats.RULE_SHA256  # the copy itself hashes the same


def test_the_diagnostics_and_report_views_are_outside_the_rule_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for old, new in (('"label": "over the task effects; the tasks are not a random sample"', '"label": "changed"'),
                     ('"baseline_mean_cost": statistics.mean(baseline_cost)', '"baseline_mean_cost": 0'),
                     ("_EVIDENCE_DIGITS = decimal.Context(prec=15)", "_EVIDENCE_DIGITS = decimal.Context(prec=12)"),
                     ('"passes": self.passes, **self.detail}', '"passes": self.passes}')):
        assert stats_variant(tmp_path, monkeypatch, old, new).RULE_SHA256 == stats.RULE_SHA256


def test_the_label_never_reads_a_view_outside_the_rule_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    # Gate.passes is a report view, outside the identity, so an edit to it must not be able to change a label.
    panels = (rectangle(ties(0.02, 0.01)), rectangle(ties(0.01, 0.02)), rectangle(ties(0.01, 0.01)))
    labels = [judge(panel).label for panel in panels]
    assert labels == ["nominated", "rejected", "inconclusive"]
    for forced in (True, False):
        monkeypatch.setattr(stats.Gate, "passes", property(lambda self, forced=forced: forced))
        assert [judge(panel).label for panel in panels] == labels


def test_decide_does_not_call_the_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("the rule read a diagnostic")
    for name in ("diagnostics", "task_outcomes", "_clustered_se", "_covariance_and_correlation"):
        monkeypatch.setattr(stats, name, forbidden)
    assert judge(rectangle(ties(0.02, 0.01))).label == "nominated"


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
    assert set(report) == {"task_clustered_standard_error", "pair_counts", "within_task_arm_dependence", "time_blocks"}
    assert report["pair_counts"] == {f"T{task}": 8 for task in range(6)}
    assert "random sample" in report["task_clustered_standard_error"]["label"]
    assert [block["repetitions"] for block in report["time_blocks"]] == [[0, 1], [2, 3], [4, 5], [6, 7]]
    assert all(block["pairs"] == 12 for block in report["time_blocks"])
    assert set(report["within_task_arm_dependence"]["T0"]) == {"cost", "success"}
    assert report["task_clustered_standard_error"]["tasks"] == 6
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
