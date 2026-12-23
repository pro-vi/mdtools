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
fixed-horizon stratified tests. A test reads one score per pair, averages the scores within each task and weighs every task
equally. Its standard error comes from the spread of the scores between the repetitions of each task, so differences between
tasks are never counted as noise. It passes when the mean is positive and at least a fixed number of standard errors from zero:
2.7 for a nomination, 3 for a rejection. The error rates are approximate and rest on simulation (`research.GUARANTEE_STATEMENT`
gives them). The tests are fixed-horizon: only the complete frozen panel is read, and a value that crossed a threshold part way
authorizes nothing. All arithmetic is on exact fractions, margins
and costs included; no square root and no float decides a label. A nomination needs both endpoints of its
route; a rejection needs either of its components. Diagnostics (`diagnostics`) are computed apart from the rule and nothing in
`decide` reads them. `RULE_SHA256` binds the source of the functions that decide a label and the constants in `RULE`, so a
change to either is a different rule.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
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
RESOURCE_ESTABLISHED = "resource_requirements_established"
CORRECTNESS_ESTABLISHED = "correctness_requirements_established"
NOT_ESTABLISHED = "route_requirements_not_established"
# Every reason `classify` gives, the one list a consumer decodes. A run rejected before any trial has its own reasons in
# `bench.research`.
REASONS = (SUCCESS_LOSS, COST_INCREASE, COST_BEYOND_TOLERANCE, RESOURCE_ESTABLISHED, CORRECTNESS_ESTABLISHED, NOT_ESTABLISHED)
# How many standard errors above zero the mean score of a test must be. Three tasks carry most of the cost variance, so a normal
# quantile for 1 in 200 (2.576) passes too often; 2.7 brings the simulated rate to about 1 in 200 at 12 repetitions. A rejection has
# two components, so each needs 3, about 1 in 400.
NOMINATION_ERRORS = Fraction(27, 10)
REJECTION_ERRORS = Fraction(3)
# What a report says about the status of the error rates.
GUARANTEE = "approximate_error_by_simulation"
COST_SCORES = ("cost_improvement", "cost_tolerance", "cost_increase", "cost_excess")


class DecisionFault(RuntimeError):
    """The evidence contradicts itself: a nomination and a rejection of one quantity both hold. This is an implementation
    fault, never an ordering convention, and no label is given."""


def receipt_amount(value: int | float) -> Fraction:
    """The exact decimal a receipt recorded: a float's shortest round-trip digits, as accounting reads it (``Decimal(str(x))``),
    never its binary expansion, so 0.1 is exactly one tenth."""
    if type(value) is float:
        return Fraction(repr(value))
    if type(value) is int:
        return Fraction(value)
    raise TypeError("a receipt amount is an int or a float")


@dataclass(frozen=True)
class Panel:
    """The complete frozen rectangle of pairs, reduced to what the tests read. The three tuples hold every pair in the same order:
    task by task, each task's `repetitions` pairs together. A success change is candidate minus baseline, in {-1, 0, 1}."""
    tasks: int
    repetitions: int
    success_changes: tuple[int, ...]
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
    if type(repetitions) is not int or repetitions < 2:
        raise ValueError("repetitions must be an integer of at least 2: a task's spread needs two pairs")
    if not tasks or len(set(tasks)) != len(tasks):
        raise ValueError("tasks must be a non-empty list of distinct ids")
    if set(by_task) != set(tasks):
        raise CorruptPairingError("the pairs are not those of exactly the frozen tasks")
    success_changes, baseline_costs, candidate_costs, experiments = [], [], [], set()
    for task, pairs in by_task.items():
        if len(pairs) != repetitions or {pair.baseline.repetition for pair in pairs} != set(range(repetitions)):
            raise CorruptPairingError(f"task {task!r} does not hold exactly the frozen {repetitions} repetitions")
        if any(pair.baseline.task != task for pair in pairs):
            raise CorruptPairingError(f"task {task!r} holds a pair of another task")
        for measure in MEASURES:
            paired_differences(pairs, measure)  # refuses an unknown value
        for pair in pairs:
            experiments.add(pair.baseline.experiment)
            success_changes.append(int(pair.candidate.success) - int(pair.baseline.success))
            baseline_costs.append(receipt_amount(pair.baseline.cost))
            candidate_costs.append(receipt_amount(pair.candidate.cost))
    if len(experiments) != 1:
        raise CorruptPairingError("a decision cannot pool experiments")
    return Panel(len(tasks), repetitions, tuple(success_changes), tuple(baseline_costs), tuple(candidate_costs))


def cost_scores(kind: str, baseline: Sequence[Fraction], candidate: Sequence[Fraction], *, tolerance: Fraction) -> list[Fraction]:
    """One score per pair, in exact dollars, positive when the pair favors what the test wants to show.

    cost_improvement b - c tests a saving, cost_tolerance (1 + tolerance) * b - c a cost within the tolerance, cost_increase c - b
    a rise, and cost_excess c - (1 + tolerance) * b a cost beyond the tolerance.
    """
    if kind not in COST_SCORES:
        raise ValueError(f"cost score must be one of {COST_SCORES}")
    scale = 1 + tolerance if kind in ("cost_tolerance", "cost_excess") else Fraction(1)
    sign = 1 if kind in ("cost_improvement", "cost_tolerance") else -1
    return [sign * (scale * b - c) for b, c in zip(baseline, candidate)]


def stratified(scores: Sequence[Fraction], repetitions: int) -> tuple[Fraction, Fraction]:
    """(mean, squared standard error) of the scores, which hold each task's `repetitions` values together, task by task.

    The mean weighs every task equally. The variance of one task is the unbiased sample variance of its own scores, so the squared
    standard error is the sum over tasks of variance / repetitions, over the square of the number of tasks.
    """
    if type(repetitions) is not int or repetitions < 2:
        raise ValueError("a task's spread needs at least two repetitions")
    if not scores or len(scores) % repetitions or any(type(score) is not Fraction for score in scores):
        raise ValueError("the scores must be exact fractions, the same number for every task")
    strata = [scores[start:start + repetitions] for start in range(0, len(scores), repetitions)]
    means = [sum(stratum, Fraction(0)) / repetitions for stratum in strata]
    spread = sum((sum(((score - mean) ** 2 for score in stratum), Fraction(0)) for stratum, mean in zip(strata, means)), Fraction(0))
    return sum(means, Fraction(0)) / len(strata), spread / ((repetitions - 1) * repetitions * len(strata) ** 2)


def clears(mean: Fraction, squared_error: Fraction, errors: Fraction, *, needs_spread: bool) -> bool:
    """The one comparison that decides a test: the mean is positive and at least `errors` standard errors from zero, on exact
    values, with equality passing. Scores that never vary have no measured error. A nomination `needs_spread`, so it is not given on
    them; a rejection is, because a loss that never varies is the plainest one."""
    return mean > 0 and mean * mean >= errors * errors * squared_error and (squared_error > 0 or not needs_spread)


@dataclass(frozen=True)
class Gate:
    """One stratified test: what it tests, the mean score, its squared standard error, how many errors it must clear and whether
    it did."""
    kind: str
    mean: Fraction
    squared_error: Fraction
    errors: Fraction
    passes: bool
    detail: Mapping[str, object]

    @property
    def statistic(self) -> float | None:
        """The mean over its standard error, for a report. The label never reads it."""
        return _over_error(self.mean, self.squared_error)

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "mean_score": float(self.mean), "standard_error": math.sqrt(self.squared_error),
                "statistic": self.statistic, "required": str(self.errors), "passes": self.passes, **self.detail}


def _gate(kind: str, scores: Sequence[Fraction], panel: Panel, detail: Mapping[str, object], *, nomination: bool) -> Gate:
    """The test of one list of pair scores, judged as a nomination or as a rejection."""
    errors = NOMINATION_ERRORS if nomination else REJECTION_ERRORS
    mean, squared_error = stratified(scores, panel.repetitions)
    return Gate(kind, mean, squared_error, errors, clears(mean, squared_error, errors, needs_spread=nomination), detail)


def _success_gate(kind: str, panel: Panel, tested_mean: Fraction, *, nomination: bool) -> Gate:
    """A test that the mean of X exceeds `tested_mean`, with X = candidate - baseline, or its negative for a rejection. The score of
    a pair is X - tested_mean."""
    sign = 1 if nomination else -1
    return _gate(kind, [sign * change - tested_mean for change in panel.success_changes], panel,
                 {"tested_mean": str(tested_mean), "variable": "candidate_minus_baseline" if nomination else "baseline_minus_candidate",
                  "gain_pairs": panel.success_changes.count(sign), "loss_pairs": panel.success_changes.count(-sign),
                  "tie_pairs": panel.success_changes.count(0)}, nomination=nomination)


def _cost_gate(kind: str, panel: Panel, tolerance: Fraction, *, nomination: bool) -> Gate:
    detail = {"metric": "usd_per_attempt", "pairs": panel.pairs}
    if kind in ("cost_tolerance", "cost_excess"):
        detail["tolerance"] = str(tolerance)
    return _gate(kind, cost_scores(kind, panel.baseline_costs, panel.candidate_costs, tolerance=tolerance), panel, detail,
                 nomination=nomination)


def classify(route: str, *, nominate_success: bool, nominate_cost: bool, reject_success: bool, reject_cost: bool) -> tuple[str, str]:
    """(label, reason) for a route from which of its four tests passed.

    A nomination needs both its endpoints, a rejection either of its components, and a nomination and a rejection of the same
    quantity cannot both hold: that is a `DecisionFault`. A rejection by success loss takes precedence over one by cost, and
    both stay visible in the gates. Anything else is inconclusive: failure to establish a requirement is not equality.
    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}")
    if (nominate_success and reject_success) or (nominate_cost and reject_cost):
        raise DecisionFault("a nomination and a rejection of one quantity both hold")
    if reject_success:
        return "rejected", SUCCESS_LOSS
    if reject_cost:
        return "rejected", COST_INCREASE if route == "resource" else COST_BEYOND_TOLERANCE
    if nominate_success and nominate_cost:
        return "nominated", RESOURCE_ESTABLISHED if route == "resource" else CORRECTNESS_ESTABLISHED
    return "inconclusive", NOT_ESTABLISHED


@dataclass(frozen=True)
class Decision:
    """The label for one route with the four tests it rests on and the exact differences it was read beside.

    The success difference and the cost difference are candidate minus baseline, equal-task means (the panel is rectangular, so
    they are also the means over all pairs), exact. `cost_difference` is dollars per attempt.
    """
    route: str
    label: str
    reason: str
    margin: Fraction
    tolerance: Fraction
    tasks: int
    repetitions: int
    success_difference: Fraction
    cost_difference: Fraction
    gates: Mapping[str, Gate]

    def as_dict(self) -> dict[str, object]:
        return {"route": self.route, "label": self.label, "reason": self.reason, "guarantee": GUARANTEE,
                # What the error rates rest on: the panel is checked complete, independence is assumed and never tested here.
                "assumptions": {"complete_horizon": "verified", "pair_independence": "assumed", "error_rates": "simulated"},
                "coverage": {"tasks": self.tasks, "pairs_per_task": self.repetitions, "pairs": self.tasks * self.repetitions},
                "success_difference": float(self.success_difference), "cost_difference": float(self.cost_difference),
                "success_margin": str(self.margin), "cost_tolerance": str(self.tolerance),
                "gates": {name: gate.as_dict() for name, gate in self.gates.items()}}


def decide(by_task: Mapping[str, Sequence[Pair]], *, route: str, tasks: Sequence[str], repetitions: int, margin: Fraction,
           tolerance: Fraction) -> Decision:
    """Label the complete frozen panel `nominated`, `rejected` or `inconclusive` for a predeclared route (see `classify`).

    The route, the horizon (every one of `tasks`, `repetitions` times), the success margin and the cost tolerance are the caller's
    predeclaration; nothing here chooses them. The margin is the route's: the resource route nominates a success loss no worse than
    it (non-inferiority at -margin) and rejects a loss beyond it, the correctness route nominates only a success gain (superiority)
    and rejects a loss beyond its margin. The resource route nominates a saving, b - c, and rejects a rise, c - b; the correctness
    route nominates a cost within the tolerance, (1 + tolerance) * b - c, and rejects a cost beyond it.
    """
    if route not in ROUTES:
        raise ValueError(f"route must be one of {ROUTES}")
    if type(margin) is not Fraction or not 0 < margin < 1:
        raise ValueError("margin must be an exact fraction strictly between 0 and 1")
    if type(tolerance) is not Fraction or tolerance < 0:
        raise ValueError("tolerance must be an exact nonnegative fraction")
    panel = _panel(by_task, tasks, repetitions)
    resource = route == "resource"
    gates = {
        "nomination_success": _success_gate("non_inferiority" if resource else "superiority", panel,
                                            -margin if resource else Fraction(0), nomination=True),
        "nomination_cost": _cost_gate("cost_improvement" if resource else "cost_tolerance", panel, tolerance, nomination=True),
        "rejection_success": _success_gate("success_loss", panel, margin, nomination=False),
        "rejection_cost": _cost_gate("cost_increase" if resource else "cost_excess", panel, tolerance, nomination=False)}
    label, reason = classify(route, nominate_success=gates["nomination_success"].passes, nominate_cost=gates["nomination_cost"].passes,
                             reject_success=gates["rejection_success"].passes, reject_cost=gates["rejection_cost"].passes)
    return Decision(route, label, reason, margin, tolerance, panel.tasks, panel.repetitions,
                    Fraction(sum(panel.success_changes), panel.pairs),
                    (sum(panel.candidate_costs, Fraction(0)) - sum(panel.baseline_costs, Fraction(0))) / panel.pairs, gates)


# The code that turns observations into a label. Its source is the rule's identity: editing any of it (a comment included) means
# a new rule. The diagnostics, the per-task outcomes and the report views are outside it because nothing in `decide` reads them.
DECISION_CODE = (pair_observations, PairedDifferences, paired_differences, receipt_amount, _panel, cost_scores, stratified, clears,
                 Gate, _gate, _success_gate, _cost_gate, classify, decide)


def source_digest(code: Iterable[object]) -> str:
    return sha256_text("\n".join(textwrap.dedent(inspect.getsource(item)) for item in code))


# What the rule is, for the policy record and every report: its code, thresholds, scores and the contrasts each route reads.
RULE = {
    "kind": "fixed_horizon_stratified_tests",
    "decision_source_sha256": source_digest(DECISION_CODE),
    "standard_errors_required": {"nomination": str(NOMINATION_ERRORS), "rejection": str(REJECTION_ERRORS)},
    "test": "mean > 0 and mean ** 2 >= errors ** 2 * squared_error, on the equal-task mean of the pair scores",
    "squared_error": "sum over tasks of the sample variance of its scores / repetitions, over tasks ** 2; at zero a nomination does not pass",
    "success": {"score": "X - mu0, X = candidate - baseline success, or its negative for a loss"},
    "cost": {"metric": "usd_per_attempt",
             "scores": {"cost_improvement": "b - c", "cost_tolerance": "(1 + tau) * b - c", "cost_increase": "c - b",
                        "cost_excess": "c - (1 + tau) * b"}},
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


def _over_error(mean: Fraction, squared_error: Fraction) -> float | None:
    return float(mean) / math.sqrt(squared_error) if squared_error else None


def _mean_over_error(values: Sequence[Fraction]) -> float | None:
    """The mean over its standard error; None for fewer than two values or values that do not vary."""
    if len(values) < 2:
        return None
    return _over_error(*stratified(values, len(values)))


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

    No interval, power or detectable-effect figure is given. Every undefined quantity is None and stays None. The repetition
    statistic divides the mean of the per-repetition candidate-minus-baseline differences by its own standard error. Compare its
    size with a gate that tests the same difference against zero (a saving, a rise or a success gain): when it is much smaller,
    whole repetitions moved one role and not the other, which the rule assumes does not happen. The task-clustered standard error treats the task effects as the sample, which the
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
    repetitions = sorted(set.intersection(*({pair.baseline.repetition for pair in found} for found in by_task.values())))
    chosen = [[pair for found in by_task.values() for pair in found if pair.baseline.repetition == repetition] for repetition in repetitions]
    rounds = {measure: [sum((receipt_amount(getattr(pair.candidate, measure) + 0) - receipt_amount(getattr(pair.baseline, measure) + 0)
                             for pair in pairs), Fraction(0)) / len(pairs) for pairs in chosen] for measure in MEASURES}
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
        "repetition_statistic": {"label": "mean over standard error of the per-repetition equal-task differences",
                                 "repetitions": len(repetitions),
                                 **{f"{measure}_difference": _mean_over_error(rounds[measure]) for measure in MEASURES}},
        "pair_counts": {task: len(pairs) for task, pairs in by_task.items()},
        "within_task_arm_dependence": correlations,
        "time_blocks": summaries}
