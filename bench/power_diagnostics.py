"""Offline power diagnostics for the research decision rule, by simulation.

The rule in `bench.stats` is a set of fixed-horizon product tests. Its validity is a theorem about independent pairs and
nothing here supports, calibrates or replaces it: no threshold or margin is chosen from these draws. This module
only asks how often the rule would pass each endpoint, and nominate, when a candidate has a stated true effect in a simulated
world built from recorded attempts. Every number it reports is a diagnostic of those worlds, not a probability for a real
study, and the shared-shock world, whose pairs are not independent, is a dependence sensitivity check outside the proof.

A simulated study draws every task's pairs from a `World`, a per-task model built from recorded attempts, with the candidate's
true success difference and cost ratio set exactly (not approximately) on the equal-task means, and goes through the same
`bench.stats.decide` the controller runs. A success cell states its true effect as `mean_success_gain_points`, spread over the
tasks in proportion to their headroom, in multiples of 1 / task_count of the mean; no cell fixes a particular task. A cost cell
states a nominal raw cut. The cost tests read the capped utility, so every cell also reports the expected effect actually
tested, after the cap and the scaling, computed analytically from the world, beside the Monte Carlo draws. The power of each
endpoint and the joint power of each route are reported separately, each with its Monte Carlo uncertainty; a route's joint
power cannot exceed either of its endpoints.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import math
from pathlib import Path
import random
import statistics
import sys
from typing import Iterable, Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.manifest import canonical_json, sha256_text
from bench.stats import BASELINE, CANDIDATE, ROUTES, RULE_SHA256, CostSupport, Observation, Pair, decide, reaches
from bench.trial_records import decode_record_json

LABEL = ("simulation diagnostic only: the power of the fixed-horizon tests in simulated worlds; it supports no claim of validity "
         "and gives no nomination probability for a real study")
SCENARIOS = ("empirical_aa", "smoothed_aa", "cheap_failures", "shared_run_shocks")
# The pairs of this scenario share shocks, so the proof of the rule does not cover it: it is a dependence sensitivity check.
DEPENDENT_SCENARIOS = ("shared_run_shocks",)
SEED = 1729
DRAWS = 2000
# The true mean success gains, in multiples of 1 / task_count of the mean, and the nominal raw cost cuts.
GAIN_SHARES = (1, 2, 3, 4)
COST_CUTS = (0.0, 0.10, 0.20, 0.30)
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
ENDPOINTS = tuple(f"{route}_{endpoint}" for route in ROUTES for endpoint in ("success", "cost"))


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
    its equal-task mean raw cost to the baseline's."""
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
    effect the cell claims.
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


def _capped_lognormal(mu: float, sigma: float, cap: float) -> tuple[float, float]:
    """(E[min(X, cap)], P(X > cap)) for X = exp(N(mu, sigma ** 2)); a zero sigma is the constant exp(mu)."""
    if sigma == 0:
        value = math.exp(mu)
        return min(value, cap), float(value > cap)
    normal = statistics.NormalDist()
    z = (math.log(cap) - mu) / sigma
    tail = normal.cdf(-z)
    return math.exp(mu + sigma * sigma / 2) * normal.cdf(z - sigma) + cap * tail, tail


def _capped_moments(law: Empirical | LogNormal | Scaled, factor: float, shock_variance: float, cap: float) -> tuple[float, float]:
    """(expected capped cost, probability of exceeding the cap) of one attempt drawn from `law`, times `factor`, times a
    mean-one log-normal shock of the given variance."""
    if isinstance(law, Scaled):
        return _capped_moments(law.law, factor * law.factor, shock_variance, cap)
    if isinstance(law, LogNormal):
        return _capped_lognormal(law.mu + math.log(factor) - shock_variance / 2, math.sqrt(law.sigma ** 2 + shock_variance), cap)
    if shock_variance == 0:  # each recorded cost scaled as a draw scales it: a log/exp round trip could carry it across the cap
        return (statistics.mean(min(cost * factor, cap) for cost in law.costs),
                statistics.mean(float(cost * factor > cap) for cost in law.costs))
    found = [_capped_lognormal(math.log(cost * factor) - shock_variance / 2, math.sqrt(shock_variance), cap) if cost > 0
             else (0.0, 0.0) for cost in law.costs]
    return statistics.mean(value for value, _ in found), statistics.mean(tail for _, tail in found)


def expected_effects(world: World, plan: Plan, cell: Cell, cap: float) -> dict[str, float]:
    """The effect a cell actually tests, computed from the world and not drawn: the true success difference, the nominal raw
    cost cut, and the equal-task mean cost of each arm after the cap with the cut that leaves. Once the cap bites that cut can
    differ from the nominal one in either direction, since the candidate's success mix moves its costs too. Both arms carry the
    shocks of the world; the cap applies to each attempt."""
    shock_variance = world.pair_sigma ** 2 + world.block_sigma ** 2
    baseline, candidate, exceed = [], [], []
    for task, model in world.models.items():
        scale = plan.cost_scale[task]
        base_ok, cand_ok = model.success_probability, plan.success_probability[task]
        base_win, base_loss = (_capped_moments(law, 1.0, shock_variance, cap) for law in (model.success_cost, model.failure_cost))
        cand_win, cand_loss = (_capped_moments(law, scale, shock_variance, cap) for law in (model.success_cost, model.failure_cost))
        baseline.append(base_ok * base_win[0] + (1 - base_ok) * base_loss[0])
        candidate.append(cand_ok * cand_win[0] + (1 - cand_ok) * cand_loss[0])
        exceed += [base_ok * base_win[1] + (1 - base_ok) * base_loss[1], cand_ok * cand_win[1] + (1 - cand_ok) * cand_loss[1]]
    capped_baseline, capped_candidate = statistics.mean(baseline), statistics.mean(candidate)
    return {"success_difference_points": 100 * (statistics.mean(plan.success_probability.values()) -
                                                statistics.mean(model.success_probability for model in world.models.values())),
            "nominal_raw_cost_cut": round(1 - cell.cost_ratio, 12), "baseline_capped_mean_usd": capped_baseline,
            "candidate_capped_mean_usd": capped_candidate, "capped_cost_cut": 1 - capped_candidate / capped_baseline,
            "cap_exceedance_probability": statistics.mean(exceed)}


def seed_of(*parts: object) -> int:
    """A reproducible integer seed from labelled parts, independent of the interpreter's hash randomization."""
    return int(sha256_text("/".join(map(str, parts)))[:16], 16)


_WILSON_Z = statistics.NormalDist().inv_cdf(0.975)


def wilson_interval(passed: int, draws: int) -> list[float]:
    """The 95% Wilson score interval of a simulated proportion. It describes Monte Carlo precision, not the rule's validity."""
    if not 0 <= passed <= draws or draws <= 0:
        raise ValueError("invalid count")
    z = _WILSON_Z
    p = passed / draws
    denominator = 1 + z * z / draws
    center = (p + z * z / (2 * draws)) / denominator
    radius = z * math.sqrt(p * (1 - p) / draws + z * z / (4 * draws * draws)) / denominator
    return [0.0 if passed == 0 else max(0.0, center - radius), 1.0 if passed == draws else min(1.0, center + radius)]


def power(passed: int, draws: int) -> dict[str, object]:
    return {"passed": passed, "draws": draws, "power": passed / draws,
            "monte_carlo_standard_error": math.sqrt((passed / draws) * (1 - passed / draws) / draws),
            "wilson_95": wilson_interval(passed, draws)}


def study_passes(study: Mapping[str, Sequence[Pair]], *, tasks: Sequence[str], repetitions: int, margins: Mapping[str, Fraction],
                 tolerance: Fraction, support: CostSupport) -> dict[str, bool]:
    """Which endpoints, and which routes jointly, one simulated study passes, from the rule's own gates: the route's success
    nomination gate, its cost nomination gate, and the nomination the rule gives."""
    passes = {}
    for route in ROUTES:
        decision = decide(study, route=route, tasks=tasks, repetitions=repetitions, margin=margins[route],
                          tolerance=tolerance, cost_support=support)
        for endpoint in ("success", "cost"):
            gate = decision.gates[f"nomination_{endpoint}"]
            passes[f"{route}_{endpoint}"] = reaches(gate.evidence, gate.threshold)
        passes[f"{route}_joint"] = decision.label == "nominated"
    return passes


def run_cell(attempts: Sequence[Attempt], tasks: Sequence[str], cell: Cell, *, draws: int, seed: int, repetitions: int,
             margins: Mapping[str, Fraction], tolerance: Fraction, support: CostSupport) -> dict[str, object]:
    """The expected effect of one cell and the number of `draws` simulated studies passing each endpoint and each route."""
    world = build_world(cell.scenario, attempts, tasks)
    rng = random.Random(seed)
    plan = plan_candidate(world, cell, rng)
    counts = dict.fromkeys((*ENDPOINTS, *(f"{route}_joint" for route in ROUTES)), 0)
    for _ in range(draws):
        found = study_passes(draw_study(world, plan, rng, repetitions), tasks=tasks, repetitions=repetitions, margins=margins,
                             tolerance=tolerance, support=support)
        for name in counts:
            counts[name] += found[name]
    return {"expected": expected_effects(world, plan, cell, float(support.cap)), "draws": draws, "counts": counts}


def power_cells(headroom: float, *, task_count: int) -> list[tuple[str, str, Cell]]:
    """(kind, label, cell) for the success gains `GAIN_SHARES` / task_count and the `COST_CUTS`, in each scenario, each with the
    other effect at zero. A gain the world's headroom cannot give is limited to 99% of it and labelled so, once: a larger gain
    the headroom limits too would repeat the same cell. The label names the mean success gain in points the cell has."""
    cells = []
    ceiling = 0.99 * headroom
    for scenario in SCENARIOS:
        gains = []
        for share in GAIN_SHARES:
            gain = min(share / task_count, ceiling)
            if gain in gains:
                continue
            gains.append(gain)
            label = f"mean success gain {gain * 100:.4f} points" + (" limited by headroom" if share / task_count > ceiling else "")
            cells.append(("success_gain", label, Cell(scenario, gain, 1.0)))
        for cut in COST_CUTS:
            cells.append(("cost_cut", f"nominal raw cost cut {round(cut * 100)}%", Cell(scenario, 0.0, 1 - cut)))
    return cells


def joint_power_review(cells: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """The resource route's joint power at a true `REVIEW_COST_CUT` nominal cost cut with success unchanged, in each simulated
    world, and the worlds in which it is below `REVIEW_POWER`. Information for the owner; nothing in the rule reads it."""
    rows = [row for row in cells if row["kind"] == "cost_cut" and row["nominal_raw_cost_cut"] == REVIEW_COST_CUT]
    if not rows:
        raise ValueError("the power cells hold no review cost cut")
    joint = {row["scenario"]: row["joint_power"]["resource"]["power"] for row in rows}
    below = [scenario for scenario, value in joint.items() if value < REVIEW_POWER]
    return {"nominal_raw_cost_cut": REVIEW_COST_CUT, "resource_route_joint_power": joint,
            "cost_endpoint_power": {row["scenario"]: row["endpoint_power"]["resource_cost"]["power"] for row in rows},
            "threshold": REVIEW_POWER, "minimum_resource_route_joint_power": min(joint.values()),
            "worlds_below_threshold": below, "hold_for_review": bool(below)}


def _job(arguments: tuple) -> dict[str, object]:
    return run_cell(*arguments[:3], **arguments[3])


def diagnose(attempts: Sequence[Attempt], tasks: Sequence[str], *, repetitions: int, margins: Mapping[str, Fraction],
             tolerance: Fraction, support: CostSupport, draws: int, seed: int, workers: int = 1) -> dict[str, object]:
    """Power of each endpoint and each route in every cell, with the expected effect each cell tests and the Monte Carlo
    uncertainty. Returns a JSON-safe report that says what it is (`LABEL`), the rule it ran against and its parameters."""
    attempts = tuple(attempts)
    headroom = statistics.mean(1 - model.success_probability for model in build_world("empirical_aa", attempts, tasks).models.values())
    cells = power_cells(headroom, task_count=len(tasks))
    options = {"repetitions": repetitions, "margins": margins, "tolerance": tolerance, "support": support}
    jobs = [(attempts, tasks, cell, {"draws": draws, "seed": seed_of(seed, label, cell.name), **options}) for _, label, cell in cells]
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            found = list(pool.map(_job, jobs))
    else:
        found = [_job(job) for job in jobs]
    rows = []
    for (kind, label, cell), result in zip(cells, found):
        counts = result["counts"]
        rows.append({"kind": kind, "cell": label, "scenario": cell.scenario,
                     "independence_proof_applies": cell.scenario not in DEPENDENT_SCENARIOS,
                     "mean_success_gain_points": result["expected"]["success_difference_points"],
                     "nominal_raw_cost_cut": round(1 - cell.cost_ratio, 12), "expected": result["expected"], "draws": result["draws"],
                     "endpoint_power": {name: power(counts[name], result["draws"]) for name in ENDPOINTS},
                     "joint_power": {route: power(counts[f"{route}_joint"], result["draws"]) for route in ROUTES}})
    return {"label": LABEL, "rule_sha256": RULE_SHA256, "headroom": headroom, "cells": rows,
            "review": joint_power_review(rows),
            "parameters": {"seed": seed, "draws_per_cell": draws, "repetitions": repetitions,
                           "margins": {route: str(margins[route]) for route in ROUTES}, "cost_tolerance": str(tolerance),
                           "cost_support": support.as_dict(), "scenarios": list(SCENARIOS), "tasks": list(tasks)}}


def main(argv: Sequence[str] | None = None) -> int:
    from bench import research  # here, not at import: a worker process re-imports this module and needs none of research
    resource_margin, tolerance = research.policy_margin_and_tolerance("resource")
    correctness_margin, _ = research.policy_margin_and_tolerance("correctness")
    support = research.policy_cost_support()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("records", type=Path, help="JSON list of attempt records with task, cost and success")
    parser.add_argument("--tasks", nargs="+", default=list(research.POLICY["tasks"]))
    parser.add_argument("--repetitions", type=int, default=research.POLICY["repetitions"])
    parser.add_argument("--resource-margin", type=Fraction, default=resource_margin, help="the resource route's success margin")
    parser.add_argument("--correctness-margin", type=Fraction, default=correctness_margin,
                        help="the correctness route's success margin (it only decides when that route rejects)")
    parser.add_argument("--tolerance", type=Fraction, default=tolerance)
    parser.add_argument("--draws", type=int, default=DRAWS, help="simulated studies per cell")
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args(argv)
    data = args.records.read_bytes()
    attempts, unknown = read_attempts(decode_record_json(data))
    report = diagnose(attempts, args.tasks, repetitions=args.repetitions,
                      margins={"resource": args.resource_margin, "correctness": args.correctness_margin}, tolerance=args.tolerance,
                      support=support, draws=args.draws, seed=args.seed,
                      workers=args.workers)
    report.update(records_sha256=hashlib.sha256(data).hexdigest(), attempts=len(attempts), unknown_attempts_left_out=unknown)
    print(canonical_json(report))
    return 0


if __name__ == "__main__":
    # Run the importable module, so a worker process pickles the classes it returns under a name it can import again.
    from bench.power_diagnostics import main as run
    raise SystemExit(run())
