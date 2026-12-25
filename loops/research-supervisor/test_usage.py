"""Rollout usage on synthetic data; no Codex process and no network.

Rollout lines follow the wire shape of Codex 0.162.0. Prompt, answer, tool-argument and secret sentinels sit where
the real fields sit, so any output that carried one would show it.
"""
from __future__ import annotations

import builtins
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import containment  # noqa: E402
import usage  # noqa: E402
from usage import Counters, Gap, GapReason, Phase, PhaseInterval, Role, SessionBinding  # noqa: E402

EPOCH = datetime(2026, 10, 14, tzinfo=timezone.utc).timestamp()
PROMPT = "PROMPT-SENTINEL-4c1f"
ANSWER = "ANSWER-SENTINEL-9a2e"
ARGUMENTS = "TOOL-ARGUMENT-SENTINEL-77b0"
SECRET = "SECRET-SENTINEL-d41d8cd9"
SENTINELS = (PROMPT, ANSWER, ARGUMENTS, SECRET)


def stamp(offset: float) -> str:
    moment = datetime.fromtimestamp(EPOCH + offset, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def tokens(input_tokens: int, cached: int, output: int, reasoning: int, cache_write: int = 0) -> Counters:
    return Counters(input_tokens, cached, cache_write, output, reasoning, input_tokens + output)


def usage_object(values: tuple[int, int, int, int]) -> dict[str, int]:
    return {"input_tokens": values[0], "cached_input_tokens": values[1], "cache_write_input_tokens": 0,
            "output_tokens": values[2], "reasoning_output_tokens": values[3], "total_tokens": values[0] + values[2]}


class Rollout:
    """One thread's rollout. ``at`` is seconds after the test epoch."""

    def __init__(self, thread: str, *, session: str | None = None, parent: str | None = None, provider: str = "provider-a",
                 agent_role: str | None = None, forked_from: str | None = None, own_from: int | None = None,
                 version: str = containment.CODEX_VERSION) -> None:
        self.thread, self.session = thread, session or thread
        self.lines: list[dict] = []
        self.running: dict[str, list[int]] = {}
        meta = {"id": thread, "timestamp": stamp(0), "cwd": "/synthetic", "originator": "test", "cli_version": version,
                "source": "cli" if parent is None else {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1}}},
                "model_provider": provider, "base_instructions": {"text": PROMPT}}
        if session is not None:
            meta["session_id"] = session
        if agent_role is not None:
            meta["agent_role"] = agent_role
        if forked_from is not None:
            meta["forked_from_id"] = forked_from
        if own_from is not None:
            meta["subagent_history_start_ordinal"] = own_from
        self.add(0, "session_meta", meta)

    def add(self, at: float, kind: str, payload: dict, *, timestamp: str | None = None) -> None:
        self.lines.append({"timestamp": timestamp or stamp(at), "ordinal": len(self.lines), "type": kind, "payload": payload})

    def turn(self, at: float, turn: str, model: str | None = "model-a") -> None:
        self.add(at, "event_msg", {"type": "task_started", "turn_id": turn, "root_turn_id": turn, "started_at": int(EPOCH + at),
                                   "model_context_window": 1000, "collaboration_mode_kind": "default"})
        if model is not None:
            self.add(at, "turn_context", {"turn_id": turn, "root_turn_id": turn, "cwd": "/synthetic", "model": model,
                                          "effort": "high", "collaboration_mode": {"mode": "default", "settings": {
                                              "model": model, "reasoning_effort": "high", "developer_instructions": PROMPT}}})

    def user(self, at: float) -> None:
        self.add(at, "response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": PROMPT}]})

    def tool_result(self, at: float) -> None:
        self.add(at, "response_item", {"type": "function_call_output", "call_id": "call-1", "output": ANSWER})

    def response(self, at: float, response_id: str, turn: str, values: tuple[int, int, int, int] = (100, 60, 20, 5), *,
                 thread: str | None = None, drop: bool = False, reset: bool = False,
                 cumulative: tuple[int, int, int, int] | None = None, timestamp: str | None = None) -> None:
        """A model output item and its usage record. ``drop`` leaves the record out of the file but
        still counts it in the running total; ``reset`` restarts the running total first."""
        thread = thread or self.thread
        self.add(at - 0.01, "response_item", {"type": "custom_tool_call", "call_id": "call-1", "name": "shell", "input": ARGUMENTS})
        running = [0, 0, 0, 0] if reset else self.running.get(thread, [0, 0, 0, 0])
        running = [before + now for before, now in zip(running, values)]
        self.running[thread] = running
        if drop:
            return
        self.add(at, "token_usage_record", {
            "thread_id": thread, "turn_id": turn, "session_id": self.session, "root_turn_id": turn,
            "response_id": response_id, "usage": usage_object(values), "turn_token_usage": usage_object(values),
            "thread_token_usage": usage_object(cumulative or tuple(running))}, timestamp=timestamp)

    def write(self, path: Path, *, cut: int = 0) -> Path:
        data = b"".join(json.dumps(line).encode() + b"\n" for line in self.lines)
        path.write_bytes(data[:-cut] if cut else data)
        return path


def binding(session: str, *, run: str = "run-1", role: str = "run", model: str = "model-a", effort: str = "high",
            brief: str = "brief-1") -> SessionBinding:
    return SessionBinding(run=run, role=role, model=model, effort=effort, session_id=session, brief=brief)


def stamped_phases(run: str = "run-1") -> list[PhaseInterval]:
    layout = ((Phase.PREPARATION, 0, 100), (Phase.GOAL, 100, 110), (Phase.IMPLEMENTATION, 110, 200), (Phase.PREFLIGHT, 200, 210),
              (Phase.EVALUATION, 210, 300), (Phase.CLOSURE, 300, 400), (Phase.DIAGNOSIS, 500, 600))
    return [PhaseInterval(run, phase, EPOCH + start, EPOCH + end) for phase, start, end in layout]


def collect(tmp_path: Path, rollouts: list[Rollout], bindings: list[SessionBinding], phases: list[PhaseInterval] | None = None,
            extra: tuple[Path, ...] = ()) -> usage.UsageTotals:
    paths = [rollout.write(tmp_path / f"rollout-{index}.jsonl") for index, rollout in enumerate(rollouts)]
    return usage.collect_usage([*paths, *extra], bindings, phases or [])


def reasons(gaps: tuple[Gap, ...]) -> set[GapReason]:
    return {gap.reason for gap in gaps}


def simple(*values: tuple[int, int, int, int], thread: str = "S") -> Rollout:
    rollout = Rollout(thread)
    rollout.turn(1, "t1")
    for number, item in enumerate(values):
        rollout.response(2 + number, f"resp-{number}", "t1", item)
    return rollout


class LineCounter:
    """A file wrapper that counts the lines read and can fail after some of them."""

    def __init__(self, handle, name: str, reads: dict[str, int], fail_after: int | None) -> None:
        self.handle, self.name, self.reads, self.fail_after = handle, name, reads, fail_after

    def __enter__(self) -> LineCounter:
        return self

    def __exit__(self, *error: object) -> None:
        self.handle.close()

    def __iter__(self):
        for raw in self.handle:
            self.reads[self.name] = self.reads.get(self.name, 0) + 1
            if self.fail_after is not None and self.reads[self.name] > self.fail_after:
                raise OSError("synthetic read failure")
            yield raw


def watch_reads(monkeypatch, *, fail_after: dict[str, int] | None = None) -> dict[str, int]:
    """Count the lines the module reads from each file, by file name, and fail the named files after N lines."""
    reads: dict[str, int] = {}
    real_open = builtins.open

    def open_spy(path, *args, **kwargs):
        name = Path(path).name
        return LineCounter(real_open(path, *args, **kwargs), name, reads, (fail_after or {}).get(name))

    monkeypatch.setattr(usage, "open", open_spy, raising=False)
    return reads


def test_cached_input_and_reasoning_are_subsets_not_additive(tmp_path):
    row = collect(tmp_path, [simple((100, 60, 20, 5), (50, 10, 10, 0))], [binding("S")]).bindings[0]
    assert row.observed == tokens(150, 70, 30, 5)
    assert row.observed.total_tokens == 180  # input + output; cached and reasoning are inside those


def test_a_record_with_inconsistent_counters_is_a_gap_not_zero(tmp_path):
    rollout = simple((100, 60, 20, 5))
    rollout.response(5, "cached-over-input", "t1", (10, 20, 5, 0))
    rollout.response(6, "reasoning-over-output", "t1", (10, 0, 5, 9))
    rollout.response(7, "cache-write-over-input", "t1", (10, 0, 5, 0))
    rollout.lines[-1]["payload"]["usage"]["cache_write_input_tokens"] = 11
    rollout.response(8, "wrong-total", "t1", (10, 0, 5, 0))
    rollout.lines[-1]["payload"]["usage"]["total_tokens"] = 99
    rollout.response(9, "no-cache-write-field", "t1", (10, 0, 5, 0))
    del rollout.lines[-1]["payload"]["usage"]["cache_write_input_tokens"]
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.observed.input_tokens == 100 and not row.complete
    assert [(gap.reason, gap.count) for gap in row.gaps if gap.reason is GapReason.INVALID_RECORD] == [(GapReason.INVALID_RECORD, 5)]


def test_cache_write_input_is_a_subset_of_input_and_not_added_on_top(tmp_path):
    rollout = simple((100, 60, 20, 5))
    rollout.lines[-1]["payload"]["usage"]["cache_write_input_tokens"] = 30
    rollout.lines[-1]["payload"]["thread_token_usage"]["cache_write_input_tokens"] = 30
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.complete and row.observed == tokens(100, 60, 20, 5, cache_write=30)
    assert row.observed.total_tokens == 120


def test_record_without_a_response_id_is_a_gap(tmp_path):
    rollout = simple((100, 60, 20, 5))
    rollout.lines[-1]["payload"]["response_id"] = ""
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.observed == Counters() and GapReason.INVALID_RECORD in reasons(row.gaps)


def test_a_repeated_response_counts_once(tmp_path):
    rollout = simple((100, 60, 20, 5))
    rollout.lines.append(dict(rollout.lines[-1]))
    archive = Rollout("S")
    archive.lines.append(dict(rollout.lines[-1]))
    row = collect(tmp_path, [rollout, archive], [binding("S")]).bindings[0]
    assert row.observed == tokens(100, 60, 20, 5) and len(row.responses) == 1


def test_the_same_response_id_in_another_session_is_not_a_duplicate(tmp_path):
    first, second = simple((100, 60, 20, 5), thread="S1"), simple((100, 60, 20, 5), thread="S2")
    totals = collect(tmp_path, [first, second], [binding("S1"), binding("S2", role="theory")])
    assert [row.observed for row in totals.bindings] == [tokens(100, 60, 20, 5)] * 2


def test_the_same_response_id_under_another_provider_is_not_a_duplicate(tmp_path):
    parent = simple((100, 60, 20, 5), thread="S")
    child = Rollout("C", session="S", parent="S", provider="provider-b")
    child.turn(1, "t2")
    child.response(2, "resp-0", "t2", (100, 60, 20, 5))
    row = collect(tmp_path, [parent, child], [binding("S")]).bindings[0]
    assert row.observed == tokens(200, 120, 40, 10)


def test_a_duplicate_with_other_counters_is_flagged(tmp_path):
    first, second = simple((100, 60, 20, 5)), simple((101, 60, 20, 5))
    row = collect(tmp_path, [first, second], [binding("S")]).bindings[0]
    assert row.observed == tokens(100, 60, 20, 5) and GapReason.CONFLICTING_DUPLICATE in reasons(row.gaps)


def test_a_counter_drop_is_a_reset_not_new_usage(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (500, 0, 50, 0))
    rollout.response(3, "b", "t1", (100, 0, 10, 0), reset=True)  # the running total falls from 500 to 100
    rollout.response(4, "c", "t1", (100, 0, 10, 0))
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.observed == tokens(700, 0, 70, 0)
    assert row.complete


def test_a_count_restored_to_an_earlier_value_is_a_reset(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (500, 0, 50, 0))
    rollout.response(3, "b", "t1", (100, 0, 10, 0), cumulative=(300, 0, 30, 0))  # restored from an older record, then +100
    rollout.response(4, "c", "t1", (100, 0, 10, 0), cumulative=(400, 0, 40, 0))
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.complete and row.observed == tokens(700, 0, 70, 0)


def test_a_restarted_count_is_a_reset_even_when_it_does_not_fall(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (100, 0, 10, 0))
    rollout.response(3, "b", "t1", (150, 0, 15, 0), reset=True)  # the count restarts at this response: 150 is above 100
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.complete and row.observed == tokens(250, 0, 25, 0)


def test_a_missing_record_in_the_middle_is_unknown_coverage(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (100, 0, 10, 0))
    rollout.response(3, "b", "t1", (200, 0, 30, 0), drop=True)
    rollout.response(4, "c", "t1", (100, 0, 10, 0))
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    (gap,) = [gap for gap in row.gaps if gap.reason is GapReason.MISSING_RECORDS]
    assert gap.tokens_at_least == 230 and not row.complete
    assert row.observed == tokens(200, 0, 20, 0)


def test_a_missing_first_record_is_unknown_coverage(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (100, 0, 10, 0), drop=True)
    rollout.response(3, "b", "t1", (100, 0, 10, 0))
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert GapReason.MISSING_RECORDS in reasons(row.gaps)


def test_a_forked_thread_makes_no_claim_about_records_before_its_first(tmp_path):
    rollout = Rollout("S", forked_from="origin")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (100, 0, 10, 0), cumulative=(900, 0, 90, 0))  # the count continues from its origin
    rollout.response(3, "b", "t1", (100, 0, 10, 0), cumulative=(1000, 0, 100, 0))
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.complete and row.observed == tokens(200, 0, 20, 0)


def test_a_record_for_another_thread_is_not_checked_against_this_files_start(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (100, 0, 10, 0), thread="inherited", cumulative=(900, 0, 90, 0))
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.complete


def test_counters_that_grow_by_less_than_the_usage_are_a_mismatch(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (100, 0, 10, 0))
    rollout.response(3, "b", "t1", (100, 0, 10, 0), cumulative=(150, 0, 15, 0))  # grew, but by less than 100
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert GapReason.COUNTER_MISMATCH in reasons(row.gaps)


def test_a_turn_with_output_but_no_usage_record_is_unknown(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1", (100, 0, 10, 0), drop=True)
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.observed == Counters() and not row.complete
    assert reasons(row.gaps) == {GapReason.TURN_WITHOUT_USAGE}


def test_a_truncated_last_line_is_unknown_coverage(tmp_path):
    rollout = simple((100, 60, 20, 5), (50, 10, 10, 0))
    path = rollout.write(tmp_path / "cut.jsonl", cut=40)
    row = usage.collect_usage([path], [binding("S")], []).bindings[0]
    assert reasons(row.gaps) == {GapReason.TRUNCATED_LINE} and not row.complete
    assert row.observed == tokens(100, 60, 20, 5)  # only what was read, and not claimed to be all


def test_the_only_record_truncated_is_unknown_not_zero(tmp_path):
    path = simple((100, 60, 20, 5)).write(tmp_path / "cut.jsonl", cut=40)
    projection = usage.collect_usage([path], [binding("S")], []).projection()["bindings"][0]
    assert projection["complete"] is False
    assert projection["tokens"]["exact"] is None
    assert projection["tokens"]["at_least"]["total_tokens"] == 0


def test_a_corrupt_line_in_the_middle_is_unknown_coverage(tmp_path):
    path = simple((100, 60, 20, 5), (50, 10, 10, 0)).write(tmp_path / "bad.jsonl")
    lines = path.read_bytes().splitlines(keepends=True)
    lines.insert(4, b"{not json\n")
    path.write_bytes(b"".join(lines))
    row = usage.collect_usage([path], [binding("S")], []).bindings[0]
    assert reasons(row.gaps) == {GapReason.CORRUPT_LINE}
    assert row.observed.input_tokens == 150


def test_a_binding_with_no_rollout_is_unknown_not_zero(tmp_path):
    totals = collect(tmp_path, [simple((100, 60, 20, 5), thread="other")], [binding("S")])
    row = totals.bindings[0]
    assert reasons(row.gaps) == {GapReason.NO_ROLLOUT} and not row.complete
    assert totals.unbound_rollouts == 1
    assert totals.projection()["bindings"][0]["tokens"]["exact"] is None


def test_an_unreadable_path_makes_every_binding_incomplete(tmp_path):
    totals = collect(tmp_path, [simple((100, 60, 20, 5))], [binding("S"), binding("T", role="theory")],
                     extra=(tmp_path / "missing.jsonl",))
    assert reasons(totals.unassigned_gaps) == {GapReason.UNREADABLE}
    assert all(GapReason.UNASSIGNED_INPUT in reasons(row.gaps) and not row.complete for row in totals.bindings)
    assert totals.bindings[0].observed == tokens(100, 60, 20, 5)


def test_a_compressed_rollout_is_not_read_and_not_guessed(tmp_path):
    packed = tmp_path / "cold.jsonl.zst"
    packed.write_bytes(b"\x28\xb5\x2f\xfd binary")
    sibling = tmp_path / "gone.jsonl"
    (tmp_path / "gone.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd binary")
    totals = collect(tmp_path, [simple((100, 60, 20, 5))], [binding("S")], extra=(packed, sibling))
    assert totals.unassigned_gaps == (Gap(GapReason.COMPRESSED, 2),)
    assert not totals.bindings[0].complete


def test_a_file_without_session_meta_cannot_be_attributed(tmp_path):
    stray = tmp_path / "stray.jsonl"
    stray.write_text('{"type": "turn_context", "payload": {}}\n')
    totals = collect(tmp_path, [simple((100, 60, 20, 5))], [binding("S")], extra=(stray,))
    assert totals.unassigned_gaps == (Gap(GapReason.NO_SESSION_META, 1),)
    assert not totals.bindings[0].complete


def test_a_rollout_from_another_codex_version_is_never_complete_and_not_parsed(tmp_path):
    older = simple((100, 60, 20, 5), thread="S")
    older.lines[0]["payload"]["cli_version"] = "0.160.0"
    row = collect(tmp_path, [older], [binding("S")]).bindings[0]
    assert reasons(row.gaps) == {GapReason.UNSUPPORTED_CLI_VERSION} and not row.complete
    assert row.observed == Counters() and row.projection()["tokens"]["exact"] is None


def test_a_child_from_another_codex_version_makes_the_session_incomplete(tmp_path):
    parent = simple((100, 60, 20, 5), thread="S")
    child = Rollout("C", session="S", version="0.161.0")
    child.turn(1, "t2")
    child.response(2, "child-1", "t2", (30, 0, 3, 0))
    row = collect(tmp_path, [parent, child], [binding("S")]).bindings[0]
    assert reasons(row.gaps) == {GapReason.UNSUPPORTED_CLI_VERSION} and row.observed == tokens(100, 60, 20, 5)


def test_a_rollout_without_a_version_is_not_the_supported_version(tmp_path):
    rollout = simple((100, 60, 20, 5), thread="S")
    del rollout.lines[0]["payload"]["cli_version"]
    assert GapReason.UNSUPPORTED_CLI_VERSION in reasons(collect(tmp_path, [rollout], [binding("S")]).bindings[0].gaps)


def test_the_supported_version_is_the_one_the_containment_check_qualifies():
    assert usage.CODEX_VERSION == containment.CODEX_VERSION == "0.162.0"


def test_a_rollout_no_binding_owns_is_not_read_past_its_first_line(tmp_path, monkeypatch):
    unrelated = simple((100, 60, 20, 5), (50, 10, 10, 0), thread="other")
    owned = simple((100, 60, 20, 5), thread="S")
    paths = [unrelated.write(tmp_path / "unrelated.jsonl"), owned.write(tmp_path / "owned.jsonl")]
    reads = watch_reads(monkeypatch)
    totals = usage.collect_usage(paths, [binding("S")], [])
    assert totals.unbound_rollouts == 1 and totals.bindings[0].complete
    assert reads["unrelated.jsonl"] == 1  # the first line, which names the session
    assert reads["owned.jsonl"] > len(owned.lines)  # first line for ownership, then the whole file


def test_a_rollout_two_bindings_claim_is_not_read_past_its_first_line(tmp_path, monkeypatch):
    shared = simple((100, 60, 20, 5))
    path = shared.write(tmp_path / "shared.jsonl")
    reads = watch_reads(monkeypatch)
    totals = usage.collect_usage([path], [binding("S", run="run-1"), binding("S", run="run-2")], [])
    assert reads["shared.jsonl"] == 1
    assert all(reasons(row.gaps) == {GapReason.AMBIGUOUS_BINDING} for row in totals.bindings)


def test_a_read_error_in_an_unowned_rollout_is_not_reported_but_one_in_an_owned_rollout_is(tmp_path, monkeypatch):
    unrelated = simple((100, 60, 20, 5), thread="other").write(tmp_path / "unrelated.jsonl")
    owned = simple((100, 60, 20, 5), thread="S").write(tmp_path / "owned.jsonl")
    watch_reads(monkeypatch, fail_after={"unrelated.jsonl": 2})
    assert usage.collect_usage([unrelated, owned], [binding("S")], []).bindings[0].complete
    watch_reads(monkeypatch, fail_after={"owned.jsonl": 2})
    totals = usage.collect_usage([unrelated, owned], [binding("S")], [])
    assert totals.unassigned_gaps == (Gap(GapReason.UNREADABLE, 1),) and not totals.bindings[0].complete
    assert totals.bindings[0].observed == Counters()


def test_child_threads_are_included_by_session_id(tmp_path):
    parent = simple((100, 60, 20, 5), thread="S")
    child = Rollout("C", session="S")  # shares the session; names no parent
    child.turn(1, "t2")
    child.response(2, "child-1", "t2", (30, 0, 3, 0))
    row = collect(tmp_path, [parent, child], [binding("S")]).bindings[0]
    assert row.observed == tokens(130, 60, 23, 5)
    assert set(row.grouped("thread_id")) == {"S", "C"}


def test_child_threads_are_included_by_parent_chain(tmp_path):
    parent = simple((100, 60, 20, 5), thread="S")
    child = Rollout("C", parent="S")  # an older meta without a session id
    child.turn(1, "t2")
    child.response(2, "child-1", "t2", (30, 0, 3, 0))
    grandchild = Rollout("G", parent="C")
    grandchild.turn(1, "t3")
    grandchild.response(2, "grandchild-1", "t3", (7, 0, 1, 0))
    row = collect(tmp_path, [parent, child, grandchild], [binding("S")]).bindings[0]
    assert row.observed == tokens(137, 60, 24, 5)


def test_a_forked_childs_inherited_history_is_not_its_own(tmp_path):
    parent = simple((100, 60, 20, 5), thread="S")
    child = Rollout("C", session="S", parent="S", forked_from="S", own_from=5)
    child.turn(1, "inherited")  # copied from the parent: a turn with output but no usage record of its own
    child.response(2, "parent-copy", "inherited", (999, 0, 99, 0), drop=True)
    child.user(3)
    assert len(child.lines) == 5  # ordinals 0 to 4 are inherited; the child's own lines start at 5
    child.turn(4, "own")
    child.response(5, "child-1", "own", (30, 0, 3, 0))
    row = collect(tmp_path, [parent, child], [binding("S")]).bindings[0]
    assert row.complete and row.observed == tokens(130, 60, 23, 5)


def test_a_role_comes_from_the_binding_never_from_the_rollout(tmp_path):
    rollout = Rollout("S", agent_role="run")
    rollout.turn(1, "t1")
    rollout.response(2, "a", "t1")
    rollout.add(3, "response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "role: run"}]})
    row = collect(tmp_path, [rollout], [binding("S", role="theory")]).bindings[0]
    assert row.binding.role is Role.THEORY
    assert row.projection()["role"] == "theory"
    with pytest.raises(ValueError):
        binding("S", role="reviewer")
    with pytest.raises(ValueError):
        binding("")


def test_two_bindings_for_one_session_are_ambiguous_not_guessed(tmp_path):
    totals = collect(tmp_path, [simple((100, 60, 20, 5))], [binding("S", run="run-1"), binding("S", run="run-2")])
    for row in totals.bindings:
        assert row.observed == Counters() and reasons(row.gaps) == {GapReason.AMBIGUOUS_BINDING}


def test_usage_without_a_model_is_counted_under_an_unknown_model(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1", model=None)  # no turn context, so no model
    rollout.response(2, "a", "t1", (100, 60, 20, 5))
    row = collect(tmp_path, [rollout], [binding("S")]).bindings[0]
    assert row.observed == tokens(100, 60, 20, 5) and row.complete
    assert row.grouped("model") == {None: tokens(100, 60, 20, 5)}
    assert row.model_mismatches == 0
    assert row.projection()["by_model"] == {"unknown": tokens(100, 60, 20, 5).projection()}


def test_a_model_that_differs_from_the_binding_is_counted_and_visible(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1", model="model-b")
    rollout.response(2, "a", "t1")
    row = collect(tmp_path, [rollout], [binding("S", model="model-a")]).bindings[0]
    assert row.model_mismatches == 1 and set(row.grouped("model")) == {"model-b"}


# (input kind, input at, record at, response id, counters, expected bucket). An input is what the model
# receives just before the response: a tool result or a user message.
PHASES = (
    ("tool", 10, 20, "prep", (10, 0, 1, 0), "preparation"),
    ("tool", 95, 105, "boundary", (20, 0, 2, 0), "mixed"),  # starts in preparation, ends in the goal phase
    ("tool", 106, 108, "goal", (25, 0, 2, 0), "goal"),
    ("tool", 110, 130, "impl", (30, 0, 3, 0), "implementation"),
    (None, None, 150, "impl-2", (40, 0, 4, 0), "implementation"),  # starts at the previous record
    ("tool", 203, 207, "preflight", (15, 0, 1, 0), "preflight"),
    ("tool", 208, 250, "wait-a", (11, 0, 1, 0), "mixed"),  # preflight into evaluation
    (None, None, 260, "wait-b", (12, 0, 2, 0), "evaluation"),  # starts at wait-a's record
    ("tool", 301, 305, "closure", (50, 0, 5, 0), "closure"),  # after a long wait, still wholly inside closure
    ("tool", 395, 405, "into-gap", (60, 0, 6, 0), "mixed"),  # closure, then the gap before diagnosis
    ("tool", 420, 430, "gap", (70, 0, 7, 0), "unattributed"),
    ("user", 520, 530, "diagnosis", (80, 0, 8, 0), "diagnosis"),
    ("tool", 700, 710, "after", (90, 0, 9, 0), "unattributed"),  # after the last phase
    (None, None, 720, "no-clock", (5, 0, 1, 0), "untimed"),
)


def phase_rollout() -> Rollout:
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    for kind, input_at, at, response_id, values, _ in PHASES:
        if kind == "tool":
            rollout.tool_result(input_at)
        elif kind == "user":
            rollout.user(input_at)
        rollout.response(at, response_id, "t1", values, timestamp="not-a-time" if response_id == "no-clock" else None)
    return rollout


def test_the_phase_values_are_the_controllers_stamps():
    assert [phase.value for phase in Phase] == ["preparation", "goal", "implementation", "preflight", "evaluation", "closure",
                                                "diagnosis"]
    assert usage.BUCKETS == (*(phase.value for phase in Phase), "mixed", "unattributed", "untimed")


def test_responses_are_attributed_by_phase_interval(tmp_path):
    row = collect(tmp_path, [phase_rollout()], [binding("S")], stamped_phases()).bindings[0]
    assert {response.response_id: response.bucket for response in row.responses} == {item[3]: item[5] for item in PHASES}


def test_phases_models_and_threads_each_add_up_to_the_role_total(tmp_path):
    row = collect(tmp_path, [phase_rollout()], [binding("S")], stamped_phases()).bindings[0]
    expected = {bucket: Counters() for bucket in usage.BUCKETS}
    for *_, values, bucket in PHASES:
        expected[bucket] += tokens(*values)
    assert row.grouped("bucket") == expected
    assert row.observed.total_tokens > 0 and expected["mixed"].input_tokens == 20 + 11 + 60
    for attribute in ("bucket", "model", "thread_id"):
        assert sum(row.grouped(attribute).values(), Counters()) == row.observed


def test_the_turn_start_bounds_the_first_response_of_the_turn(tmp_path):
    rollout = Rollout("S")
    rollout.turn(1, "t1")
    rollout.response(50, "first", "t1")
    row = collect(tmp_path, [rollout], [binding("S")], stamped_phases()).bindings[0]
    assert row.responses[0].bucket == "preparation" and row.responses[0].start == EPOCH + 1


def test_a_run_with_no_stamped_phase_is_wholly_unattributed(tmp_path):
    row = collect(tmp_path, [phase_rollout()], [binding("S", run="run-without-phases")], stamped_phases()).bindings[0]
    assert {response.bucket for response in row.responses} <= {"unattributed", "untimed"}


def test_a_first_response_with_no_earlier_event_has_no_start_and_is_untimed(tmp_path):
    rollout = Rollout("S")
    rollout.response(50, "first", "t1")
    row = collect(tmp_path, [rollout], [binding("S")], stamped_phases()).bindings[0]
    assert row.responses[0].bucket == "untimed" and row.responses[0].start is None


def test_overlapping_or_empty_phase_intervals_are_refused():
    overlap = [PhaseInterval("run-1", Phase.PREPARATION, EPOCH, EPOCH + 100),
               PhaseInterval("run-1", Phase.CLOSURE, EPOCH + 50, EPOCH + 150)]
    with pytest.raises(ValueError):
        usage.collect_usage([], [binding("S")], overlap)
    with pytest.raises(ValueError):
        PhaseInterval("run-1", Phase.PREPARATION, EPOCH + 10, EPOCH + 10)
    with pytest.raises(ValueError):
        PhaseInterval("run-1", "evaluation-wait", EPOCH, EPOCH + 1)
    with pytest.raises(ValueError):
        PhaseInterval("run-1", Phase.PREPARATION, EPOCH, float("inf"))


def test_nothing_from_a_prompt_answer_tool_call_or_secret_is_kept(tmp_path):
    totals = collect(tmp_path, [phase_rollout()], [binding("S")], stamped_phases())
    text = json.dumps(totals.projection(responses=True)) + repr(totals)
    for sentinel in SENTINELS:
        assert sentinel not in text
    assert "/synthetic" not in text


def test_the_response_ledger_holds_only_ids_times_model_and_counters(tmp_path):
    totals = collect(tmp_path, [simple((100, 60, 20, 5))], [binding("S")], stamped_phases())
    (entry,) = totals.projection(responses=True)["bindings"][0]["ledger"]
    assert set(entry) == {"response_id", "turn_id", "thread_id", "session_id", "model", "start", "end", "bucket", "counters"}
    assert set(entry["counters"]) == {"input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
                                      "reasoning_output_tokens", "total_tokens"}
    assert set(totals.projection()["bindings"][0]) == {"run", "role", "model", "effort", "session_id", "brief", "complete", "tokens",
                                                       "response_count", "model_mismatches", "by_bucket", "by_model", "by_thread",
                                                       "gaps"}
    assert totals.projection()["bindings"][0]["response_count"] == 1


def test_a_gap_projects_itself():
    assert Gap(GapReason.MISSING_RECORDS, 2, 30).projection() == {"reason": "missing_usage_records", "count": 2, "tokens_at_least": 30}
