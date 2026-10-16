"""Paired statistics for the CLI evaluation: a hierarchical bootstrap, exact paired estimation and the research decision rule.

The hierarchical bootstrap is H c933520's, adapted to validated TrialView records: the
task-first/trial-second sampling, percentile indices, seed1729 and 10000 replicates match H.
Historical boolean adapters and vote collapse are excluded.

The paired-estimation primitives take plain Observations of the baseline and candidate roles
and refuse input they cannot pair exactly: they never repair, reorder roles or fill unknowns.
An unknown value is left out only when the caller accepts that, and the count is reported.
Three refusals stay apart because callers act on them differently: CorruptPairingError (the
observations are not a valid set of pairs), UnknownMeasurementError (a needed value is unknown
and leaving it out was not accepted) and InsufficientPairsError (too few known pairs remain
for the statistic).

The decision rule (`decide`) turns complete task-paired observations into one of three labels for a predeclared route, with
fixed-horizon product tests. A test multiplies one nonnegative factor per pair into an evidence value. When the pairs are
independent given the frozen candidate and the null hypothesis holds, the expectation of every factor product is at most one
(the geometric mean of the pair expectations does not exceed their arithmetic mean), so by Markov's inequality the probability
that the evidence reaches a threshold T is at most 1/T, whatever the variance and the distribution. That holds for the
success difference, a mean of {-1, 0, 1} outcomes tested exactly from the gain, loss and tie counts, and for a cost score
bounded below by -1. Nothing is estimated and no normal approximation is involved. The tests are fixed-horizon: only the complete frozen panel is read, and an evidence value that crossed a threshold
part way authorizes nothing. All arithmetic is on exact integers and fractions, margins and costs included; a float never
decides a label. A nomination needs both endpoints of its route at threshold 200 (alpha .005); each of the two rejection
components needs threshold 400, which splits the same .005 between them. Diagnostics (`diagnostics`) are computed apart from the
rule and nothing in `decide` reads them. `RULE_SHA256` binds the source of the functions that decide a label and the constants
in `RULE`, so a change to either is a different rule.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import decimal
from decimal import Decimal
from fractions import Fraction
import inspect
import math
import random
import statistics
import textwrap
from typing import Iterable, Mapping, Sequence

from bench.agg_util import TrialView
from bench.manifest import canonical_json, sha256_text
from bench.trial_records import (CliCondition, RecordIntegrityError, require_index, require_quantity,
                                  require_text)


class MismatchedTaskSetError(ValueError):
    """Paired cells must have identical task/repetition membership."""


@dataclass(frozen=True)
class BootstrapCI:
    estimate: float
    low: float
    high: float
    reps: int
    seed: int


def hierarchical_bootstrap_ci(cell_a: Sequence[TrialView], cell_b: Sequence[TrialView],
                              *, reps: int = 10000, seed: int = 1729) -> BootstrapCI:
    if type(reps) is not int or reps <= 0 or type(seed) is not int or seed < 0:
        raise ValueError("invalid bootstrap settings")
    if len({trial.trial[0] for trial in (*cell_a, *cell_b)}) != 1:
        raise MismatchedTaskSetError("paired statistic cannot pool experiments")
    by_a: dict[str, list[TrialView]] = defaultdict(list)
    by_b: dict[str, list[TrialView]] = defaultdict(list)
    for cell, grouped in ((cell_a, by_a), (cell_b, by_b)):
        keys = [(trial.trial[1], trial.trial[3]) for trial in cell]
        if len(keys) != len(set(keys)):
            raise MismatchedTaskSetError("duplicate task/repetition in paired cell")
        for trial in cell:
            if trial.disposition.kind not in ("succeeded", "task_failed", "operational_failed"):
                raise ValueError("paired statistics require final dispositions")
            grouped[trial.trial[1]].append(trial)
    if not by_a or {task: {trial.trial[3] for trial in trials} for task, trials in by_a.items()} != {
            task: {trial.trial[3] for trial in trials} for task, trials in by_b.items()}:
        raise MismatchedTaskSetError("paired statistic requires identical task/repetition sets")
    task_ids = sorted(by_a)
    rng = random.Random(seed)
    estimate = sum(sum(trial.workflow_success for trial in by_a[task]) / len(by_a[task]) -
                   sum(trial.workflow_success for trial in by_b[task]) / len(by_b[task])
                   for task in task_ids) / len(task_ids)
    diffs = []
    for _ in range(reps):
        sampled_diffs = []
        for _task_slot in task_ids:
            task_id = rng.choice(task_ids)
            a_trials, b_trials = by_a[task_id], by_b[task_id]
            a_rate = sum(rng.choice(a_trials).workflow_success for _ in a_trials) / len(a_trials)
            b_rate = sum(rng.choice(b_trials).workflow_success for _ in b_trials) / len(b_trials)
            sampled_diffs.append(a_rate - b_rate)
        diffs.append(sum(sampled_diffs) / len(sampled_diffs))
    diffs.sort()
    return BootstrapCI(estimate, diffs[int(0.025 * (reps - 1))], diffs[int(0.975 * (reps - 1))], reps, seed)


BASELINE, CANDIDATE = CliCondition.BASELINE.value, CliCondition.CANDIDATE.value
MEASURES = ("cost", "success")


class CorruptPairingError(RecordIntegrityError):
    """The observations are not exactly one baseline/candidate pair per experiment, task and repetition.

    Covers an unknown role label, a pair whose roles are swapped or differ in experiment, task or
    repetition, a duplicate or missing role, an observation of an undeclared task, a declared
    task left without pairs, and a decision panel that is not the complete frozen rectangle.
    """


class UnknownMeasurementError(ValueError):
    """A needed value is unknown and the caller did not accept leaving it out."""


class InsufficientPairsError(ValueError):
    """Too few pairs with a known value in both roles remain for the statistic."""


@dataclass(frozen=True)
class Observation:
    """One role of one attempt; the experiment identifies the comparison both roles share.

    An unknown cost or success is None, never zero or False. Cost is an int or float, as
    require_quantity accepts; a Decimal is refused, so converting it is the caller's decision.
    """
    experiment: str
    task: str
    repetition: int
    role: str
    cost: float | None = None
    success: bool | None = None

    def __post_init__(self) -> None:
        if self.role not in (BASELINE, CANDIDATE):
            raise CorruptPairingError(f"unknown role {self.role!r}")
        require_text(self.experiment, "experiment")
        require_text(self.task, "task")
        require_index(self.repetition, "repetition")
        require_quantity(self.cost, "cost")
        if self.success is not None and type(self.success) is not bool:
            raise RecordIntegrityError("success: expected boolean or null")


@dataclass(frozen=True)
class Pair:
    baseline: Observation
    candidate: Observation

    def __post_init__(self) -> None:
        if (self.baseline.role, self.candidate.role) != (BASELINE, CANDIDATE):
            raise CorruptPairingError("pair roles are swapped or mixed")
        if ((self.baseline.experiment, self.baseline.task, self.baseline.repetition) !=
                (self.candidate.experiment, self.candidate.task, self.candidate.repetition)):
            raise CorruptPairingError("pair roles differ in experiment, task or repetition")


def pair_observations(observations: Iterable[Observation], tasks: Sequence[str]) -> dict[str, list[Pair]]:
    """Pair roles by (experiment, task, repetition), in key order. Every declared task needs a pair."""
    if not tasks or len(set(tasks)) != len(tasks):
        raise ValueError("tasks must be a non-empty list of distinct ids")
    roles: dict[tuple[str, str, int], dict[str, Observation]] = defaultdict(dict)
    for observation in observations:
        key = (observation.experiment, observation.task, observation.repetition)
        if observation.role in roles[key]:
            raise CorruptPairingError(f"duplicate {observation.role} observation for {key}")
        roles[key][observation.role] = observation
    pairs: dict[str, list[Pair]] = {task: [] for task in tasks}
    for key, found in sorted(roles.items()):
        if len(found) != 2:
            raise CorruptPairingError(f"pair {key} is missing its {CANDIDATE if BASELINE in found else BASELINE} observation")
        if key[1] not in pairs:
            raise CorruptPairingError(f"pair {key} is for an undeclared task")
        pairs[key[1]].append(Pair(found[BASELINE], found[CANDIDATE]))
    if empty := [task for task, found in pairs.items() if not found]:
        raise CorruptPairingError(f"tasks without pairs: {empty}")
    return pairs


@dataclass(frozen=True)
class PairedDifferences:
    """Candidate minus baseline of one measure over the pairs with a known value in both roles.

    Estimation converts to float: success counts as 1.0 and 0.0. `excluded` counts the pairs left out.
    """
    measure: str
    values: tuple[float, ...]
    excluded: int

    def mean(self) -> float:
        if not self.values:
            raise InsufficientPairsError("no pair has a known value in both roles")
        return statistics.mean(self.values)


def paired_differences(pairs: Sequence[Pair], measure: str, *, exclude_unknown: bool = False) -> PairedDifferences:
    """Per pair, candidate minus baseline.

    A pair with an unknown value is refused unless the caller accepts leaving it out; the count is reported.
    """
    if measure not in MEASURES:
        raise ValueError(f"measure must be one of {MEASURES}")
    values = [(getattr(pair.baseline, measure), getattr(pair.candidate, measure)) for pair in pairs]
    known = tuple(float(candidate) - float(baseline) for baseline, candidate in values
                  if baseline is not None and candidate is not None)
    if (excluded := len(values) - len(known)) and not exclude_unknown:
        raise UnknownMeasurementError(f"{excluded} of {len(values)} pairs have an unknown {measure}")
    return PairedDifferences(measure, known, excluded)


def equal_task_mean(per_task: Mapping[str, float]) -> float:
    """Each of the n tasks weighs 1/n; no task is dropped for lacking a value."""
    if not per_task or not all(math.isfinite(value) for value in per_task.values()):
        raise ValueError("equal-task mean needs a finite value for every task")
    return statistics.mean(per_task.values())


def equal_task_mean_difference(by_task: Mapping[str, Sequence[Pair]], measure: str, *,
                               exclude_unknown: bool = False) -> float:
    return equal_task_mean({task: paired_differences(pairs, measure, exclude_unknown=exclude_unknown).mean()
                            for task, pairs in by_task.items()})


ROUTES = ("resource", "correctness")
LABELS = ("nominated", "rejected", "inconclusive")
SUCCESS_LOSS = "success_loss_beyond_margin"
COST_INCREASE = "cost_increase"
COST_BEYOND_TOLERANCE = "cost_beyond_tolerance"
COST_SUPPORT_NOT_ESTABLISHED = "cost_support_not_established"
RESOURCE_ESTABLISHED = "resource_requirements_established"
CORRECTNESS_ESTABLISHED = "correctness_requirements_established"
NOT_ESTABLISHED = "route_requirements_not_established"
# Every reason `classify` gives, the one list a consumer decodes. A run rejected before any trial has its own reasons in
# `bench.research`.
REASONS = (SUCCESS_LOSS, COST_INCREASE, COST_BEYOND_TOLERANCE, COST_SUPPORT_NOT_ESTABLISHED, RESOURCE_ESTABLISHED,
           CORRECTNESS_ESTABLISHED, NOT_ESTABLISHED)
# A nomination passes at evidence 200 (alpha .005: Markov gives P(evidence >= 200) <= 1/200 under the null). Each of the two
# rejection components passes at 400, so the rejection error of a proposal stays within the same .005 whichever component fires.
NOMINATION_THRESHOLD = 200
REJECTION_THRESHOLD = 400
# The success tests mix this many fixed bets, lambda_j = j / (16 * (1 + mu0)), by an equal-weight arithmetic mean. The bets are
# never chosen or maximized after the data: the mixture pays for using all of them, a maximum would not be a valid test.
SUCCESS_BETS = 16
# What a report says about the status of the guarantee: it is claimed only when both endpoints of a route have a supported target.
GUARANTEE = "fixed_panel_guarantee_conditional"
EXPLORATORY = "exploratory mechanism diagnostic; not nomination-eligible"
CAPPED_DEVELOPMENT_UTILITY = "capped_development_utility"
APPROVED_BOUNDED_METRIC = "approved_bounded_metric"
COST_SCORES = ("cost_improvement", "cost_tolerance", "cost_increase", "cost_excess")


class DecisionFault(RuntimeError):
    """The evidence contradicts itself: a nomination and a rejection of one quantity both hold. This is an implementation
    fault, never an ordering convention, and no label is given."""


def receipt_amount(value: int | float) -> Fraction:
    """The exact decimal a receipt recorded: a float's shortest round-trip digits, as accounting reads it (``Decimal(str(x))``),
    never its binary expansion, so 0.1 is exactly one tenth and a cost compares with its cap without rounding."""
    if type(value) is float:
        return Fraction(repr(value))
    if type(value) is int:
        return Fraction(value)
    raise TypeError("a receipt amount is an int or a float")


@dataclass(frozen=True)
class CostSupport:
    """The support that makes a cost gate valid, and who allowed it.

    A raw receipt cost has no verified upper bound: a complete attempt may exceed its allowance, so no gate on raw dollars is
    valid. The development cost target is a capped utility instead, each attempt scored `min(cost, cap)`, which is bounded by
    construction. It measures something other than raw dollars and certifies no raw saving. `provenance` names the authority
    for that metric; only `APPROVED_BOUNDED_METRIC` makes the support usable, and the policy record carrying it is what binds
    the approval. A cap is never inferred from an attempt allowance or from the largest observed cost.
    """
    metric: str
    cap: Fraction
    provenance: str

    def __post_init__(self) -> None:
        if self.metric != CAPPED_DEVELOPMENT_UTILITY:
            raise ValueError(f"the cost metric must be {CAPPED_DEVELOPMENT_UTILITY!r}")
        if type(self.cap) is not Fraction or self.cap <= 0:
            raise ValueError("the cost cap must be a positive exact fraction")
        require_text(self.provenance, "cost support provenance")

    @property
    def approved(self) -> bool:
        return self.provenance == APPROVED_BOUNDED_METRIC

    def as_dict(self) -> dict[str, str]:
        return {"metric": self.metric, "cap_usd": str(self.cap), "provenance": self.provenance}


@dataclass(frozen=True)
class Panel:
    """The complete frozen rectangle of pairs, reduced to what the tests read: the success counts and the exact cost amounts."""
    tasks: int
    repetitions: int
    gains: int
    losses: int
    ties: int
    baseline_costs: tuple[Fraction, ...]
    candidate_costs: tuple[Fraction, ...]

    @property
    def pairs(self) -> int:
        return self.tasks * self.repetitions


def _panel(by_task: Mapping[str, Sequence[Pair]], tasks: Sequence[str], repetitions: int) -> Panel:
    """The panel of complete, known, rectangular pairs; anything else is refused, so a partial horizon cannot pass.

    The horizon is the frozen `tasks` with the frozen `repetitions` of each, numbered 0 to repetitions - 1, in one experiment.
    A missing or extra task, a task with fewer, more or other repetitions, a pair filed under another task, or an unknown cost
    or success is refused, never padded or dropped. With every task holding the same number of pairs, the equal-task mean
    equals the mean over all pairs.
    """
    if type(repetitions) is not int or repetitions < 1:
        raise ValueError("repetitions must be a positive integer")
    if not tasks or len(set(tasks)) != len(tasks):
        raise ValueError("tasks must be a non-empty list of distinct ids")
    if set(by_task) != set(tasks):
        raise CorruptPairingError("the pairs are not those of exactly the frozen tasks")
    gains = losses = 0
    baseline_costs, candidate_costs, experiments = [], [], set()
    for task, pairs in by_task.items():
        if len(pairs) != repetitions or {pair.baseline.repetition for pair in pairs} != set(range(repetitions)):
            raise CorruptPairingError(f"task {task!r} does not hold exactly the frozen {repetitions} repetitions")
        if any(pair.baseline.task != task for pair in pairs):
            raise CorruptPairingError(f"task {task!r} holds a pair of another task")
        for measure in MEASURES:
            paired_differences(pairs, measure)  # refuses an unknown value
        for pair in pairs:
            experiments.add(pair.baseline.experiment)
            gains += int(pair.candidate.success and not pair.baseline.success)
            losses += int(pair.baseline.success and not pair.candidate.success)
            baseline_costs.append(receipt_amount(pair.baseline.cost))
            candidate_costs.append(receipt_amount(pair.candidate.cost))
    if len(experiments) != 1:
        raise CorruptPairingError("a decision cannot pool experiments")
    ties = len(baseline_costs) - gains - losses
    return Panel(len(tasks), repetitions, gains, losses, ties, tuple(baseline_costs), tuple(candidate_costs))


def success_evidence(gains: int, losses: int, ties: int, tested_mean: Fraction) -> Fraction:
    """Evidence against `mean of X <= tested_mean` for pairs with X in {-1, 0, 1}, from the counts of X = 1, -1 and 0.

    The mean of the sixteen products of 1 + lambda_j * (X - mu0), lambda_j = j / (16 * (1 + mu0)), with mu0 = tested_mean, which
    must lie strictly between -1 and 1 so every factor is nonnegative. Under mu0 = u / v and D = 16 * (v + u) the factor of a
    gain is (D + j * (v - u)) / D, of a loss (D - j * (v + u)) / D and of a tie (D - j * u) / D; the sum of the sixteen
    integer products over 16 * D ** pairs is exact, and a zero factor makes its product zero (0 ** 0 is 1). The expectation
    is at most one when the mean of the pairs' expected X is at most mu0, however the pairs differ. Testing mean(X) >= -m is
    this function on the swapped counts with mu0 = +m. A negative tested mean is a non-inferiority test, zero a superiority test.
    """
    for count in (gains, losses, ties):
        if type(count) is not int or count < 0:
            raise ValueError("the counts must be nonnegative integers")
    if type(tested_mean) is not Fraction or not -1 < tested_mean < 1:
        raise ValueError("the tested mean must be an exact fraction strictly between -1 and 1")
    u, v = tested_mean.numerator, tested_mean.denominator
    denominator = SUCCESS_BETS * (v + u)
    total = sum((denominator + j * (v - u)) ** gains * (denominator - j * (v + u)) ** losses * (denominator - j * u) ** ties
                for j in range(1, SUCCESS_BETS + 1))
    return Fraction(total, SUCCESS_BETS * denominator ** (gains + losses + ties))


def cost_scores(kind: str, baseline: Sequence[Fraction], candidate: Sequence[Fraction], *, cap: Fraction,
                tolerance: Fraction) -> list[Fraction]:
    """One score per pair of capped amounts b = min(baseline, cap) and c = min(candidate, cap), exact.

    cost_improvement (b - c) / cap tests a saving, cost_tolerance ((1 + tolerance) * b - c) / cap a cost within the tolerance,
    cost_increase (c - b) / cap a rise, and cost_excess (c - (1 + tolerance) * b) / ((1 + tolerance) * cap) a cost beyond the
    tolerance. With the cap, every score is at least -1, so the factor 1 + score is not negative.
    """
    scale = 1 + tolerance
    scores = []
    for raw_baseline, raw_candidate in zip(baseline, candidate):
        b, c = min(raw_baseline, cap), min(raw_candidate, cap)
        if kind == "cost_improvement":
            scores.append((b - c) / cap)
        elif kind == "cost_tolerance":
            scores.append((scale * b - c) / cap)
        elif kind == "cost_increase":
            scores.append((c - b) / cap)
        elif kind == "cost_excess":
            scores.append((c - scale * b) / (scale * cap))
        else:
            raise ValueError(f"cost score must be one of {COST_SCORES}")
    return scores


def cost_evidence(scores: Sequence[Fraction]) -> Fraction:
    """The product of 1 + score over the pairs: one fixed bet, exact.

    A score is a fraction at least -1; the factor is zero when it equals -1 and a zero factor makes the whole product zero
    (never replaced by a small number). With the mean score at most zero and independent pairs the expectation is at most one.
    """
    if not scores or any(type(score) is not Fraction or score < -1 for score in scores):
        raise ValueError("cost scores must be exact fractions, each at least -1")
    scale = math.lcm(*(score.denominator for score in scores))
    return Fraction(math.prod(score.numerator * (scale // score.denominator) + scale for score in scores), scale ** len(scores))


_EVIDENCE_DIGITS = decimal.Context(prec=15)


def evidence_text(value: Fraction) -> str:
    """An evidence value as scientific text of 15 significant digits for a report; the label never reads it."""
    return "0" if value == 0 else format(_EVIDENCE_DIGITS.divide(Decimal(value.numerator), Decimal(value.denominator)), ".14E")


def reaches(evidence: Fraction, threshold: int) -> bool:
    """The one comparison that decides a test: on exact values, with equality passing; no tolerance and no rounding."""
    return evidence >= threshold


@dataclass(frozen=True)
class Gate:
    """One product test: what it tests, its evidence value and the threshold it must reach."""
    kind: str
    evidence: Fraction
    threshold: int
    detail: Mapping[str, object]

    @property
    def passes(self) -> bool:
        return reaches(self.evidence, self.threshold)

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "evidence": evidence_text(self.evidence), "threshold": self.threshold,
                "passes": self.passes, **self.detail}


def _success_gate(kind: str, panel: Panel, tested_mean: Fraction, threshold: int, *, negated: bool) -> Gate:
    """A success test on X = candidate - baseline, or on -X when `negated`, whose gains are then the baseline-only successes."""
    gains, losses = (panel.losses, panel.gains) if negated else (panel.gains, panel.losses)
    return Gate(kind, success_evidence(gains, losses, panel.ties, tested_mean), threshold,
                {"tested_mean": str(tested_mean), "variable": "baseline_minus_candidate" if negated else "candidate_minus_baseline",
                 "bets": SUCCESS_BETS, "gain_pairs": gains, "loss_pairs": losses, "tie_pairs": panel.ties})


def _cost_gate(kind: str, panel: Panel, support: CostSupport, tolerance: Fraction, threshold: int) -> Gate:
    scores = cost_scores(kind, panel.baseline_costs, panel.candidate_costs, cap=support.cap, tolerance=tolerance)
    detail = {"metric": support.metric, "cap_usd": str(support.cap), "bet": 1, "pairs": panel.pairs}
    if kind in ("cost_tolerance", "cost_excess"):
        detail["tolerance"] = str(tolerance)
    return Gate(kind, cost_evidence(scores), threshold, detail)


def classify(route: str, *, nominate_success: bool, nominate_cost: bool | None, reject_success: bool,
             reject_cost: bool | None) -> tuple[str, str]:
    """(label, reason) for a route from which of its four product tests passed; None for a cost test means no cost support.

    A nomination needs both its endpoints, a rejection either of its components, and a nomination and a rejection of the same
    quantity cannot both hold: that is a `DecisionFault`. A rejection by success loss takes precedence over one by cost, and
    both stay visible in the gates. Without cost support nothing is nominated, whatever the success test says, and the reason
    says so; a success-loss rejection is still given. Anything else is inconclusive: failure to establish a requirement is not
    equality.
    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}")
    if (nominate_cost is None) != (reject_cost is None):
        raise ValueError("the cost tests are both given or both missing")
    if (nominate_success and reject_success) or (nominate_cost and reject_cost):
        raise DecisionFault("a nomination and a rejection of one quantity both hold")
    if reject_success:
        return "rejected", SUCCESS_LOSS
    if reject_cost:
        return "rejected", COST_INCREASE if route == "resource" else COST_BEYOND_TOLERANCE
    if nominate_cost is None:
        return "inconclusive", COST_SUPPORT_NOT_ESTABLISHED
    if nominate_success and nominate_cost:
        return "nominated", RESOURCE_ESTABLISHED if route == "resource" else CORRECTNESS_ESTABLISHED
    return "inconclusive", NOT_ESTABLISHED


@dataclass(frozen=True)
class Decision:
    """The label for one route with the four product tests it rests on and the exact differences it was read beside.

    The success difference and the cost differences are candidate minus baseline, equal-task means (the panel is rectangular,
    so they are also the means over all pairs), exact. `cost_difference` is raw dollars; `capped_cost_difference` is the mean of
    min(candidate, cap) - min(baseline, cap) in dollars and exists only with a cost support. Gates a missing cost support
    prevents are None.
    """
    route: str
    label: str
    reason: str
    margin: Fraction
    tolerance: Fraction
    cost_support: CostSupport | None
    tasks: int
    repetitions: int
    success_difference: Fraction
    cost_difference: Fraction
    capped_cost_difference: Fraction | None
    gates: Mapping[str, Gate | None]

    @property
    def supported(self) -> bool:
        return self.cost_support is not None and self.cost_support.approved

    @property
    def guarantee(self) -> str:
        return GUARANTEE if self.supported else EXPLORATORY

    def as_dict(self) -> dict[str, object]:
        return {"route": self.route, "label": self.label, "reason": self.reason, "guarantee": self.guarantee,
                # What the guarantee rests on: the panel is checked complete, independence is assumed and never tested here.
                "assumptions": {"complete_horizon": "verified", "pair_independence": "assumed",
                                "bounded_cost_support": "approved" if self.supported else "not_established"},
                "coverage": {"tasks": self.tasks, "pairs_per_task": self.repetitions, "pairs": self.tasks * self.repetitions},
                "success_difference": float(self.success_difference), "cost_difference": float(self.cost_difference),
                "capped_cost_difference": None if self.capped_cost_difference is None else float(self.capped_cost_difference),
                "success_margin": str(self.margin), "cost_tolerance": str(self.tolerance),
                "cost_support": None if self.cost_support is None else self.cost_support.as_dict(),
                "gates": {name: None if gate is None else gate.as_dict() for name, gate in self.gates.items()}}


def decide(by_task: Mapping[str, Sequence[Pair]], *, route: str, tasks: Sequence[str], repetitions: int, margin: Fraction,
           tolerance: Fraction, cost_support: CostSupport | None) -> Decision:
    """Label the complete frozen panel `nominated`, `rejected` or `inconclusive` for a predeclared route (see `classify`).

    The route, the horizon (every one of `tasks`, `repetitions` times), the success margin, the cost tolerance and the cost
    support are the caller's predeclaration; nothing here chooses them, and no default cap exists. The margin is the route's: the
    resource route nominates a success loss no worse than it (non-inferiority at -margin) and rejects a loss beyond it, the
    correctness route nominates only a success gain (superiority) and rejects a loss beyond its margin. The resource route
    nominates a saving, (b - c) / cap, and rejects a rise, (c - b) / cap; the correctness route nominates a cost within the
    tolerance, ((1 + tolerance) * b - c) / cap, and rejects a cost beyond it. Nomination tests pass at 200, rejection tests at 400.
    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}")
    if type(margin) is not Fraction or not 0 < margin < 1:
        raise ValueError("margin must be an exact fraction strictly between 0 and 1")
    if type(tolerance) is not Fraction or tolerance < 0:
        raise ValueError("tolerance must be an exact nonnegative fraction")
    if cost_support is not None and not isinstance(cost_support, CostSupport):
        raise ValueError("cost support must be a CostSupport or None")
    panel = _panel(by_task, tasks, repetitions)
    resource = route == "resource"
    gates: dict[str, Gate | None] = {
        "nomination_success": _success_gate("non_inferiority" if resource else "superiority", panel,
                                            -margin if resource else Fraction(0), NOMINATION_THRESHOLD, negated=False),
        "nomination_cost": None, "rejection_success": _success_gate("success_loss", panel, margin, REJECTION_THRESHOLD, negated=True),
        "rejection_cost": None}
    supported = cost_support is not None and cost_support.approved
    if supported:
        gates["nomination_cost"] = _cost_gate("cost_improvement" if resource else "cost_tolerance", panel, cost_support,
                                              tolerance, NOMINATION_THRESHOLD)
        gates["rejection_cost"] = _cost_gate("cost_increase" if resource else "cost_excess", panel, cost_support,
                                             tolerance, REJECTION_THRESHOLD)
    passed = {name: None if gate is None else reaches(gate.evidence, gate.threshold) for name, gate in gates.items()}
    label, reason = classify(route, nominate_success=passed["nomination_success"], nominate_cost=passed["nomination_cost"],
                             reject_success=passed["rejection_success"], reject_cost=passed["rejection_cost"])
    capped = None
    if supported:
        capped = sum((min(c, cost_support.cap) - min(b, cost_support.cap)
                      for b, c in zip(panel.baseline_costs, panel.candidate_costs)), Fraction(0)) / panel.pairs
    return Decision(route, label, reason, margin, tolerance, cost_support, panel.tasks, panel.repetitions,
                    Fraction(panel.gains - panel.losses, panel.pairs),
                    (sum(panel.candidate_costs, Fraction(0)) - sum(panel.baseline_costs, Fraction(0))) / panel.pairs,
                    capped, gates)


# The code that turns observations into a label. Its source is the rule's identity: editing any of it (a comment included) means
# a new rule. The diagnostics, the per-task outcomes and the report views are outside it because nothing in `decide` reads them.
DECISION_CODE = (pair_observations, PairedDifferences, paired_differences, receipt_amount, CostSupport, _panel, success_evidence,
                 cost_scores, cost_evidence, reaches, _success_gate, _cost_gate, classify, decide)


def source_digest(code: Iterable[object]) -> str:
    return sha256_text("\n".join(textwrap.dedent(inspect.getsource(item)) for item in code))


# What the rule is, for the policy record and every report: its code, thresholds, bets, scores and the contrasts each route reads.
RULE = {
    "kind": "fixed_horizon_product_tests",
    "decision_source_sha256": source_digest(DECISION_CODE),
    "thresholds": {"nomination": NOMINATION_THRESHOLD, "rejection": REJECTION_THRESHOLD},
    "success": {"counts": ["gain", "loss", "tie"], "bets": SUCCESS_BETS,
                "grid": f"lambda_j = j / ({SUCCESS_BETS} * (1 + mu0)), j = 1..{SUCCESS_BETS}",
                "evidence": f"arithmetic mean of the {SUCCESS_BETS} products of 1 + lambda_j * (X - mu0)"},
    "cost": {"metric": CAPPED_DEVELOPMENT_UTILITY, "bet": 1, "evidence": "product of 1 + score",
             "scores": {"cost_improvement": "(b - c) / B", "cost_tolerance": "((1 + tau) * b - c) / B",
                        "cost_increase": "(c - b) / B", "cost_excess": "(c - (1 + tau) * b) / ((1 + tau) * B)"},
             "capped": "b = min(baseline cost, B), c = min(candidate cost, B)"},
    "contrasts": {"resource": {"nomination": ["non_inferiority at mu0 = -margin", "cost_improvement"],
                               "rejection": ["success_loss at mu0 = +margin on -X", "cost_increase"]},
                  "correctness": {"nomination": ["superiority at mu0 = 0", "cost_tolerance"],
                                  "rejection": ["success_loss at mu0 = +margin on -X", "cost_excess"]}}}
RULE_SHA256 = sha256_text(canonical_json(RULE))


def _sample_variance(values: Sequence[float]) -> float | None:
    return statistics.variance(values) if len(values) >= 2 else None


def _clustered_se(task_effects: Sequence[float]) -> float | None:
    variance = _sample_variance(task_effects)
    return None if variance is None else math.sqrt(variance / len(task_effects))


def _covariance_and_correlation(xs: Sequence[float], ys: Sequence[float]) -> tuple[float | None, float | None]:
    """Sample covariance and Pearson correlation; the correlation is undefined when either side does not vary."""
    if len(xs) < 2:
        return None, None
    mean_x, mean_y = statistics.mean(xs), statistics.mean(ys)
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / (len(xs) - 1)
    spread = statistics.variance(xs) * statistics.variance(ys)
    return covariance, (covariance / math.sqrt(spread) if spread > 0 else None)


def _finite_or_none(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def task_outcomes(by_task: Mapping[str, Sequence[Pair]]) -> list[dict[str, object]]:
    """Per-task counts and mean differences, kept beside every verdict: one task is 1/tasks of the mean."""
    rows = []
    for task, pairs in by_task.items():
        success = paired_differences(pairs, "success").values
        cost = paired_differences(pairs, "cost")
        baseline_cost = [float(pair.baseline.cost) for pair in pairs]
        candidate_cost = [float(pair.candidate.cost) for pair in pairs]
        rows.append({"task": task, "pairs": len(pairs),
                     "baseline_successes": sum(pair.baseline.success for pair in pairs),
                     "candidate_successes": sum(pair.candidate.success for pair in pairs),
                     "candidate_only_successes": sum(value > 0 for value in success),
                     "baseline_only_successes": sum(value < 0 for value in success),
                     "success_difference": statistics.mean(success),
                     "baseline_mean_cost": statistics.mean(baseline_cost),
                     "candidate_mean_cost": statistics.mean(candidate_cost),
                     "cost_difference": cost.mean()})
    return rows


def diagnostics(by_task: Mapping[str, Sequence[Pair]], *, blocks: Sequence[Sequence[int]]) -> dict[str, object]:
    """Descriptive information only. Nothing in `decide` reads this and a verdict never changes with it.

    No interval, power or detectable-effect figure is given: the rule has no variance estimate to base one on. Every undefined
    quantity is None and stays None. The task-clustered standard error treats the task effects as the sample, which the
    hand-selected tasks are not; a within-task correlation is over repetitions of one task, not pooled across tasks whose
    difficulty differs; a time block keeps whole pairs.
    """
    per_task = {measure: {task: paired_differences(pairs, measure).mean() for task, pairs in by_task.items()}
                for measure in MEASURES}
    correlations = {}
    for task, pairs in by_task.items():
        entry = {}
        for measure in MEASURES:
            baseline = [float(getattr(pair.baseline, measure)) for pair in pairs]
            candidate = [float(getattr(pair.candidate, measure)) for pair in pairs]
            covariance, correlation = _covariance_and_correlation(baseline, candidate)
            entry[measure] = {"covariance": _finite_or_none(covariance), "correlation": _finite_or_none(correlation)}
        correlations[task] = entry
    summaries = []
    for block in blocks:
        members = set(block)
        inside = {task: [pair for pair in pairs if pair.baseline.repetition in members] for task, pairs in by_task.items()}
        complete = all(inside.values())
        summaries.append({"repetitions": sorted(members), "pairs": sum(len(pairs) for pairs in inside.values()),
                          "success_difference": (equal_task_mean_difference(inside, "success") if complete else None),
                          "cost_difference": (equal_task_mean_difference(inside, "cost") if complete else None)})
    return {
        "task_clustered_standard_error": {"label": "over the task effects; the tasks are not a random sample",
                                          "tasks": len(by_task),
                                          "success_difference": _clustered_se(list(per_task["success"].values())),
                                          "cost_difference": _clustered_se(list(per_task["cost"].values()))},
        "pair_counts": {task: len(pairs) for task, pairs in by_task.items()},
        "within_task_arm_dependence": correlations,
        "time_blocks": summaries}
