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

The decision rule (`decide`) turns complete task-paired observations into one of three labels for a
predeclared route. Its estimates are equal-task means of paired differences with normal limits
`estimate +/- critical_value * standard_error`. The standard error of a mean is
`sqrt(sum(task_variance / pairs) / tasks**2)`: a cost task variance is the sample variance of that task's
paired differences, a success task variance is the smoothed discordance (discordant + 1) / (pairs + 2),
which is a sensitivity assumption and not an estimate. The cost-tolerance contrast is
`candidate - (1 + tolerance) * baseline` per pair, with its own variance. Each of the four requirements a nomination
rests on has its own frozen critical value (`CRITICAL_VALUES`), and the success margin belongs to the route. Diagnostics
(`diagnostics`) are computed apart from the rule and nothing in `decide` reads them. `RULE_SHA256` binds the source of the
functions that decide a label and the critical values, so a change to either is a different rule and needs a new
calibration.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import inspect
import math
import random
import statistics
import textwrap
from types import MappingProxyType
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
    repetition, a duplicate or missing role, an observation of an undeclared task, and a declared
    task left without pairs.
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

    def variance(self) -> float:
        """Sample variance (n-1) of the differences within one task; never for success.

        The sample variance of concordant success pairs is 0.0, which says nothing about how
        often the roles would disagree, so a decision rule must use smoothed_discordance.
        """
        if self.measure == "success":
            raise ValueError("variance is not defined for success: use smoothed_discordance")
        if len(self.values) < 2:
            raise InsufficientPairsError("variance needs two pairs with a known value in both roles")
        return statistics.variance(self.values)


def paired_differences(pairs: Sequence[Pair], measure: str, *, exclude_unknown: bool = False,
                       baseline_weight: float = 1.0) -> PairedDifferences:
    """Per pair, candidate minus baseline_weight times baseline.

    A pair with an unknown value is refused unless the caller accepts leaving it out; the count is
    reported. The weight lets a caller form candidate - (1 + tolerance) * baseline through this path.
    """
    if measure not in MEASURES:
        raise ValueError(f"measure must be one of {MEASURES}")
    require_quantity(baseline_weight, "baseline weight")
    if baseline_weight is None:
        raise RecordIntegrityError("baseline weight: expected nonnegative quantity")
    values = [(getattr(pair.baseline, measure), getattr(pair.candidate, measure)) for pair in pairs]
    known = tuple(float(candidate) - baseline_weight * float(baseline) for baseline, candidate in values
                  if baseline is not None and candidate is not None)
    if (excluded := len(values) - len(known)) and not exclude_unknown:
        raise UnknownMeasurementError(f"{excluded} of {len(values)} pairs have an unknown {measure}")
    return PairedDifferences(measure, known, excluded)


def smoothed_discordance(pairs: Sequence[Pair], *, exclude_unknown: bool = False) -> float:
    """(discordant+1)/(known+2) over success: a sensitivity assumption, not an estimate.

    A pair is known when its success is known in both roles and discordant when the two differ.
    The denominator counts known pairs only, so a pair left out counts for neither.
    """
    values = paired_differences(pairs, "success", exclude_unknown=exclude_unknown).values
    if not values:
        raise InsufficientPairsError("no pair has a known value in both roles")
    return (sum(value != 0 for value in values) + 1) / (len(values) + 2)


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
UNDEFINED_UNCERTAINTY = "undefined_uncertainty"
SUCCESS_LOSS = "success_loss_beyond_margin"
COST_BEYOND_TOLERANCE = "cost_beyond_tolerance"
RESOURCE_ESTABLISHED = "resource_requirements_established"
CORRECTNESS_ESTABLISHED = "correctness_requirements_established"
NOT_ESTABLISHED = "route_requirements_not_established"
# Every reason `classify` gives, the one list a consumer decodes. A run rejected before any trial has its own reasons in
# `bench.research`.
REASONS = (UNDEFINED_UNCERTAINTY, SUCCESS_LOSS, COST_BEYOND_TOLERANCE, RESOURCE_ESTABLISHED, CORRECTNESS_ESTABLISHED,
           NOT_ESTABLISHED)
# The nominal one-sided level of one proposal's screening test; the study-wide rate is not this number.
SCREENING_LEVEL = 0.005
# The one-sided normal value for the screening level. A calibrated critical value may not be lower.
NOMINAL_CRITICAL_VALUE = statistics.NormalDist().inv_cdf(1 - SCREENING_LEVEL)
# The normal value for 80% power, used only by the conditional minimum detectable effect.
POWER_VALUE = statistics.NormalDist().inv_cdf(0.8)
# The requirements a nomination rests on, each with its own critical value. The resource route needs resource_success
# (L(S) > -margin) and cost (U(C) < 0), the correctness route correctness_success (L(S) > 0) and cost_tolerance (U(E) < 0).
# The resource-success requirement has a value of its own because its limit's half-width at the shared value exceeded the
# route's margin; the other three share the value that `bench.decision_calibration` selects on the route-joint false-pass
# rates. `bench/calibration/decision-rule.json` holds the evidence, and a test ties these values to it. The check qualifies
# the simulated worlds only. The two rejection tests (U(S) < -margin and L(E) > 0) read the correctness_success and
# cost_tolerance limits: the simulator calibrates nominations, not rejections.
CRITICAL_VALUES = MappingProxyType({"resource_success": 2.64, "cost": 3.04, "correctness_success": 3.04, "cost_tolerance": 3.04})
ENDPOINTS = tuple(CRITICAL_VALUES)
ROUTE_ENDPOINTS = MappingProxyType({"resource": ("resource_success", "cost"), "correctness": ("correctness_success", "cost_tolerance")})


@dataclass(frozen=True)
class Limits:
    """An equal-task mean difference with its standard error and the limits at the critical value."""
    estimate: float
    standard_error: float
    low: float
    high: float

    @property
    def defined(self) -> bool:
        return all(math.isfinite(value) for value in (self.estimate, self.standard_error, self.low, self.high))

    def as_dict(self) -> dict[str, float | None]:
        """A JSON-safe view: a nonfinite value is undefined (None), never an infinity or a number made up for it."""
        return {name: value if math.isfinite(value) else None for name, value in
                (("estimate", self.estimate), ("standard_error", self.standard_error), ("low", self.low), ("high", self.high))}


def _require_critical_value(critical_value: float) -> None:
    if (type(critical_value) not in (int, float) or not math.isfinite(critical_value) or
            critical_value < NOMINAL_CRITICAL_VALUE):
        raise ValueError("the critical value must be finite and no lower than the one-sided nominal normal value")


def mean_difference_limits(by_task: Mapping[str, Sequence[Pair]], measure: str, *, critical_value: float,
                           baseline_weight: float = 1.0) -> Limits:
    """Equal-task mean of candidate - baseline_weight * baseline with its limits; every pair must have both values known.

    A task weighs 1 / tasks. Nonfinite uncertainty gives undefined limits instead of an error, so the caller
    can label the result inconclusive; unknown values and too few pairs still raise their own errors.
    """
    _require_critical_value(critical_value)
    if measure == "success" and baseline_weight != 1.0:
        raise ValueError("a baseline weight is defined for cost only")
    means: dict[str, float] = {}
    variance = 0.0
    for task, pairs in by_task.items():
        differences = paired_differences(pairs, measure, baseline_weight=baseline_weight)
        try:
            means[task] = differences.mean()
            task_variance = smoothed_discordance(pairs) if measure == "success" else differences.variance()
        except OverflowError:  # a spread too large for a float is an undefined uncertainty, not a crash
            return Limits(math.nan, math.nan, math.nan, math.nan)
        variance += task_variance / len(differences.values)
    estimate = equal_task_mean(means)
    standard_error = math.sqrt(variance / len(by_task) ** 2) if math.isfinite(variance) else math.nan
    margin = critical_value * standard_error
    return Limits(estimate, standard_error, estimate - margin, estimate + margin)


@dataclass(frozen=True)
class Decision:
    """The label for one route and the limits it rests on.

    `success` and `resource_success` are the same candidate-minus-baseline equal-task mean difference (a fraction) with limits
    at the correctness-success and the resource-success critical values; `cost` is the cost difference and `cost_tolerance`
    the mean of candidate - (1 + tolerance) * baseline. Limits are undefined when the uncertainty is not finite.
    """
    route: str
    label: str
    reason: str
    success: Limits
    resource_success: Limits
    cost: Limits
    cost_tolerance: Limits
    margin: float
    tolerance: float
    critical_values: Mapping[str, float]

    def as_dict(self) -> dict[str, object]:
        return {"route": self.route, "label": self.label, "reason": self.reason,
                "success_difference": self.success.as_dict(), "resource_success_difference": self.resource_success.as_dict(),
                "cost_difference": self.cost.as_dict(), "cost_tolerance_contrast": self.cost_tolerance.as_dict(),
                "success_margin": self.margin, "cost_tolerance": self.tolerance, "critical_values": dict(self.critical_values)}


def undefined_uncertainty(cost: Limits, contrast: Limits, *success: Limits) -> bool:
    """Whether a study cannot support a label: a limit (of the cost difference, the cost-tolerance contrast or a success
    difference) that is not finite, or a zero standard error on either cost quantity."""
    return (not all(found.defined for found in (cost, contrast, *success)) or cost.standard_error == 0 or
            contrast.standard_error == 0)


def classify(route: str, margin: float, success: Limits, cost: Limits, contrast: Limits, resource_success: Limits) -> tuple[str, str]:
    """(label, reason) for a route from the limits of S, C and E.

    The resource route nominates when L(S) > -margin (S at the resource-success critical value) and U(C) < 0, the correctness
    route when L(S) > 0 and U(E) < 0, and either route rejects when U(S) < -margin or L(E) > 0; a nomination and a rejection
    cannot both hold. Anything else, and any undefined uncertainty or zero cost standard error, is inconclusive: failure to
    establish a requirement is not equality.
    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}")
    if undefined_uncertainty(cost, contrast, success, resource_success):
        return "inconclusive", UNDEFINED_UNCERTAINTY
    if success.high < -margin:
        return "rejected", SUCCESS_LOSS
    if contrast.low > 0:
        return "rejected", COST_BEYOND_TOLERANCE
    if route == "resource" and resource_success.low > -margin and cost.high < 0:
        return "nominated", RESOURCE_ESTABLISHED
    if route == "correctness" and success.low > 0 and contrast.high < 0:
        return "nominated", CORRECTNESS_ESTABLISHED
    return "inconclusive", NOT_ESTABLISHED


def decide(by_task: Mapping[str, Sequence[Pair]], *, route: str, margin: float, tolerance: float,
           critical_values: Mapping[str, float] = CRITICAL_VALUES) -> Decision:
    """Label complete paired observations `nominated`, `rejected` or `inconclusive` for a predeclared route (see `classify`).

    The route and its margin are the caller's predeclaration; nothing here chooses them.
    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}")
    for name, value in (("margin", margin), ("tolerance", tolerance)):
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a finite nonnegative number")
    if margin == 0:
        raise ValueError("margin must be positive")
    if set(critical_values) != set(ENDPOINTS):
        raise ValueError(f"a critical value is needed for each of {ENDPOINTS}")
    resource_success = mean_difference_limits(by_task, "success", critical_value=critical_values["resource_success"])
    success = mean_difference_limits(by_task, "success", critical_value=critical_values["correctness_success"])
    cost = mean_difference_limits(by_task, "cost", critical_value=critical_values["cost"])
    contrast = mean_difference_limits(by_task, "cost", baseline_weight=1 + tolerance, critical_value=critical_values["cost_tolerance"])
    label, reason = classify(route, margin, success, cost, contrast, resource_success)
    return Decision(route, label, reason, success, resource_success, cost, contrast, margin, tolerance, dict(critical_values))


# The code that turns observations into a label. Its source is the rule's identity: the calibration holds for exactly this
# code and critical values, so editing any of it (a comment included) means a new rule and a new calibration. The
# diagnostics, the per-task outcomes and the report views are outside it because nothing in `decide` reads them.
DECISION_CODE = (pair_observations, PairedDifferences, paired_differences, smoothed_discordance, equal_task_mean, Limits,
                 _require_critical_value, mean_difference_limits, undefined_uncertainty, classify, decide)


def source_digest(code: Iterable[object]) -> str:
    return sha256_text("\n".join(textwrap.dedent(inspect.getsource(item)) for item in code))


RULE = {"decision_source_sha256": source_digest(DECISION_CODE), "critical_values": dict(CRITICAL_VALUES)}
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


def diagnostics(by_task: Mapping[str, Sequence[Pair]], *, blocks: Sequence[Sequence[int]], route: str,
                critical_values: Mapping[str, float] = CRITICAL_VALUES) -> dict[str, object]:
    """Information only. Nothing in `decide` reads this and a verdict never changes with it.

    The success limits and the success minimum detectable effect are at the critical value of the route's success
    requirement, the cost ones at the cost requirement's. Every undefined quantity is None and stays None. The
    task-clustered standard error treats the task effects as the sample, which the hand-selected tasks are not; a within-task
    correlation is over repetitions of one task, not pooled across tasks whose difficulty differs; the minimum detectable
    effect is conditional on the variances seen and is not achieved power; a time block keeps whole pairs.
    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}")
    success_value, cost_value = critical_values[ROUTE_ENDPOINTS[route][0]], critical_values["cost"]
    success = mean_difference_limits(by_task, "success", critical_value=success_value)
    cost = mean_difference_limits(by_task, "cost", critical_value=cost_value)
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
        "fixed_task_paired_uncertainty": {"label": "conditional on these tasks; limits at the route's critical values",
                                          "success_difference": success.as_dict(), "cost_difference": cost.as_dict()},
        "task_clustered_standard_error": {"label": "over the task effects; the tasks are not a random sample",
                                          "tasks": len(by_task),
                                          "success_difference": _clustered_se(list(per_task["success"].values())),
                                          "cost_difference": _clustered_se(list(per_task["cost"].values()))},
        "pair_counts": {task: len(pairs) for task, pairs in by_task.items()},
        "within_task_arm_dependence": correlations,
        "conditional_minimum_detectable_effect": {
            "label": "80% power, conditional on the variances seen; not achieved power",
            "success_difference": _finite_or_none((success_value + POWER_VALUE) * success.standard_error),
            "cost_difference": _finite_or_none((cost_value + POWER_VALUE) * cost.standard_error)},
        "time_blocks": summaries}
