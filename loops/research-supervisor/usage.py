"""Orchestration token usage from Codex rollout files.

A role comes from a launcher-stamped ``SessionBinding``, never from rollout text. Usage is the
per-response ``token_usage_record`` that Codex 0.162.0 writes when a response completes with usage.
A rollout written by any other Codex version is not parsed (``CODEX_VERSION``). Everything that could
not be observed stays a ``Gap``: a record that could not be read is never zero, and a binding is
complete only when it has no gap.
"""

from __future__ import annotations

from dataclasses import asdict, astuple, dataclass, fields
from datetime import datetime, timezone
from enum import Enum
import json
import os
from pathlib import Path
import re
import sys
from typing import Iterable, Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench.trial_records import require_quantity, require_text
from containment import CODEX_VERSION


class Role(str, Enum):
    THEORY = "theory"
    RUN = "run"


class Phase(str, Enum):
    PREPARATION = "preparation"
    GOAL = "goal"
    IMPLEMENTATION = "implementation"
    PREFLIGHT = "preflight"
    EVALUATION = "evaluation"
    CLOSURE = "closure"
    DIAGNOSIS = "diagnosis"


# Buckets for a response that no single phase owns. They sit beside the phases, so every response lands
# in exactly one bucket and the buckets always add up to the role total.
MIXED = "mixed"  # the response could have started or ended in a different phase (or a gap)
UNATTRIBUTED = "unattributed"  # the response lies outside every interval stamped for its run
UNTIMED = "untimed"  # the rollout gave no usable start or end time
BUCKETS = (*(phase.value for phase in Phase), MIXED, UNATTRIBUTED, UNTIMED)


@dataclass(frozen=True)
class SessionBinding:
    """What the launcher stamped on one session. ``session_id`` is the root thread id: child
    threads share it, and a session id equals its root thread's id."""

    run: str
    role: Role
    model: str
    effort: str
    session_id: str
    brief: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "role", Role(self.role))
        for name in ("run", "model", "effort", "session_id", "brief"):
            require_text(getattr(self, name), f"binding {name}")


@dataclass(frozen=True)
class PhaseInterval:
    """A controller-stamped phase of one run over ``[start, end)``, in seconds since the epoch."""

    run: str
    phase: Phase
    start: float
    end: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase", Phase(self.phase))
        require_text(self.run, "phase run")
        require_quantity(self.start, "phase start")
        require_quantity(self.end, "phase end")
        if not self.start < self.end:
            raise ValueError("a phase interval needs its start before its end")


@dataclass(frozen=True)
class Counters:
    """Token counters under the Codex 0.162.0 wire names. ``input_tokens`` includes ``cached_input_tokens``
    and ``cache_write_input_tokens``, and ``output_tokens`` includes ``reasoning_output_tokens``, so neither
    subset is added on top and ``total_tokens`` is input plus output. bench ``Usage`` keeps cache reads
    and creations in their own fields; here they are subsets of ``input_tokens``.

    ``cache_write_input_tokens`` is the ``input_tokens_details.cache_write_tokens`` of a Responses API
    usage object (``codex-api/src/sse/responses.rs``, rust-v0.162.0), which Codex defaults to 0. A record
    must carry it; its overlap with cached input is not stated in the source, so only
    ``cache_write_input_tokens <= input_tokens`` is required.
    """

    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int = 0

    def __add__(self, other: Counters) -> Counters:
        return Counters(*(first + second for first, second in zip(astuple(self), astuple(other))))

    def projection(self) -> dict[str, int]:
        return asdict(self)


class GapReason(str, Enum):
    NO_ROLLOUT = "no_rollout"  # a binding matched no supplied rollout
    UNREADABLE = "unreadable_rollout"
    COMPRESSED = "compressed_rollout"  # Codex 0.162.0 stores cold rollouts as .zst; the standard library cannot read them
    NO_SESSION_META = "no_session_meta"
    UNSUPPORTED_CLI_VERSION = "unsupported_cli_version"  # written by a Codex other than CODEX_VERSION; not parsed
    TRUNCATED_LINE = "truncated_line"  # the last line has no newline and does not parse
    CORRUPT_LINE = "corrupt_line"
    INVALID_RECORD = "invalid_usage_record"
    MISSING_RECORDS = "missing_usage_records"  # a cumulative counter rose past the records seen
    COUNTER_MISMATCH = "counter_mismatch"  # a cumulative counter rose by less than the response used
    TURN_WITHOUT_USAGE = "turn_without_usage"  # a turn produced model output but no usage record
    CONFLICTING_DUPLICATE = "conflicting_duplicate"
    AMBIGUOUS_BINDING = "ambiguous_binding"
    UNASSIGNED_INPUT = "unassigned_input"  # a supplied file could not be tied to any binding


@dataclass(frozen=True)
class Gap:
    """Usage that could not be observed. ``tokens_at_least`` is a floor when the size is known."""

    reason: GapReason
    count: int = 1
    tokens_at_least: int = 0

    def projection(self) -> dict[str, object]:
        return {"reason": self.reason.value, "count": self.count, "tokens_at_least": self.tokens_at_least}


def _merge(gaps: Iterable[Gap]) -> tuple[Gap, ...]:
    totals: dict[GapReason, Gap] = {}
    for gap in gaps:
        known = totals.get(gap.reason, Gap(gap.reason, 0))
        totals[gap.reason] = Gap(gap.reason, known.count + gap.count, known.tokens_at_least + gap.tokens_at_least)
    return tuple(sorted(totals.values(), key=lambda gap: gap.reason.value))


@dataclass(frozen=True)
class ResponseUsage:
    """One provider response: ids, times, model and counters only. ``start`` is the latest event known
    to precede the response, so ``[start, end]`` contains the response and may be wider than it."""

    response_id: str
    turn_id: str
    thread_id: str
    session_id: str
    model: str | None
    start: float | None
    end: float | None
    bucket: str
    counters: Counters

    def projection(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class BindingUsage:
    binding: SessionBinding
    responses: tuple[ResponseUsage, ...]
    gaps: tuple[Gap, ...]

    @property
    def complete(self) -> bool:
        """True only when nothing is known to be missing; otherwise ``observed`` is a floor."""
        return not self.gaps

    @property
    def observed(self) -> Counters:
        return sum((response.counters for response in self.responses), Counters())

    @property
    def model_mismatches(self) -> int:
        """Responses whose model is known and differs from the launcher's binding."""
        return sum(1 for response in self.responses if response.model not in (None, self.binding.model))

    def grouped(self, attribute: str) -> dict[str | None, Counters]:
        """Counters per ``bucket``, ``model`` or ``thread_id`` of the responses. Every bucket is listed,
        empty or not."""
        totals: dict[str | None, Counters] = {bucket: Counters() for bucket in BUCKETS} if attribute == "bucket" else {}
        for response in self.responses:
            key = getattr(response, attribute)
            totals[key] = totals.get(key, Counters()) + response.counters
        return totals

    def projection(self, *, responses: bool = False) -> dict[str, object]:
        observed = self.observed
        record: dict[str, object] = {
            "run": self.binding.run, "role": self.binding.role.value, "model": self.binding.model,
            "effort": self.binding.effort, "session_id": self.binding.session_id, "brief": self.binding.brief,
            "complete": self.complete,
            "tokens": {"at_least": observed.projection(), "exact": observed.projection() if self.complete else None},
            "response_count": len(self.responses),
            "model_mismatches": self.model_mismatches,
            "by_bucket": {bucket: counters.projection() for bucket, counters in self.grouped("bucket").items()},
            "by_model": {model or "unknown": counters.projection() for model, counters in self.grouped("model").items()},
            "by_thread": {thread: counters.projection() for thread, counters in self.grouped("thread_id").items()},
            "gaps": [gap.projection() for gap in self.gaps],
        }
        if responses:
            record["ledger"] = [response.projection() for response in self.responses]
        return record


@dataclass(frozen=True)
class UsageTotals:
    bindings: tuple[BindingUsage, ...]
    unassigned_gaps: tuple[Gap, ...]
    unbound_rollouts: int

    def projection(self, *, responses: bool = False) -> dict[str, object]:
        """Plain data for the controller and supervisor: counters, ids, times and gap reasons only."""
        return {"bindings": [binding.projection(responses=responses) for binding in self.bindings],
                "unassigned_gaps": [gap.projection() for gap in self.unassigned_gaps],
                "unbound_rollouts": self.unbound_rollouts}


_TIMESTAMP = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})")
# Response items the model receives; the others are its output. As of Codex 0.162.0.
_INPUT_ITEMS = frozenset(("function_call_output", "custom_tool_call_output", "tool_search_output"))
_INPUT_ROLES = frozenset(("user", "developer", "system"))
_OUTPUT_ITEMS = frozenset(("reasoning", "function_call", "custom_tool_call", "local_shell_call", "tool_search_call",
                           "web_search_call", "image_generation_call", "agent_message", "compaction",
                           "context_compaction"))
_TURN_START = frozenset(("task_started", "turn_started"))
_COUNTER_FIELDS = tuple(item.name for item in fields(Counters))


def _epoch(text: object) -> float | None:
    match = _TIMESTAMP.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return None
    try:
        moment = datetime(*(int(part) for part in match.groups()[:6]), tzinfo=timezone.utc)
    except ValueError:
        return None
    zone = match.group(8)
    offset = 0 if zone == "Z" else (1 if zone[0] == "+" else -1) * (int(zone[1:3]) * 3600 + int(zone[4:6]) * 60)
    fraction = float("0." + match.group(7)) if match.group(7) else 0.0
    return moment.timestamp() - offset + fraction


def _counters(raw: object) -> Counters | None:
    """Counters from a token usage object, or None when a field is absent, negative or inconsistent."""
    if not isinstance(raw, Mapping):
        return None
    values = [raw.get(name) for name in _COUNTER_FIELDS]
    if any(type(value) is not int or value < 0 for value in values):
        return None
    counters = Counters(*values)
    consistent = (counters.cached_input_tokens <= counters.input_tokens
                  and counters.cache_write_input_tokens <= counters.input_tokens
                  and counters.reasoning_output_tokens <= counters.output_tokens
                  and counters.total_tokens == counters.input_tokens + counters.output_tokens)
    return counters if consistent else None


@dataclass(frozen=True)
class _Meta:
    """The ``session_meta`` fields of a Codex 0.162.0 rollout that decide who owns it and how to read it."""

    session_id: str
    thread_id: str
    parent_thread_id: str | None
    provider: str
    cli_version: str
    fresh: bool  # the thread's usage counters start at zero in this file
    inherited_before: int | None  # a forked child's records below this ordinal are its parent's context


def _meta(payload: object) -> _Meta | None:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("id"), str) or not payload["id"]:
        return None
    thread_id = payload["id"]
    session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else thread_id
    parent = payload.get("parent_thread_id")
    if parent is None:  # as of Codex 0.162.0 a spawned child names its parent in its source: {"subagent": {"thread_spawn": {...}}}
        source = payload.get("source")
        subagent = source.get("subagent") if isinstance(source, Mapping) else None
        spawn = subagent.get("thread_spawn") if isinstance(subagent, Mapping) else None
        parent = spawn.get("parent_thread_id") if isinstance(spawn, Mapping) else None
    provider = payload.get("model_provider") if isinstance(payload.get("model_provider"), str) else "unknown"
    own_from = payload.get("subagent_history_start_ordinal")
    version = payload.get("cli_version") if isinstance(payload.get("cli_version"), str) else "unknown"
    return _Meta(session_id, thread_id, parent if isinstance(parent, str) else None, provider, version,
                 payload.get("forked_from_id") is None and payload.get("history_base") is None,
                 own_from if type(own_from) is int else None)


def _read_meta(path: str) -> _Meta | GapReason:
    """The ``session_meta`` of a rollout, or why the file cannot be tied to a session. Reads the first
    non-blank line only, so a file that no binding owns is never read further."""
    if path.endswith(".zst") or (not os.path.exists(path) and os.path.exists(path + ".zst")):
        return GapReason.COMPRESSED
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                try:
                    line = json.loads(raw)
                except (ValueError, RecursionError):
                    break
                meta = _meta(line.get("payload")) if isinstance(line, dict) and line.get("type") == "session_meta" else None
                return meta or GapReason.NO_SESSION_META
    except OSError:
        return GapReason.UNREADABLE
    return GapReason.NO_SESSION_META


class _Scanner:
    """Reads one owned rollout a line at a time and keeps only ids, times, model names and counters."""

    def __init__(self, meta: _Meta, intervals: Sequence[PhaseInterval]) -> None:
        self.meta, self.intervals = meta, intervals
        self.responses: list[ResponseUsage] = []
        self.gaps: list[Gap] = []
        self.models: dict[str, str] = {}
        self.turn: str | None = None
        self.produced: set[str] = set()  # turns with model output
        self.used: set[str] = set()  # turns with a usage record
        self.lower: float | None = None  # latest time of an event that precedes the next response
        # A thread whose file starts it fresh counts from zero; any other thread's first record has no
        # earlier total to compare with.
        self.cumulative: dict[str, Counters | None] = {meta.thread_id: Counters()} if meta.fresh else {}
        self.header_seen = False  # the first non-blank line is the session_meta already read

    def feed(self, raw: bytes) -> None:
        text = raw.strip()
        if not text:
            return
        if not self.header_seen:
            self.header_seen = True
            return
        try:
            line = json.loads(text)
        except (ValueError, RecursionError):
            line = None
        if not isinstance(line, dict):
            self.gaps.append(Gap(GapReason.CORRUPT_LINE if raw.endswith(b"\n") else GapReason.TRUNCATED_LINE))
            return
        ordinal = line.get("ordinal")
        if self.meta.inherited_before is not None and type(ordinal) is int and ordinal < self.meta.inherited_before:
            return  # as of Codex 0.162.0 a forked child starts with its parent's context: those turns and that usage are the parent's
        kind, payload, stamp = line.get("type"), line.get("payload"), _epoch(line.get("timestamp"))
        if not isinstance(payload, dict):
            return
        if kind == "turn_context":
            if isinstance(payload.get("turn_id"), str) and isinstance(payload.get("model"), str) and payload["model"]:
                self.models[payload["turn_id"]] = payload["model"]
        elif kind == "event_msg" and payload.get("type") in _TURN_START:
            self.turn = payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None
            self._advance(stamp)
        elif kind == "response_item":
            item = payload.get("type")
            if item in _INPUT_ITEMS or (item == "message" and payload.get("role") in _INPUT_ROLES):
                self._advance(stamp)
            elif self.turn is not None and (item in _OUTPUT_ITEMS or (item == "message" and payload.get("role") == "assistant")):
                self.produced.add(self.turn)
        elif kind == "token_usage_record":
            self._record(payload, stamp)

    def finish(self) -> tuple[list[ResponseUsage], list[Gap]]:
        return self.responses, [*self.gaps, *(Gap(GapReason.TURN_WITHOUT_USAGE) for _ in self.produced - self.used)]

    def _advance(self, stamp: float | None) -> None:
        if stamp is not None and (self.lower is None or stamp > self.lower):
            self.lower = stamp

    def _record(self, payload: dict, stamp: float | None) -> None:
        thread_id, turn_id, session_id, response_id = (payload.get(name) for name in ("thread_id", "turn_id", "session_id", "response_id"))
        usage = _counters(payload.get("usage"))
        start = self.lower
        self._advance(stamp)
        if isinstance(turn_id, str):
            self.used.add(turn_id)
        if usage is None or not all(isinstance(value, str) and value for value in (thread_id, turn_id, session_id, response_id)):
            self.gaps.append(Gap(GapReason.INVALID_RECORD))
            return
        self._check_cumulative(thread_id, usage, _counters(payload.get("thread_token_usage")))
        self.responses.append(ResponseUsage(response_id, turn_id, thread_id, session_id, self.models.get(turn_id), start, stamp,
                                            _classify(start, stamp, self.intervals), usage))

    def _check_cumulative(self, thread_id: str, usage: Counters, cumulative: Counters | None) -> None:
        """A thread's running total must grow by exactly each response's usage. A drop, or a total
        that equals this response alone, is a reset and starts a new count; growth beyond the usage
        seen means records are missing."""
        previous = self.cumulative.get(thread_id)
        self.cumulative[thread_id] = cumulative
        if cumulative is None or previous is None:
            return
        restarted = (cumulative.input_tokens, cumulative.output_tokens) == (usage.input_tokens, usage.output_tokens)
        if cumulative.input_tokens < previous.input_tokens or cumulative.output_tokens < previous.output_tokens or restarted:
            return
        extra_input = cumulative.input_tokens - previous.input_tokens - usage.input_tokens
        extra_output = cumulative.output_tokens - previous.output_tokens - usage.output_tokens
        if extra_input > 0 or extra_output > 0:
            self.gaps.append(Gap(GapReason.MISSING_RECORDS, 1, max(extra_input, 0) + max(extra_output, 0)))
        elif extra_input < 0 or extra_output < 0:
            self.gaps.append(Gap(GapReason.COUNTER_MISMATCH))


def _scan(path: str, meta: _Meta, intervals: Sequence[PhaseInterval]) -> tuple[list[ResponseUsage], list[Gap]] | None:
    """Every response and gap of an owned rollout, or None when the file stops being readable."""
    scanner = _Scanner(meta, intervals)
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                scanner.feed(raw)
    except OSError:
        return None
    return scanner.finish()


def _intervals_by_run(phases: Iterable[PhaseInterval]) -> dict[str, tuple[PhaseInterval, ...]]:
    runs: dict[str, list[PhaseInterval]] = {}
    for interval in phases:
        runs.setdefault(interval.run, []).append(interval)
    for run, intervals in runs.items():
        intervals.sort(key=lambda item: item.start)
        for earlier, later in zip(intervals, intervals[1:]):
            if later.start < earlier.end:
                raise ValueError(f"phase intervals of run {run!r} overlap")
    return {run: tuple(intervals) for run, intervals in runs.items()}


def _classify(start: float | None, end: float | None, intervals: Sequence[PhaseInterval]) -> str:
    """The one phase that contains the response's whole ``[start, end]`` span, else a residual bucket.

    The span is wider than the response (it starts at the latest event before it), so a span that
    touches a phase boundary or a gap is mixed, not assigned to the phase its end falls in."""
    if start is None or end is None or end < start:
        return UNTIMED
    for interval in intervals:
        if interval.start <= start and end < interval.end:
            return interval.phase.value
    if any(interval.start <= end and start < interval.end for interval in intervals):
        return MIXED
    return UNATTRIBUTED


def _owners(meta: _Meta, parents: Mapping[str, str | None], by_session: Mapping[str, Sequence[int]]) -> list[int]:
    """Bindings that own a rollout: by its session id, its thread id, or any ancestor thread."""
    identities = [meta.session_id, meta.thread_id]
    cursor, visited = meta.parent_thread_id, set(identities)
    while cursor and cursor not in visited:
        identities.append(cursor)
        visited.add(cursor)
        cursor = parents.get(cursor)
    return sorted({index for identity in identities for index in by_session.get(identity, ())})


def collect_usage(rollout_paths: Iterable[os.PathLike | str], bindings: Iterable[SessionBinding],
                  phases: Iterable[PhaseInterval]) -> UsageTotals:
    """Tokens each bound session spent, deduplicated by ``(provider, session, response id)``.

    ``rollout_paths`` should list every rollout of the bound sessions, child threads included; a path
    that cannot be read makes every binding incomplete. A binding with no rollout is incomplete too,
    never zero. Rollouts that match no binding are counted as unbound and charged to nobody.

    Ownership comes from each file's first line, and only a file owned by exactly one binding is read
    further. A file that no binding owns is therefore never read past its first line, so a read error
    later in it is not reported. A rollout owned by one binding but written by a Codex other than
    ``CODEX_VERSION`` is not parsed and leaves an ``UNSUPPORTED_CLI_VERSION`` gap.

    A response that completes without usage metadata leaves no record, so a turn with model output and
    no record is reported as a gap.
    """
    roster = tuple(bindings)
    by_session: dict[str, list[int]] = {}
    for index, binding in enumerate(roster):
        by_session.setdefault(binding.session_id, []).append(index)
    intervals = _intervals_by_run(phases)
    heads = {path: _read_meta(path) for path in sorted({os.path.realpath(os.fspath(path)) for path in rollout_paths})}
    parents = {head.thread_id: head.parent_thread_id for head in heads.values() if isinstance(head, _Meta)}

    gaps: list[list[Gap]] = [[] for _ in roster]
    responses: list[list[ResponseUsage]] = [[] for _ in roster]
    reached: set[int] = set()
    unassigned: list[Gap] = []
    unbound = 0
    seen: dict[tuple[str, str, str], Counters] = {}
    for path, head in heads.items():
        if not isinstance(head, _Meta):
            unassigned.append(Gap(head))
            continue
        owners = _owners(head, parents, by_session)
        if not owners:
            unbound += 1
            continue
        reached.update(owners)
        if len(owners) > 1:
            for owner in owners:
                gaps[owner].append(Gap(GapReason.AMBIGUOUS_BINDING))
            continue
        owner = owners[0]
        if head.cli_version != CODEX_VERSION:
            gaps[owner].append(Gap(GapReason.UNSUPPORTED_CLI_VERSION))
            continue
        scanned = _scan(path, head, intervals.get(roster[owner].run, ()))
        if scanned is None:
            unassigned.append(Gap(GapReason.UNREADABLE))
            continue
        found, found_gaps = scanned
        gaps[owner].extend(found_gaps)
        for response in found:
            key = (head.provider, response.session_id, response.response_id)
            if key not in seen:
                seen[key] = response.counters
                responses[owner].append(response)
            elif seen[key] != response.counters:
                gaps[owner].append(Gap(GapReason.CONFLICTING_DUPLICATE))
    for index in range(len(roster)):
        if index not in reached:
            gaps[index].append(Gap(GapReason.NO_ROLLOUT))
        if unassigned:
            gaps[index].append(Gap(GapReason.UNASSIGNED_INPUT, len(unassigned)))
    return UsageTotals(tuple(BindingUsage(binding, tuple(responses[index]), _merge(gaps[index]))
                             for index, binding in enumerate(roster)), _merge(unassigned), unbound)
