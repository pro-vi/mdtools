"""Offline calibration of the research decision rule by simulation.

The rule in `bench.stats` labels complete task-paired observations from normal limits at a critical value. This
module asks how often that rule nominates a candidate whose true effect sits exactly on the boundary of one
requirement while the other requirement is strongly favourable, and how often it nominates a candidate with a true
effect. It takes the attempt records it models by argument and reads nothing else, so it can be rerun on any data.

A simulated study draws every task's pairs from a `World`, a per-task model built from recorded attempts, with the
candidate's true success difference and cost ratio set exactly (not approximately) on the equal-task means. Each study
goes through the same `bench.stats` code the controller runs. What a study keeps are four numbers: the largest
critical value at which each requirement would still pass. A nomination at critical value c needs both numbers of its
route to exceed c, so one set of draws gives the false pass rate at every c.

Each requirement a nomination rests on has its own critical value. The cost and correctness requirements share the value
selected on the route-joint false pass rates of all 16 null cells. The resource-success requirement, whose limit is wider than
its route's margin at that shared value, has a value of its own, selected on its own four boundary cells alone (a conservative
rate, since a nomination needs the cost requirement too). Selection is on calibration draws, on a 0.01 grid, no lower than
the nominal one-sided normal value, with every cell's false pass rate and 95% upper bound no higher than the selection target.
The check is on separate fixed-seed draws: every null cell, and every cell with both endpoints of a route on their null
boundaries at once, must show a 95% upper bound on its false nomination rate no higher than the screening level. The check
qualifies the simulated worlds only; it does not establish a study-wide false-nomination rate, conditional validity after
feedback on the same tasks, or generalization to other tasks.

The defaults are the draws, seed and selection target of the calibration `bench/calibration/decision-rule.json` records, so
rerunning with only the records file reproduces it. The report also says, for owner review, in which simulated worlds the
resource route's joint power at a true 20% cost cut is below 80%; that figure changes nothing in the rule.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import random
import statistics
import sys
from typing import Iterable, Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import research
from bench.manifest import CORE_TASK_IDS, canonical_json
from bench.stats import (BASELINE, CANDIDATE, ENDPOINTS, NOMINAL_CRITICAL_VALUE, ROUTE_ENDPOINTS, RULE_SHA256, SCREENING_LEVEL,
                         Limits, Observation, Pair, mean_difference_limits, undefined_uncertainty)
from bench.trial_records import decode_record_json

SCENARIOS = ("empirical_aa", "smoothed_aa", "cheap_failures", "shared_run_shocks")
# What the committed calibration used; the command-line defaults.
SEED = 1729
CALIBRATION_DRAWS = 30000
VALIDATION_DRAWS = 60000
SELECTION_TARGET = 0.004
COST_CUTS = (0.10, 0.20, 0.30)
# The endpoint a null cell puts on its boundary, and the endpoints whose critical value is selected on their own cells.
BOUNDARY_ENDPOINT = {"resource success boundary": "resource_success", "resource cost boundary": "cost",
                     "correctness success boundary": "correctness_success", "correctness cost boundary": "cost_tolerance"}
OWN_VALUE = ("resource_success",)
# A true cost cut of this size should be nominated by the resource route at least this often, or the owner reviews the rule.
REVIEW_COST_CUT = 0.20
REVIEW_POWER = 0.8
EXPERIMENT = "simulated"
FAILURE_COST_FACTOR = 0.3
PAIR_SHOCK_SIGMA = 0.3
BLOCK_SHOCK_SIGMA = 0.15
BLOCK_REPETITIONS = 2
TASK_EFFECT_SIGMA = 0.3
MINIMUM_LOGNORMAL_OBSERVATIONS = 3


@dataclass(frozen=True)
class Attempt:
    """One recorded attempt with both measurements known."""
    task: str
    cost: float
    success: bool


def read_attempts(records: Iterable[Mapping[str, object]]) -> tuple[list[Attempt], int]:
    """Attempts from records with `task`, `cost` and `success`; a record with an unknown value is counted, never filled.

    A record's values must be ones the rule itself accepts (`stats.Observation`), so a malformed record is refused here
    and not simulated."""
    attempts, unknown = [], 0
    for record in records:
        task, cost, success = (record.get(name) for name in ("task", "cost", "success"))
        Observation(EXPERIMENT, task, 0, BASELINE, cost=cost, success=success)
        if cost is None or success is None:
            unknown += 1
            continue
        attempts.append(Attempt(task, float(cost), success))
    return attempts, unknown


class Empirical:
    """Resamples recorded costs."""

    def __init__(self, costs: Sequence[float]) -> None:
        self.costs = tuple(costs)
        self.mean = statistics.mean(self.costs)

    def sample(self, rng: random.Random) -> float:
        return rng.choice(self.costs)


class LogNormal:
    def __init__(self, mu: float, sigma: float) -> None:
        self.mu, self.sigma = mu, sigma
        self.mean = math.exp(mu + sigma * sigma / 2)

    def sample(self, rng: random.Random) -> float:
        return rng.lognormvariate(self.mu, self.sigma)


class Scaled:
    """A cost law with every cost multiplied by a constant."""

    def __init__(self, law: Empirical | LogNormal, factor: float) -> None:
        self.law, self.factor = law, factor
        self.mean = law.mean * factor

    def sample(self, rng: random.Random) -> float:
        return self.law.sample(rng) * self.factor


@dataclass(frozen=True)
class TaskModel:
    success_probability: float
    success_cost: Empirical | LogNormal | Scaled
    failure_cost: Empirical | LogNormal | Scaled

    def mean_cost(self, success_probability: float) -> float:
        return success_probability * self.success_cost.mean + (1 - success_probability) * self.failure_cost.mean


@dataclass(frozen=True)
class World:
    """Per-task attempt models plus the shocks both arms of a pair share."""
    models: Mapping[str, TaskModel]
    pair_sigma: float = 0.0
    block_sigma: float = 0.0
    task_effect_sigma: float = 0.0


def _unit_mean_lognormal(rng: random.Random, sigma: float) -> float:
    return rng.lognormvariate(-sigma * sigma / 2, sigma) if sigma else 1.0


def build_world(scenario: str, attempts: Sequence[Attempt], tasks: Sequence[str]) -> World:
    """The per-task model of a scenario. Every task needs at least one recorded attempt.

    empirical_aa: success probability and costs resampled from the task's recorded attempts, success-conditional.
    smoothed_aa: success probability (successes + 1) / (attempts + 2), and a log-normal cost whose spread shrinks
        toward the pooled spread, independent of success.
    cheap_failures: the empirical world with every failed attempt costing a fraction of what it cost.
    shared_run_shocks: the empirical world plus a mean-one shock on both arms of a pair, a mean-one shock on both arms
        of a block of repetitions shared by every task, and a fixed per-task spread in the candidate's cost effect.
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"scenario must be one of {SCENARIOS}")
    by_task = {task: [attempt for attempt in attempts if attempt.task == task] for task in tasks}
    if empty := [task for task, rows in by_task.items() if not rows]:
        raise ValueError(f"no recorded attempt for tasks {empty}")
    models = {}
    if scenario == "smoothed_aa":
        residuals, degrees = 0.0, 0
        for rows in by_task.values():
            logs = [math.log(row.cost) for row in rows if row.cost > 0]
            if len(logs) >= 2:
                center = statistics.mean(logs)
                residuals += sum((value - center) ** 2 for value in logs)
                degrees += len(logs) - 1
        pooled = math.sqrt(residuals / degrees) if degrees else 0.0
    for task, rows in by_task.items():
        wins = [row.cost for row in rows if row.success]
        losses = [row.cost for row in rows if not row.success]
        if scenario == "smoothed_aa":
            positive = [math.log(row.cost) for row in rows if row.cost > 0]
            own = statistics.pstdev(positive) if len(positive) >= MINIMUM_LOGNORMAL_OBSERVATIONS else pooled
            sigma = math.sqrt((own * own + pooled * pooled) / 2)
            law = LogNormal(statistics.mean(positive) if positive else math.log(1e-9), sigma)
            models[task] = TaskModel((len(wins) + 1) / (len(rows) + 2), law, law)
            continue
        success_cost = Empirical(wins or losses)
        failure_cost = Empirical(losses or wins)
        if scenario == "cheap_failures":
            failure_cost = Scaled(failure_cost, FAILURE_COST_FACTOR)
        models[task] = TaskModel(len(wins) / len(rows), success_cost, failure_cost)
    if scenario == "shared_run_shocks":
        return World(models, PAIR_SHOCK_SIGMA, BLOCK_SHOCK_SIGMA, TASK_EFFECT_SIGMA)
    return World(models)


@dataclass(frozen=True)
class Cell:
    """One simulated condition: the candidate's true equal-task mean success difference (a fraction) and the ratio of
    its equal-task mean cost to the baseline's."""
    scenario: str
    success_difference: float
    cost_ratio: float

    @property
    def name(self) -> str:
        return f"{self.scenario}/success{self.success_difference:+.4f}/cost{self.cost_ratio:.4f}"


@dataclass(frozen=True)
class Plan:
    """The candidate's per-task true success probability and cost multiplier that realize a Cell exactly."""
    success_probability: Mapping[str, float]
    cost_scale: Mapping[str, float]


def plan_candidate(world: World, cell: Cell, rng: random.Random) -> Plan:
    """Shift each task's success probability in proportion to its headroom so the equal-task mean difference is exactly
    `success_difference`, then scale the candidate's cost so the equal-task mean cost ratio is exactly `cost_ratio`.

    A request the world's headroom cannot meet is refused, not clipped: clipping would move the true effect off the
    boundary the cell claims to sit on.
    """
    base = {task: model.success_probability for task, model in world.models.items()}
    delta = cell.success_difference
    if delta >= 0:
        headroom = statistics.mean(1 - p for p in base.values())
        share = delta / headroom if headroom > 0 else (0.0 if delta == 0 else math.inf)
        candidate = {task: p + share * (1 - p) for task, p in base.items()}
    else:
        mean = statistics.mean(base.values())
        share = -delta / mean if mean > 0 else math.inf
        candidate = {task: p * (1 - share) for task, p in base.items()}
    if share > 1:
        raise ValueError("the world's headroom cannot realize the requested success difference")
    spread = {task: _unit_mean_lognormal(rng, world.task_effect_sigma) for task in world.models}
    baseline_mean = statistics.mean(model.mean_cost(base[task]) for task, model in world.models.items())
    unscaled = statistics.mean(spread[task] * model.mean_cost(candidate[task]) for task, model in world.models.items())
    if unscaled <= 0:
        raise ValueError("the candidate's cost cannot be scaled from a zero mean")
    scale = cell.cost_ratio * baseline_mean / unscaled
    return Plan(candidate, {task: scale * spread[task] for task in world.models})


def draw_study(world: World, plan: Plan, rng: random.Random, repetitions: int) -> dict[str, list[Pair]]:
    """One simulated study: `repetitions` pairs for every task. Both arms of a pair share the pair's and the block's shock."""
    blocks = [_unit_mean_lognormal(rng, world.block_sigma) for _ in range(math.ceil(repetitions / BLOCK_REPETITIONS))]
    study = {}
    for task, model in world.models.items():
        rows = []
        for repetition in range(repetitions):
            shock = blocks[repetition // BLOCK_REPETITIONS] * _unit_mean_lognormal(rng, world.pair_sigma)
            baseline_ok = rng.random() < model.success_probability
            candidate_ok = rng.random() < plan.success_probability[task]
            baseline_cost = (model.success_cost if baseline_ok else model.failure_cost).sample(rng) * shock
            candidate_cost = ((model.success_cost if candidate_ok else model.failure_cost).sample(rng) * shock *
                              plan.cost_scale[task])
            rows.append(Pair(Observation(EXPERIMENT, task, repetition, BASELINE, cost=baseline_cost, success=baseline_ok),
                             Observation(EXPERIMENT, task, repetition, CANDIDATE, cost=candidate_cost, success=candidate_ok)))
        study[task] = rows
    return study


@dataclass(frozen=True)
class Ceilings:
    """For one study, the largest critical value at which each requirement would still pass, or -inf when the study's
    uncertainty is undefined or its cost standard error is zero (inconclusive at every critical value).

    resource_success is L(S) > -margin, correctness_success is L(S) > 0, cost is U(C) < 0 and cost_tolerance is
    U(E) < 0. A route nominates at critical value c when both of its requirements' ceilings exceed c.
    """
    resource_success: float
    correctness_success: float
    cost: float
    cost_tolerance: float

    def route(self, name: str) -> float:
        return (min(self.resource_success, self.cost) if name == "resource" else
                min(self.correctness_success, self.cost_tolerance))


def _ceiling(limits: Limits, bound: float, below: bool) -> float:
    """The largest c with `estimate - c * se > bound` (below=False) or `estimate + c * se < bound` (below=True)."""
    gap = (bound - limits.estimate) if below else (limits.estimate - bound)
    return gap / limits.standard_error if limits.standard_error > 0 else -math.inf


def study_ceilings(study: Mapping[str, Sequence[Pair]], *, margin: float, tolerance: float) -> Ceilings:
    """The ceilings of one study. A ceiling is a ratio of an estimate to its standard error, so the critical value the limits
    are formed at plays no part; `margin` is the resource route's."""
    success = mean_difference_limits(study, "success", critical_value=NOMINAL_CRITICAL_VALUE)
    cost = mean_difference_limits(study, "cost", critical_value=NOMINAL_CRITICAL_VALUE)
    contrast = mean_difference_limits(study, "cost", baseline_weight=1 + tolerance, critical_value=NOMINAL_CRITICAL_VALUE)
    if undefined_uncertainty(cost, contrast, success):
        return Ceilings(-math.inf, -math.inf, -math.inf, -math.inf)
    return Ceilings(_ceiling(success, -margin, False), _ceiling(success, 0.0, False),
                    _ceiling(cost, 0.0, True), _ceiling(contrast, 0.0, True))


def nominated(ceilings: Ceilings, route: str, critical_values: Mapping[str, float]) -> bool:
    """Whether the route nominates a study with these ceilings: each of its two requirements passes at its own critical value."""
    return all(critical_values[endpoint] < getattr(ceilings, endpoint) for endpoint in ROUTE_ENDPOINTS[route])


def seed_of(*parts: object) -> int:
    """A reproducible integer seed from labelled parts, independent of the interpreter's hash randomization."""
    return int.from_bytes(hashlib.sha256("/".join(map(str, parts)).encode()).digest()[:8], "big")


def run_cell(attempts: Sequence[Attempt], tasks: Sequence[str], cell: Cell, *, draws: int, seed: int, repetitions: int,
             margin: float, tolerance: float) -> list[Ceilings]:
    """Ceilings of `draws` simulated studies of one cell."""
    world = build_world(cell.scenario, attempts, tasks)
    rng = random.Random(seed)
    plan = plan_candidate(world, cell, rng)
    return [study_ceilings(draw_study(world, plan, rng, repetitions), margin=margin, tolerance=tolerance) for _ in range(draws)]


def binomial_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), summed in log space."""
    if p <= 0:
        return 1.0
    if p >= 1:
        return 1.0 if k >= n else 0.0
    log_p, log_q = math.log(p), math.log1p(-p)
    total = 0.0
    for i in range(k + 1):
        total += math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q)
    return min(total, 1.0)


def upper_bound(successes: int, trials: int, confidence: float = 0.95) -> float:
    """The one-sided Clopper-Pearson upper confidence bound on a probability."""
    if not 0 <= successes <= trials or trials <= 0 or not 0 < confidence < 1:
        raise ValueError("invalid binomial count or confidence")
    if successes == trials:
        return 1.0
    low, high = successes / trials, 1.0
    for _ in range(80):
        middle = (low + high) / 2
        if binomial_cdf(successes, trials, middle) > 1 - confidence:
            low = middle
        else:
            high = middle
    return high


def exceed_count(sorted_ceilings: Sequence[float], critical_value: float) -> int:
    """How many ceilings exceed the critical value (a ceiling equal to it does not pass)."""
    return len(sorted_ceilings) - bisect_right(sorted_ceilings, critical_value)


def select_critical_value(null_ceilings: Mapping[str, tuple[str, Sequence[float]]], *, target: float,
                          floor: float = NOMINAL_CRITICAL_VALUE, step: float = 0.01, limit: float = 12.0,
                          confidence: float = 0.95) -> float | None:
    """The smallest critical value on a grid of `step`, no lower than `floor`, at which every null cell's false pass
    upper bound is at most `target`. `null_ceilings` maps a cell name to its (route, per-study ceilings).
    Returns None when no value up to `limit` suffices."""
    ordered = {name: sorted(values) for name, (route, values) in null_ceilings.items()}
    index = math.ceil(floor / step)
    while (value := round(index * step, 10)) <= limit:
        counts = [(exceed_count(values, value), len(values)) for values in ordered.values()]
        # An upper bound is never below the observed rate, so a rate above the target fails without computing it.
        if all(count / total <= target and upper_bound(count, total, confidence) <= target for count, total in counts):
            return value
        index += 1
    return None


def select_critical_values(cells: Mapping[str, tuple[str, str, Sequence[Ceilings]]], *, target: float) -> dict[str, float] | None:
    """A critical value for each endpoint, from the calibration draws of the null cells (`cells` maps a cell name to its label,
    route and per-study ceilings). The endpoints in `OWN_VALUE` each take the smallest value that holds on their own boundary
    cells alone; the rest share the smallest value that holds on the route-joint ceilings of every cell. None when any
    selection finds no value."""
    shared = select_critical_value({name: (route, [row.route(route) for row in found]) for name, (_, route, found) in cells.items()},
                                   target=target)
    values = dict.fromkeys(ENDPOINTS, shared)
    for endpoint in OWN_VALUE:
        values[endpoint] = select_critical_value(
            {name: (route, [getattr(row, endpoint) for row in found]) for name, (label, route, found) in cells.items()
             if BOUNDARY_ENDPOINT[label] == endpoint}, target=target)
    return None if None in values.values() else values


def evaluate(cell_ceilings: Sequence[Ceilings], route: str, critical_values: Mapping[str, float], *,
             confidence: float = 0.95) -> dict:
    """The nomination rate of one cell at the critical values, with its upper bound."""
    count = sum(nominated(row, route, critical_values) for row in cell_ceilings)
    return {"draws": len(cell_ceilings), "nominations": count, "rate": count / len(cell_ceilings),
            "upper_bound": upper_bound(count, len(cell_ceilings), confidence)}


def endpoint_power(cell_ceilings: Sequence[Ceilings], critical_values: Mapping[str, float]) -> dict[str, float]:
    """The share of studies in which each requirement passes alone at its critical value, and each route's two jointly."""
    n = len(cell_ceilings)
    return {name: sum(critical_values[name] < getattr(row, name) for row in cell_ceilings) / n for name in ENDPOINTS} | {
        f"{route}_joint": sum(nominated(row, route, critical_values) for row in cell_ceilings) / n for route in ROUTE_ENDPOINTS}


def null_cells(headroom: float, *, margin: float, tolerance: float) -> list[tuple[str, str, Cell]]:
    """(label, route, cell) for each scenario and each endpoint at its null boundary with the other strongly favourable.

    The strongly favourable success gain is 80% of the world's mean headroom, so it is attainable in any world."""
    favourable = 0.8 * headroom
    cells = []
    for scenario in SCENARIOS:
        cells += [
            ("resource success boundary", "resource", Cell(scenario, -margin, 0.5)),
            ("resource cost boundary", "resource", Cell(scenario, favourable, 1.0)),
            ("correctness success boundary", "correctness", Cell(scenario, 0.0, 0.7)),
            ("correctness cost boundary", "correctness", Cell(scenario, favourable, 1 + tolerance))]
    return cells


def joint_cells(*, margin: float, tolerance: float) -> list[tuple[str, str, Cell]]:
    """(label, route, cell) for each scenario with both endpoints of a route on their null boundaries at once, which the
    selection does not use: it checks the nomination rate when the endpoints have separate critical values."""
    return [cell for scenario in SCENARIOS for cell in (
        ("resource both boundaries", "resource", Cell(scenario, -margin, 1.0)),
        ("correctness both boundaries", "correctness", Cell(scenario, 0.0, 1 + tolerance)))]


def cut_label(cut: float) -> str:
    return f"cost cut {round(cut * 100)}%"


def power_cells(headroom: float, *, task_count: int) -> list[tuple[str, Cell]]:
    """(label, cell) for correctness fixes of whole tasks (one task is 1 / task_count of the mean) and the `COST_CUTS` with
    success unchanged. A fix larger than the world's headroom is limited to 99% of it and labelled so."""
    cells = []
    for scenario in SCENARIOS:
        for tasks in (1, 2, 3, 4):
            gain = tasks / task_count
            limited = gain > 0.99 * headroom
            cells.append((f"correctness fix of {tasks} task(s)" + (" limited by headroom" if limited else ""),
                          Cell(scenario, min(gain, 0.99 * headroom), 1.0)))
        for cut in COST_CUTS:
            cells.append((cut_label(cut), Cell(scenario, 0.0, 1 - cut)))
    return cells


def joint_power_review(power: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """The resource route's joint power at a true `REVIEW_COST_CUT` cost cut with success unchanged, in each simulated world,
    and the worlds in which it is below `REVIEW_POWER`. Information for the owner; nothing in the rule reads it."""
    rows = [row for row in power if row["cell"] == cut_label(REVIEW_COST_CUT)]
    if not rows:
        raise ValueError("the power cells hold no review cost cut")
    joint = {row["scenario"]: row["resource_joint"] for row in rows}
    below = [scenario for scenario, value in joint.items() if value < REVIEW_POWER]
    return {"true_cost_cut": REVIEW_COST_CUT, "resource_route_joint_power": joint,
            "cost_endpoint_power": {row["scenario"]: row["cost"] for row in rows}, "threshold": REVIEW_POWER,
            "minimum_resource_route_joint_power": min(joint.values()), "worlds_below_threshold": below,
            "hold_for_review": bool(below)}


def _job(arguments: tuple) -> list[Ceilings]:
    return run_cell(*arguments[:3], **arguments[3])


def calibrate(attempts: Sequence[Attempt], tasks: Sequence[str], *, margin: float, tolerance: float, repetitions: int,
              calibration_draws: int, validation_draws: int, target: float, seed: int, workers: int = 1) -> dict:
    """Select the critical values on calibration draws and check them on separate fixed-seed draws.

    `margin` is the resource route's success margin. Returns a JSON-safe report: the selected value of each endpoint (None
    when a selection finds none), the false nomination rate and upper bound of each null cell and of each cell with both
    endpoints on their boundaries, on the validation draws, whether every upper bound is within the screening level, the power
    of each requirement and of each route at the selected values (the nominal value when none was selected), the parameters
    and the rule they were run against, and the joint-power review.
    """
    attempts = tuple(attempts)
    world = build_world("empirical_aa", attempts, tasks)
    headroom = statistics.mean(1 - model.success_probability for model in world.models.values())
    nulls = null_cells(headroom, margin=margin, tolerance=tolerance)
    joints = joint_cells(margin=margin, tolerance=tolerance)
    powers = power_cells(headroom, task_count=len(tasks))
    options = {"repetitions": repetitions, "margin": margin, "tolerance": tolerance}

    def job(phase: str, label: str, route: str | None, cell: Cell, draws: int) -> tuple[tuple, tuple]:
        return ((attempts, tasks, cell, {"draws": draws, "seed": seed_of(seed, phase, label, cell.name), **options}),
                (phase, label, route, cell))

    jobs = [job(phase, label, route, cell, count) for label, route, cell in nulls
            for phase, count in (("calibration", calibration_draws), ("validation", validation_draws))]
    jobs += [job("joint", label, route, cell, validation_draws) for label, route, cell in joints]
    jobs += [job("power", label, None, cell, validation_draws) for label, cell in powers]
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_job, [arguments for arguments, _ in jobs]))
    else:
        outcomes = [_job(arguments) for arguments, _ in jobs]
    results = {(phase, label, cell.name): found for (_, (phase, label, route, cell)), found in zip(jobs, outcomes)}
    selected = select_critical_values({f"{label} / {cell.name}": (label, route, results[("calibration", label, cell.name)])
                                       for label, route, cell in nulls}, target=target)
    values = dict.fromkeys(ENDPOINTS, NOMINAL_CRITICAL_VALUE) if selected is None else selected
    checks = []
    for label, route, cell in nulls:
        found = results[("validation", label, cell.name)]
        endpoint = BOUNDARY_ENDPOINT[label]
        alone = sum(values[endpoint] < getattr(row, endpoint) for row in found)
        checks.append({"cell": label, "scenario": cell.scenario, "route": route, "endpoint": endpoint,
                       "success_difference": cell.success_difference, "cost_ratio": cell.cost_ratio,
                       **evaluate(found, route, values), "endpoint_alone_nominations": alone,
                       "endpoint_alone_upper_bound": upper_bound(alone, len(found))})
    joint_checks = [{"cell": label, "scenario": cell.scenario, "route": route, "success_difference": cell.success_difference,
                     "cost_ratio": cell.cost_ratio, **evaluate(results[("joint", label, cell.name)], route, values)}
                    for label, route, cell in joints]
    for check in (*checks, *joint_checks):
        check["within_screening_level"] = check["upper_bound"] <= SCREENING_LEVEL
    power = [{"cell": label, "scenario": cell.scenario, "success_difference": cell.success_difference,
              "cost_ratio": cell.cost_ratio, "draws": validation_draws,
              **endpoint_power(results[("power", label, cell.name)], values)} for label, cell in powers]
    return {"selected_critical_values": selected, "evaluated_critical_values": values,
            "nominal_critical_value": NOMINAL_CRITICAL_VALUE, "screening_level": SCREENING_LEVEL, "selection_target": target,
            "headroom": headroom, "null_cells": checks, "joint_cells": joint_checks,
            "all_within_screening_level": selected is not None and all(check["within_screening_level"] for check in (*checks, *joint_checks)),
            "power": power, "review": joint_power_review(power), "rule_sha256": RULE_SHA256,
            "parameters": {"seed": seed, "calibration_draws": calibration_draws, "validation_draws": validation_draws,
                           "repetitions": repetitions, "resource_margin": margin, "tolerance": tolerance,
                           "scenarios": list(SCENARIOS), "tasks": list(tasks)}}


def main(argv: Sequence[str] | None = None) -> int:
    margin, tolerance = research.policy_margin_and_tolerance("resource")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", type=Path, help="JSON list of attempt records with task, cost and success")
    parser.add_argument("--tasks", nargs="+", default=list(CORE_TASK_IDS))
    parser.add_argument("--repetitions", type=int, default=research.POLICY["repetitions"])
    parser.add_argument("--margin", type=float, default=margin, help="the resource route's success margin (a fraction)")
    parser.add_argument("--tolerance", type=float, default=tolerance)
    parser.add_argument("--calibration-draws", type=int, default=CALIBRATION_DRAWS)
    parser.add_argument("--validation-draws", type=int, default=VALIDATION_DRAWS)
    parser.add_argument("--target", type=float, default=SELECTION_TARGET)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args(argv)
    data = args.records.read_bytes()
    attempts, unknown = read_attempts(decode_record_json(data))
    report = calibrate(attempts, args.tasks, margin=args.margin, tolerance=args.tolerance, repetitions=args.repetitions,
                       calibration_draws=args.calibration_draws, validation_draws=args.validation_draws,
                       target=args.target, seed=args.seed, workers=args.workers)
    report.update(records_sha256=hashlib.sha256(data).hexdigest(), attempts=len(attempts), unknown_attempts_left_out=unknown)
    print(canonical_json(report))
    return 0 if report["all_within_screening_level"] else 1


if __name__ == "__main__":
    # Run the importable module, so a worker process pickles the classes it returns under a name it can import again.
    from bench.decision_calibration import main as run
    raise SystemExit(run())
