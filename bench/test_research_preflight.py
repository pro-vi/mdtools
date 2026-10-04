"""Zero-trial admission proof with invented native events and a dispatch sentinel."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bench import harness, research
from bench.test_research import candidate, research_case
from bench.test_research_continuation import (HOST_CONTEXT_KINDS, REJECTED_USER_KINDS, THREAD,
    append_trace, event, goal_message, goal_reading, host_context_message)
from bench.trial_records import RecordIntegrityError


@pytest.fixture
def live_case(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    case = research_case
    # No real runner/authentication: the test stops at configured_campaign.
    monkeypatch.setattr(research, "runtime_identity", lambda config: "f"*64)
    config = replace(case["spec"].config, command=(), claude_executable=case["spec"].cargo,
        model="claude-haiku-4-5-20251001", thinking_policy="disabled")
    spec = research.ResearchSpec.create(config, case["spec"].preparation_consent,
        case["source"], case["spec"].initial_baseline, Path(case["spec"].cargo))
    grant = replace(case["grant"], research_id=spec.identity)
    research.initialize_research(spec, grant)
    trace = case["source"].parent / "native.jsonl"
    append_trace(trace, [{"type": "session_meta", "payload": {"id": THREAD}},
        event("task_started", turn_id="first-turn")])
    return {**case, "spec": spec, "grant": grant, "trace": trace,
            "goal_reading": goal_reading(spec.identity)}


def start_preflight(case: dict) -> dict:
    return research.begin_preflight(case["root"], trace=case["trace"],
        goal_reading=case["goal_reading"], grant=case["grant"])


def automatic_turn(case: dict) -> list[dict]:
    return [event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="automatic-turn"), goal_message(case["spec"].identity)]


def finish_preflight(case: dict) -> dict:
    return research.complete_preflight(case["root"], goal_reading=case["goal_reading"], grant=case["grant"])


def dispatch_probe(case: dict, monkeypatch: pytest.MonkeyPatch) -> list:
    """Plant an otherwise valid proposal; exercise advance's own launch guard."""
    changed = candidate(case, "candidate guide")
    proposal = research.ResearchIteration(case["spec"].identity, 1, case["spec"].initial_baseline,
        changed, "Synthetic dispatch-boundary test.")
    research._publish(case["root"] / "iterations/0001", "iteration.json", proposal)
    calls = []
    child = SimpleNamespace(identity="a"*64, schedule=(("cli-canary", "baseline", 0),
                                                    ("cli-canary", "candidate", 0)))
    monkeypatch.setattr(research, "_prepare", lambda *args: None)
    monkeypatch.setattr(research, "_child", lambda *args: (child, [], [], []))
    monkeypatch.setattr(research, "_account", lambda *args: {"started": len(calls), "completed": len(calls),
        "spent": Decimal(0), "reserved": Decimal(0), "faults": []})
    def dispatch(*args, **kwargs):
        calls.append(kwargs)
        return {"admission_hold": "operator_stop"}
    monkeypatch.setattr(harness, "configured_campaign", dispatch)
    return calls


def test_absent_preflight_prevents_first_provider_dispatch(live_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = live_case
    calls = dispatch_probe(case, monkeypatch)
    result = research.advance_research(case["root"], grant=case["grant"], stop_after=1)
    assert result["state"] == "held" and not calls


def test_passing_preflight_allows_first_dispatch_and_owns_no_attempts(live_case: dict,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    case = live_case
    start = start_preflight(case)
    assert start["provider_calls"] == 0
    assert not list((case["root"] / "iterations").iterdir())
    append_trace(case["trace"], automatic_turn(case))
    receipt = finish_preflight(case)
    assert receipt["preflight_passed"] is True and receipt["started_attempts"] == 0
    assert research.report_research(case["root"])["started_attempts"] == 0
    calls = dispatch_probe(case, monkeypatch)
    result = research.advance_research(case["root"], grant=case["grant"],
        goal_reading=case["goal_reading"], stop_after=1)
    assert len(calls) == 1 and calls[0]["live_grant"] is not None
    assert result["started_attempts"] == 1 and result["hold"] == "operator_stop"


@pytest.mark.parametrize("kinds", HOST_CONTEXT_KINDS)
def test_host_context_preserves_preflight(live_case: dict, monkeypatch: pytest.MonkeyPatch, kinds: list[str]) -> None:
    case = live_case
    start = start_preflight(case)
    rows = automatic_turn(case)
    append_trace(case["trace"], [host_context_message(kinds, "first-turn"), rows[0],
        host_context_message(kinds, "first-turn"), rows[1], host_context_message(kinds), rows[2],
        host_context_message(kinds)])
    receipt = finish_preflight(case)
    suffix = case["trace"].read_bytes()[start["context"]["prefix_bytes"]:]
    assert receipt["preflight_passed"] is True
    assert receipt["trace_suffix_sha256"] == research.hashlib.sha256(suffix).hexdigest()
    calls = dispatch_probe(case, monkeypatch)
    result = research.advance_research(case["root"], grant=case["grant"],
        goal_reading=case["goal_reading"], stop_after=1)
    assert len(calls) == 1 and result["hold"] == "operator_stop"


@pytest.mark.parametrize("kinds", HOST_CONTEXT_KINDS)
@pytest.mark.parametrize("new_turn", [False, True])
def test_host_context_cannot_qualify_preflight_turn(live_case: dict, kinds: list[str], new_turn: bool) -> None:
    case = live_case
    start_preflight(case)
    rows = automatic_turn(case)[:2] if new_turn else []
    append_trace(case["trace"], [*rows, host_context_message(kinds, "automatic-turn" if new_turn else "first-turn")])
    with pytest.raises(RecordIntegrityError, match="active automatic Goal turn"):
        finish_preflight(case)
    assert not (case["root"] / "preflight.json").exists()


@pytest.mark.parametrize("kinds", REJECTED_USER_KINDS)
def test_disallowed_user_kinds_prevent_preflight(live_case: dict, kinds: list[str]) -> None:
    case = live_case
    start_preflight(case)
    append_trace(case["trace"], [*automatic_turn(case), host_context_message(kinds)])
    with pytest.raises(RecordIntegrityError, match="non-Goal user input"):
        finish_preflight(case)
    assert not (case["root"] / "preflight.json").exists()


@pytest.mark.parametrize("kinds", HOST_CONTEXT_KINDS)
@pytest.mark.parametrize("defect", ["extra_item", "missing_item", "not_list"])
def test_host_context_requires_kind_for_each_item_before_dispatch(live_case: dict,
        monkeypatch: pytest.MonkeyPatch, kinds: list[str], defect: str) -> None:
    case = live_case
    start_preflight(case)
    message = host_context_message(kinds)
    if defect == "extra_item":
        message["payload"]["content"].append({"type": "input_text", "text": "Synthetic unlabelled input."})
    elif defect == "missing_item":
        message["payload"]["content"].pop()
    else:
        message["payload"]["content"] = None
    append_trace(case["trace"], [*automatic_turn(case), message])
    with pytest.raises(RecordIntegrityError, match="non-Goal user input"):
        finish_preflight(case)
    assert not (case["root"] / "preflight.json").exists()
    calls = dispatch_probe(case, monkeypatch)
    result = research.advance_research(case["root"], grant=case["grant"],
        goal_reading=case["goal_reading"], stop_after=1)
    assert result["state"] == "held" and not calls


@pytest.mark.parametrize("kind", ["thread_goal_updated", "thread_settings_applied"])
def test_host_context_does_not_hide_manual_resume(live_case: dict, kind: str) -> None:
    case = live_case
    start_preflight(case)
    rows = automatic_turn(case)
    append_trace(case["trace"], [rows[0], host_context_message(["agents_md.instructions"], "first-turn"),
        event(kind, goal=case["goal_reading"]["goal"]), *rows[1:]])
    with pytest.raises(RecordIntegrityError, match="manual resume"):
        finish_preflight(case)
    assert not (case["root"] / "preflight.json").exists()


@pytest.mark.parametrize("defect,reason", [
    ("missing_api", "Goal API reading"), ("wrong_thread", "active native turn"),
    ("wrong_objective", "not active"), ("manual_input", "non-Goal user input"),
    ("wrong_turn_order", "distinct turn"), ("wrong_input_objective", "objective differs"),
    ("missing_metadata", "non-Goal user input"), ("paused_api", "not active")])
def test_failed_preflight_prevents_first_provider_dispatch(live_case: dict, monkeypatch: pytest.MonkeyPatch,
                                                         defect: str, reason: str) -> None:
    case = live_case
    start_preflight(case)
    rows = automatic_turn(case)
    reading = deepcopy(case["goal_reading"])
    if defect == "missing_api":
        reading = None
    elif defect == "wrong_thread":
        reading["goal"]["threadId"] = "foreign-thread"
    elif defect == "wrong_objective":
        reading["goal"]["objective"] = "Different work"
    elif defect == "manual_input":
        rows[2]["payload"]["internal_chat_message_metadata_passthrough"]["content_item_kinds"] = ["text"]
    elif defect == "wrong_turn_order":
        rows.pop(0)
    elif defect == "wrong_input_objective":
        rows[2]["payload"]["content"][0]["text"] = rows[2]["payload"]["content"][0]["text"].replace(
            "<objective>Research ", "<objective>Different work for ")
    elif defect == "missing_metadata":
        rows[2]["payload"].pop("internal_chat_message_metadata_passthrough")
    elif defect == "paused_api":
        reading["goal"]["status"] = "paused"
    append_trace(case["trace"], rows)
    with pytest.raises(RecordIntegrityError, match=reason):
        research.complete_preflight(case["root"], goal_reading=reading, grant=case["grant"])
    assert not (case["root"] / "preflight.json").exists()
    calls = dispatch_probe(case, monkeypatch)
    result = research.advance_research(case["root"], grant=case["grant"],
        goal_reading=case["goal_reading"], stop_after=1)
    assert result["state"] == "held" and not calls


def test_live_proposal_admission_requires_passing_preflight(live_case: dict) -> None:
    case = live_case
    changed = candidate(case, "candidate guide")
    proposal = {"baseline": case["spec"].initial_baseline, "candidate": changed,
                "hypothesis": "Synthetic admission check."}
    with pytest.raises(RecordIntegrityError, match="passing preflight"):
        research.register_proposal(case["root"], proposal, grant=case["grant"], goal_reading=case["goal_reading"])
    assert not list((case["root"] / "iterations").iterdir())
    start_preflight(case)
    append_trace(case["trace"], automatic_turn(case))
    finish_preflight(case)
    _, created = research.register_proposal(case["root"], proposal, grant=case["grant"], goal_reading=case["goal_reading"])
    assert created


@pytest.mark.parametrize("defect", ["missing", "thread", "objective", "inactive"])
def test_initial_goal_reading_must_bind_before_preflight_publication(live_case: dict, defect: str) -> None:
    case = live_case
    reading = deepcopy(case["goal_reading"])
    if defect == "missing":
        reading = None
    elif defect == "thread":
        reading["goal"]["threadId"] = "foreign-thread"
    elif defect == "objective":
        reading["goal"]["objective"] = "unrelated work"
    else:
        reading["goal"]["status"] = "blocked"
    with pytest.raises(RecordIntegrityError):
        research.begin_preflight(case["root"], trace=case["trace"], goal_reading=reading, grant=case["grant"])
    assert not (case["root"] / "preflight-start.json").exists()
    assert not (case["root"] / "preflight.json").exists()


def test_passing_preflight_does_not_replace_operator_grant(live_case: dict) -> None:
    case = live_case
    start_preflight(case)
    append_trace(case["trace"], automatic_turn(case))
    finish_preflight(case)
    with pytest.raises(RecordIntegrityError, match="operator-supplied"):
        research.advance_research(case["root"], grant=None, goal_reading=case["goal_reading"])


def test_frozen_preflight_cannot_be_replaced(live_case: dict) -> None:
    case = live_case
    start_preflight(case)
    append_trace(case["trace"], automatic_turn(case))
    finish_preflight(case)
    path = case["root"] / "preflight.json"
    before = path.read_bytes()
    append_trace(case["trace"], [event("token_count", count=1)])
    with pytest.raises(RecordIntegrityError, match="conflicting immutable"):
        finish_preflight(case)
    assert path.read_bytes() == before


@pytest.mark.parametrize("defect", ["missing_receipt", "receipt_bit", "receipt_run", "receipt_grant",
    "host", "thread", "goal", "inactive_goal", "missing_current_api", "trace", "controller"])
def test_invalidated_preflight_prevents_dispatch(live_case: dict, monkeypatch: pytest.MonkeyPatch,
                                               defect: str) -> None:
    case = live_case
    start_preflight(case)
    append_trace(case["trace"], automatic_turn(case))
    finish_preflight(case)
    reading = deepcopy(case["goal_reading"])
    path = case["root"] / "preflight.json"
    if defect == "missing_receipt":
        path.unlink()
    elif defect in ("receipt_bit", "receipt_run", "receipt_grant"):
        receipt = json.loads(path.read_bytes())
        if defect == "receipt_bit":
            receipt["preflight_passed"] = 1
        else:
            receipt["bindings"]["research_id" if defect == "receipt_run" else "grant_id"] = "0"*64
        path.write_text(json.dumps(receipt))
    elif defect == "host":
        monkeypatch.setattr(research.socket, "gethostname", lambda: "different-host")
    elif defect == "thread":
        reading["goal"]["threadId"] = "different-thread"
    elif defect == "goal":
        reading["goal"]["createdAt"] = 9
    elif defect == "inactive_goal":
        reading["goal"]["status"] = "blocked"
    elif defect == "missing_current_api":
        reading = None
    elif defect == "trace":
        case["trace"].write_bytes(case["trace"].read_bytes().replace(b"automatic-turn", b"different-turn"))
    elif defect == "controller":
        original = research.sha256_file
        monkeypatch.setattr(research, "sha256_file", lambda path: "0"*64 if str(path) == research.__file__ else original(path))
    calls = dispatch_probe(case, monkeypatch)
    if defect == "controller":
        with pytest.raises(RecordIntegrityError, match="frozen evaluator"):
            research.advance_research(case["root"], grant=case["grant"], goal_reading=reading, stop_after=1)
    else:
        result = research.advance_research(case["root"], grant=case["grant"], goal_reading=reading, stop_after=1)
        assert result["state"] == "held"
    assert not calls


def test_preflight_removed_during_preparation_prevents_dispatch(live_case: dict,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    case = live_case
    start_preflight(case)
    append_trace(case["trace"], automatic_turn(case))
    finish_preflight(case)
    calls = dispatch_probe(case, monkeypatch)
    monkeypatch.setattr(research, "_prepare", lambda *args: (case["root"] / "preflight.json").unlink())
    result = research.advance_research(case["root"], grant=case["grant"],
        goal_reading=case["goal_reading"], stop_after=1)
    assert result["state"] == "held" and not calls


def test_preflight_cannot_be_created_after_admission(live_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = live_case
    start_preflight(case)
    append_trace(case["trace"], automatic_turn(case))
    dispatch_probe(case, monkeypatch)
    with pytest.raises(RecordIntegrityError, match="unused research"):
        finish_preflight(case)
    assert not (case["root"] / "preflight.json").exists()


def test_preflight_cli_freezes_receipt_without_any_trials(research_case: dict, tmp_path: Path) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    trace, api, grant = (tmp_path / name for name in ("native.jsonl", "goal-api.json", "grant.json"))
    append_trace(trace, [{"type": "session_meta", "payload": {"id": THREAD}},
        event("task_started", turn_id="first-turn")])
    api.write_text(json.dumps(goal_reading(case["spec"].identity)))
    grant.write_text(json.dumps(research.record_dict(case["grant"])))
    entry = [sys.executable, "-I", research.__file__]
    def invoke(action: str, *extra: str) -> dict:
        result = subprocess.run([*entry, action, str(case["root"]), "--grant", str(grant),
            "--goal-reading", str(api), *extra], capture_output=True, timeout=20)
        assert result.returncode == 0 and not result.stderr, result.stdout
        return json.loads(result.stdout)
    start = invoke("preflight-start", "--trace", str(trace))
    assert start["provider_calls"] == 0
    append_trace(trace, [event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="automatic-turn"), goal_message(case["spec"].identity)])
    receipt = invoke("preflight-finish")
    assert receipt["preflight_passed"] is True and receipt["started_attempts"] == 0
    assert json.loads((case["root"] / "preflight.json").read_bytes()) == receipt
    assert not list((case["root"] / "iterations").iterdir())
    assert research.report_research(case["root"])["started_attempts"] == 0


@pytest.mark.parametrize("kind", ["thread_goal_updated", "thread_settings_applied"])
@pytest.mark.parametrize("position", [1, 2])
def test_resume_events_prevent_preflight(live_case: dict, monkeypatch: pytest.MonkeyPatch,
                                       kind: str, position: int) -> None:
    case = live_case
    start_preflight(case)
    rows = automatic_turn(case)
    rows.insert(position, event(kind, goal=case["goal_reading"]["goal"]))
    append_trace(case["trace"], rows)
    with pytest.raises(RecordIntegrityError, match="manual resume"):
        finish_preflight(case)
    assert not (case["root"] / "preflight.json").exists()
    calls = dispatch_probe(case, monkeypatch)
    result = research.advance_research(case["root"], grant=case["grant"],
        goal_reading=case["goal_reading"], stop_after=1)
    assert result["state"] == "held" and not calls


def test_matching_settings_and_goal_events_inside_active_turns_allow_preflight(live_case: dict) -> None:
    case = live_case
    start_preflight(case)
    updates = [event("thread_settings_applied"),
               event("thread_goal_updated", goal=case["goal_reading"]["goal"])]
    append_trace(case["trace"], [*updates, *automatic_turn(case), *updates])
    assert finish_preflight(case)["preflight_passed"] is True


@pytest.mark.parametrize("character", ["&", "<", ">"])
def test_xml_sensitive_objective_refused_before_preflight_publication(live_case: dict, character: str) -> None:
    case = live_case
    case["goal_reading"]["goal"]["objective"] += " " + character
    with pytest.raises(RecordIntegrityError, match="objective must not contain"):
        start_preflight(case)
    assert not (case["root"] / "preflight-start.json").exists()
    assert not (case["root"] / "preflight.json").exists()


@pytest.mark.parametrize("new_turn", [False, True])
def test_receipt_requires_goal_input_before_first_dispatch(live_case: dict, monkeypatch: pytest.MonkeyPatch,
                                                         new_turn: bool) -> None:
    case = live_case
    start_preflight(case)
    rows = automatic_turn(case)[:2] if new_turn else [event("token_count", count=1)]
    append_trace(case["trace"], rows)
    with pytest.raises(RecordIntegrityError, match="active automatic Goal turn"):
        finish_preflight(case)
    assert not (case["root"] / "preflight.json").exists()
    calls = dispatch_probe(case, monkeypatch)
    result = research.advance_research(case["root"], grant=case["grant"],
        goal_reading=case["goal_reading"], stop_after=1)
    assert result["state"] == "held" and not calls


@pytest.mark.parametrize("tail_size", [1, 1024 * 1024 + 1])
def test_preflight_partial_tail_freezes_only_complete_records(live_case: dict, tail_size: int) -> None:
    case = live_case
    prefix = case["trace"].read_bytes()
    partial = b'{"type":"event_msg","payload":{"type":"token_count","text":"' + b"x" * tail_size
    with case["trace"].open("ab") as stream:
        stream.write(partial)
    start = start_preflight(case)
    assert start["context"]["prefix_bytes"] == len(prefix)
    assert start["context"]["prefix_sha256"] == research.hashlib.sha256(prefix).hexdigest()
    with case["trace"].open("ab") as stream:
        stream.write(b'"}}\n')
    append_trace(case["trace"], automatic_turn(case))
    complete = case["trace"].read_bytes()
    with case["trace"].open("ab") as stream:
        stream.write(partial + b"\xf0")
    receipt = finish_preflight(case)
    assert receipt["finish"]["prefix_bytes"] == len(complete)
    assert receipt["finish"]["prefix_sha256"] == research.hashlib.sha256(complete).hexdigest()
    assert receipt["trace_suffix_sha256"] == research.hashlib.sha256(complete[len(prefix):]).hexdigest()
    assert research.report_research(case["root"])["started_attempts"] == 0
