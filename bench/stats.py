"""Paired statistics for the CLI evaluation: a hierarchical bootstrap and exact paired estimation.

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
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
import random
import statistics
from typing import Iterable, Mapping, Sequence

from bench.agg_util import TrialView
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
