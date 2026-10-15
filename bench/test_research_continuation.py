"""Synthetic Codex 0.160.0 observation shapes and the native proof of one hypothesis's lifecycle; no Goal or provider is launched.

The receipts the proof reads are the ones a launch controller's response carries (see ``control.py``): ``controller_response``
builds that shape here, and ``loops/research-supervisor/test_control_research.py`` feeds the proof with the controller's own output."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from bench import research
from bench.manifest import canonical_json
from bench.test_research import candidate, research_case
from bench.trial_records import RecordIntegrityError
from bench.trial_records import record_dict


THREAD = "11111111-1111-4111-8111-111111111111"
HOST_CONTEXT_KINDS = [
    ["environments.environment_context"], ["agents_md.instructions"],
    ["environments.environment_context", "agents_md.instructions"],
]
REJECTED_USER_KINDS = [
    ["user.text"], ["unknown"], ["other"], [],
    ["environments.environment_context", "user.text"],
    ["agents_md.instructions", "unknown"],
    ["environments.environment_context", "goal.internal_context"],
    ["unknown", "agents_md.instructions"],
]


def event(kind: str, **payload: object) -> dict:
    return {"type": "event_msg", "payload": {"type": kind, **payload}}


def item(kind: str, **payload: object) -> dict:
    return {"type": "response_item", "payload": {"type": kind, **payload}}


def host_context_message(kinds: list[str], turn_id: str = "automatic-turn") -> dict:
    """Codex 0.160.0 host-message shapes, with invented IDs and text."""
    texts = {
        "environments.environment_context": "<environment_context>\n<current_date>2000-01-02</current_date>\n</environment_context>",
        "agents_md.instructions": "# AGENTS.md instructions\n\n<INSTRUCTIONS>\nUse synthetic fixture instructions.\n</INSTRUCTIONS>",
        "user.text": "continue",
        "unknown": "<hook_prompt>Continue this synthetic task.</hook_prompt>",
    }
    return item("message", role="user",
        content=[{"type": "input_text", "text": texts.get(kind, "Synthetic unrecognized input.")} for kind in kinds],
        internal_chat_message_metadata_passthrough={"content_item_kinds": kinds,
            "turn_id": turn_id, "create_time": 3.5})


def goal_message(research_id: str, turn_id: str = "automatic-turn") -> dict:
    return item("message", role="user", content=[{"type": "input_text", "text":
        '<codex_internal_context source="goal">\nContinue working toward the active thread goal.\n'
        '<objective>Research '+research_id+'</objective>\n</codex_internal_context>'}],
        internal_chat_message_metadata_passthrough={"content_item_kinds": ["goal.internal_context"],
            "turn_id": turn_id, "create_time": 3})


def goal_reading(research_id: str) -> dict:
    return {"goal": {"threadId": THREAD, "createdAt": 1, "updatedAt": 2,
        "status": "active", "objective": "Research "+research_id,
        "tokensUsed": 0, "timeUsedSeconds": 0},
        "remainingTokens": None, "completionBudgetReport": None}


def controller_response(**detail: object) -> dict:
    """A launch controller's accepted response to an advance, as the run agent's execution call prints it."""
    return {"accepted": True, "run_id": "d" * 64, "sequence": 2, "verb": "advance", "outcome": "active", "reason": None,
            "replayed": False, "detail": {"finished": False, "started_attempts": 0, "completed_attempts": 0, **detail}}


def registration_output(iteration_id: str, call_id: str = "advance-first", *, number: int = 1, created: object = True) -> dict:
    receipt = {"iteration_id": iteration_id, "number": number, "created": created, "provider_calls": 0,
               "next_action": "advance with the same supplied grant"}
    return execution_output(controller_response(registration=receipt), call_id)


def execution_text(printed: str, call_id: str) -> dict:
    """The output item of an execution call whose command printed `printed`, exactly as the host records it."""
    captured = {"chunk_id": "fixture", "exit_code": 0, "output": printed, "wall_time_seconds": 0.1, "original_token_count": 30}
    return item("custom_tool_call_output", call_id=call_id,
                output=[{"type": "input_text", "text": canonical_json(captured)}])


def execution_output(shown: dict, call_id: str) -> dict:
    return execution_text(canonical_json(shown)+"\n", call_id)


def append_trace(path: Path, rows: list[dict]) -> None:
    with path.open("ab") as stream:
        for row in rows:
            stream.write((canonical_json(row)+"\n").encode())


@pytest.fixture
def unused_case(research_case: dict, tmp_path: Path) -> dict:
    """An initialized definition with no iteration, and a native trace inside the first turn of the Goal thread."""
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    trace = tmp_path / "native.jsonl"
    append_trace(trace, [{"type": "session_meta", "payload": {"id": THREAD}}, event("task_started", turn_id="first-turn")])
    return {**case, "trace": trace, "goal_reading": goal_reading(case["spec"].identity)}


@pytest.fixture
def continuation_case(unused_case: dict) -> dict:
    """The lifecycle of one hypothesis, with the evidence trace stopped at the preflight-start boundary and the suffix a
    native run would add after it: Goal re-entry, the response that registered the proposal and the response that finished
    the run, each carrying its receipt."""
    case = unused_case
    start = research.begin_preflight(case["root"], trace=case["trace"], goal_reading=case["goal_reading"], grant=case["grant"])
    proposal = candidate(case, "protected proposal", protected=True)
    registered, created = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": proposal, "hypothesis": "Exercise the manager lifecycle."}, grant=case["grant"])
    assert created is True
    final = research.advance_research(case["root"], grant=case["grant"])
    assert final["state"] == "finished" and final["started_attempts"] == 0
    suffix = [event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="automatic-turn"), goal_message(case["spec"].identity),
        item("custom_tool_call", name="exec", call_id="advance-first", input="fixture command"),
        execution_output(controller_response(registration=research.registration_receipt(registered, True)), "advance-first"),
        item("custom_tool_call", name="exec", call_id="advance-final", input="fixture replay"),
        execution_output(controller_response(finished=True, terminal=research.terminal_receipt(final)), "advance-final")]
    return {**case, "start": start, "suffix": suffix, "iteration": registered.identity, "final": final, "item": registered}


def verify(case: dict) -> dict:
    return research.verify_continuation(case["root"], case["start"])


def test_native_continuation_binds_exact_decisions_and_turns(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    verified = verify(case)
    assert verified["continuation_verified"] is True
    assert verified["first_turn_id"] == "first-turn"
    assert verified["continuation_turn_id"] == "automatic-turn"
    assert verified["iteration_id"] == case["iteration"]
    assert verified["research_id"] == case["spec"].identity and verified["provider_calls"] == 0
    assert verified["scope"] == "native one-hypothesis lifecycle only; not live readiness or autonomy between ideas"
    assert verified["start_sha256"] == research.sha256_text(canonical_json(case["start"]))
    assert verified["trace_prefix_sha256"] == case["start"]["context"]["prefix_sha256"]
    payload = case["trace"].read_bytes()
    assert verified["trace_verified_bytes"] == len(payload)
    assert verified["trace_suffix_sha256"] == research.hashlib.sha256(payload[case["start"]["context"]["prefix_bytes"]:]).hexdigest()
    assert research.report_research(case["root"])["started_attempts"] == 0


def test_a_passing_preflight_in_the_same_automatic_flow_does_not_disturb_the_proof(unused_case: dict) -> None:
    case = unused_case
    start = research.begin_preflight(case["root"], trace=case["trace"], goal_reading=case["goal_reading"], grant=case["grant"])
    append_trace(case["trace"], [event("task_complete", turn_id="first-turn"), event("task_started", turn_id="automatic-turn"),
                                 goal_message(case["spec"].identity)])
    receipt = research.complete_preflight(case["root"], goal_reading=case["goal_reading"], grant=case["grant"])
    assert receipt["preflight_passed"] is True
    registered, _ = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": candidate(case, "protected proposal", protected=True), "hypothesis": "After a passing preflight."},
        grant=case["grant"])
    final = research.advance_research(case["root"], grant=case["grant"])
    append_trace(case["trace"], [item("custom_tool_call", name="exec", call_id="advance-first", input="register"),
        registration_output(registered.identity), item("custom_tool_call", name="exec", call_id="advance-final", input="report"),
        execution_output(controller_response(terminal=research.terminal_receipt(final)), "advance-final")])
    assert research.verify_continuation(case["root"], start)["continuation_verified"] is True


@pytest.mark.parametrize("kinds", HOST_CONTEXT_KINDS)
def test_host_context_preserves_continuation(continuation_case: dict, kinds: list[str]) -> None:
    case = continuation_case
    suffix = case["suffix"]
    rows = [host_context_message(kinds, "first-turn"), suffix[0],
        host_context_message(kinds, "first-turn"), suffix[1], host_context_message(kinds), suffix[2],
        host_context_message(kinds), *suffix[3:5], host_context_message(kinds), *suffix[5:]]
    append_trace(case["trace"], rows)
    verified = verify(case)
    payload = case["trace"].read_bytes()
    assert verified["continuation_verified"] is True
    assert verified["trace_verified_bytes"] == len(payload)
    assert verified["trace_suffix_sha256"] == research.hashlib.sha256(payload[case["start"]["context"]["prefix_bytes"]:]).hexdigest()


@pytest.mark.parametrize("kinds", HOST_CONTEXT_KINDS)
@pytest.mark.parametrize("earlier_goal_turn", [False, True])
def test_host_context_cannot_qualify_continuation_turn(continuation_case: dict, kinds: list[str],
                                                    earlier_goal_turn: bool) -> None:
    case = continuation_case
    rows = list(case["suffix"][:2])
    if earlier_goal_turn:
        first_goal = goal_message(case["spec"].identity)
        first_goal["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = "intermediate-turn"
        rows = [rows[0], event("task_started", turn_id="intermediate-turn"), first_goal,
            event("task_complete", turn_id="intermediate-turn"), rows[1]]
    append_trace(case["trace"], [*rows, host_context_message(kinds), *case["suffix"][3:]])
    with pytest.raises(RecordIntegrityError, match="missing native continuation"):
        verify(case)


@pytest.mark.parametrize("kinds", REJECTED_USER_KINDS)
def test_disallowed_user_kinds_prevent_continuation(continuation_case: dict, kinds: list[str]) -> None:
    case = continuation_case
    append_trace(case["trace"], [*case["suffix"][:3], host_context_message(kinds), *case["suffix"][3:]])
    with pytest.raises(RecordIntegrityError, match="non-Goal user input"):
        verify(case)


@pytest.mark.parametrize("kinds", HOST_CONTEXT_KINDS)
@pytest.mark.parametrize("defect", ["extra_item", "missing_item", "not_list"])
def test_host_context_requires_kind_for_each_item_in_continuation(continuation_case: dict,
                                                               kinds: list[str], defect: str) -> None:
    case = continuation_case
    message = host_context_message(kinds)
    if defect == "extra_item":
        message["payload"]["content"].append({"type": "input_text", "text": "Synthetic unlabelled input."})
    elif defect == "missing_item":
        message["payload"]["content"].pop()
    else:
        message["payload"]["content"] = None
    append_trace(case["trace"], [*case["suffix"][:3], message, *case["suffix"][3:]])
    with pytest.raises(RecordIntegrityError, match="non-Goal user input"):
        verify(case)


@pytest.mark.parametrize("kind", ["thread_goal_updated", "thread_settings_applied"])
@pytest.mark.parametrize("position", [1, 2])
def test_resume_events_prevent_continuation(continuation_case: dict, kind: str, position: int) -> None:
    case = continuation_case
    suffix = deepcopy(case["suffix"])
    suffix.insert(position, event(kind, goal=case["goal_reading"]["goal"]))
    append_trace(case["trace"], suffix)
    with pytest.raises(RecordIntegrityError, match="manual resume"):
        verify(case)


@pytest.mark.parametrize("kind", ["thread_goal_updated", "thread_settings_applied"])
def test_resume_events_in_later_gap_prevent_continuation(continuation_case: dict, kind: str) -> None:
    case = continuation_case
    first_goal = goal_message(case["spec"].identity)
    first_goal["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = "intermediate-turn"
    suffix = [event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="intermediate-turn"), first_goal,
        event("task_complete", turn_id="intermediate-turn"),
        event(kind, goal=case["goal_reading"]["goal"]), *case["suffix"][1:]]
    append_trace(case["trace"], suffix)
    with pytest.raises(RecordIntegrityError, match="manual resume"):
        verify(case)


def test_matching_settings_and_goal_events_inside_active_turns_allow_continuation(continuation_case: dict) -> None:
    case = continuation_case
    updates = [event("thread_settings_applied"),
               event("thread_goal_updated", goal=case["goal_reading"]["goal"])]
    append_trace(case["trace"], [*updates, *case["suffix"][:3], *updates, *case["suffix"][3:]])
    assert verify(case)["continuation_verified"]


def test_the_boundary_freezes_only_complete_records(unused_case: dict) -> None:
    case = unused_case
    prefix = case["trace"].read_bytes()
    with case["trace"].open("ab") as stream:
        stream.write(b'{"type":"event_msg","payload":')
    start = research.begin_preflight(case["root"], trace=case["trace"], goal_reading=case["goal_reading"], grant=case["grant"])
    assert start["context"]["prefix_bytes"] == len(prefix)
    assert start["context"]["prefix_sha256"] == research.hashlib.sha256(prefix).hexdigest()


def test_continuation_partial_tail_is_not_a_terminal_receipt(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"][:-1])
    terminal = (canonical_json(case["suffix"][-1])+"\n").encode()
    with case["trace"].open("ab") as stream:
        stream.write(terminal[:-1])
    with pytest.raises(RecordIntegrityError, match="missing native continuation"):
        verify(case)
    with case["trace"].open("ab") as stream:
        stream.write(b"\n")
    assert verify(case)["continuation_verified"]


def test_the_boundary_uses_the_goal_api_reading_despite_an_unrelated_historical_goal(unused_case: dict) -> None:
    case = unused_case
    append_trace(case["trace"], [event("thread_goal_updated", threadId=THREAD,
        goal={"threadId": THREAD, "createdAt": 0, "status": "paused", "objective": "Old unrelated work"})])
    start = research.begin_preflight(case["root"], trace=case["trace"], goal_reading=case["goal_reading"], grant=case["grant"])
    context = start["context"]
    assert context["goal_reading"] == case["goal_reading"]
    assert context["goal_created_at"] == 1
    assert context["goal_reading_sha256"] == research.sha256_text(canonical_json(case["goal_reading"]))
    case["goal_reading"]["goal"]["status"] = "paused"
    assert context["goal_reading"]["goal"]["status"] == "active"


def test_goal_observation_can_be_checked_before_any_research_admission(research_case: dict, tmp_path: Path) -> None:
    case = research_case
    trace = tmp_path / "native.jsonl"
    append_trace(trace, [{"type": "session_meta", "payload": {"id": THREAD}},
        event("task_started", turn_id="preflight-turn")])
    context = research._native_boundary_context(trace, trace.stat().st_size,
        case["spec"].identity, goal_reading(case["spec"].identity))
    assert context["first_turn_id"] == "preflight-turn"
    assert not case["root"].exists()


def test_a_tampered_boundary_is_refused_whether_supplied_or_saved(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    supplied = deepcopy(case["start"])
    supplied["context"]["goal_reading"]["goal"]["tokensUsed"] = 1
    with pytest.raises(RecordIntegrityError, match="differs from the saved boundary"):
        research.verify_continuation(case["root"], supplied)
    # A record changed in the root as well still has to replay from the trace prefix.
    saved = case["root"] / "preflight-start.json"
    original = saved.read_bytes()
    saved.write_text(canonical_json(supplied) + "\n")
    with pytest.raises(RecordIntegrityError, match="does not replay"):
        research.verify_continuation(case["root"], supplied)
    saved.write_bytes(original)
    assert verify(case)["continuation_verified"]


def test_multiline_native_objective_matches_goal_api_reading(continuation_case: dict) -> None:
    case = continuation_case
    suffix = deepcopy(case["suffix"])
    text = suffix[2]["payload"]["content"][0]["text"]
    suffix[2]["payload"]["content"][0]["text"] = text.replace("<objective>", "<objective>\n").replace(
        "</objective>", "\n</objective>")
    append_trace(case["trace"], suffix)
    assert verify(case)["continuation_verified"]


@pytest.mark.parametrize("defect", ["manual_message", "manual_event", "missing_metadata", "quoted_goal",
    "wrong_goal", "changed_goal", "paused_goal", "no_turn_end", "same_turn", "delayed_output",
    "missing_call", "wrong_iteration", "second_number", "nonzero_exit", "unfinished_output", "malformed_proof",
    "missing_created", "false_created", "numeric_created", "completed_before_report",
    "journal_only", "terminal_before_registration", "stale_goal_turn", "missing_goal_turn",
    "changed_objective_same_research", "missing_objective", "unrelated_receipt", "forged_terminal", "top_level_receipt",
    "refused_response", "terminal_is_the_report", "terminal_with_a_label", "terminal_of_another_run",
    "registration_outside_detail", "registration_without_detail", "terminal_without_schema"])
def test_native_continuation_refuses_missing_or_contradictory_evidence(continuation_case: dict, defect: str) -> None:
    case = continuation_case
    suffix = deepcopy(case["suffix"])
    if defect == "manual_message":
        suffix.insert(2, item("message", role="user", content=[{"type": "input_text", "text": "continue"}]))
    elif defect == "manual_event":
        suffix.insert(2, event("user_message", message="continue"))
    elif defect == "missing_metadata":
        suffix[2]["payload"].pop("internal_chat_message_metadata_passthrough")
    elif defect == "stale_goal_turn":
        suffix[2]["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = "first-turn"
    elif defect == "missing_goal_turn":
        suffix[2]["payload"]["internal_chat_message_metadata_passthrough"].pop("turn_id")
    elif defect == "quoted_goal":
        suffix[2]["payload"]["content"][0]["text"] = "Quoted: "+suffix[2]["payload"]["content"][0]["text"]
    elif defect == "wrong_goal":
        suffix[2] = goal_message("0"*64)
    elif defect == "changed_objective_same_research":
        suffix[2]["payload"]["content"][0]["text"] = suffix[2]["payload"]["content"][0]["text"].replace(
            "<objective>Research ", "<objective>Different work for ")
    elif defect == "missing_objective":
        suffix[2]["payload"]["content"][0]["text"] = suffix[2]["payload"]["content"][0]["text"].replace(
            "<objective>", "<quoted>").replace("</objective>", "</quoted>")
    elif defect in ("changed_goal", "paused_goal"):
        suffix.insert(2, event("thread_goal_updated", threadId=THREAD, goal={"threadId": THREAD,
            "createdAt": 2 if defect == "changed_goal" else 1, "status": "paused" if defect == "paused_goal" else "active",
            "objective": "Research "+case["spec"].identity}))
    elif defect == "no_turn_end":
        suffix.pop(0)
    elif defect == "same_turn":
        suffix[1]["payload"]["turn_id"] = "first-turn"
    elif defect == "delayed_output":
        suffix.insert(0, suffix.pop(3))
    elif defect == "missing_call":
        suffix.pop(3)
    elif defect == "wrong_iteration":
        suffix[4] = registration_output("0"*64)
    elif defect == "second_number":
        suffix[4] = registration_output(case["iteration"], number=2)
    elif defect in ("missing_created", "false_created", "numeric_created"):
        captured = json.loads(suffix[4]["payload"]["output"][0]["text"])
        shown = json.loads(captured["output"])
        receipt = shown["detail"]["registration"]
        if defect == "missing_created":
            receipt.pop("created")
        else:
            receipt["created"] = False if defect == "false_created" else 1
        suffix[4] = execution_output(shown, "advance-first")
    elif defect == "top_level_receipt":  # the shape research's own command prints, which no controller response has
        suffix[4] = execution_output(research.registration_receipt(case["item"], True), "advance-first")
    elif defect == "refused_response":
        shown = controller_response(registration=research.registration_receipt(case["item"], True))
        suffix[4] = execution_output({**shown, "accepted": False}, "advance-first")
    elif defect == "registration_outside_detail":
        suffix[4] = execution_output({**controller_response(), "registration": research.registration_receipt(case["item"], True)},
                                     "advance-first")
    elif defect == "registration_without_detail":  # an accepted response whose receipt sits beside, not inside, its detail
        suffix[4] = execution_output({"accepted": True, "registration": research.registration_receipt(case["item"], True)},
                                     "advance-first")
    elif defect == "completed_before_report":
        suffix.insert(5, event("thread_goal_updated", threadId=THREAD, goal={"threadId": THREAD,
            "createdAt": 1, "status": "complete", "objective": "Research "+case["spec"].identity}))
    elif defect == "journal_only":
        suffix[4] = item("message", role="assistant", content=[{"type": "output_text",
            "text": canonical_json({"iteration_id": case["iteration"], "number": 1})}])
    elif defect == "terminal_before_registration":
        suffix[3:] = [*suffix[5:], *suffix[3:5]]
    elif defect == "unrelated_receipt":
        suffix[-1] = execution_output({"state": "finished", "research_id": case["spec"].identity}, "advance-final")
    elif defect == "forged_terminal":  # the digest of a report that says something else
        suffix[-1] = execution_output(controller_response(terminal=research.terminal_receipt(
            {**case["final"], "decisions": [], "iterations": 0})), "advance-final")
    elif defect == "terminal_is_the_report":  # the report itself, which is neither compact nor the receipt
        suffix[-1] = execution_output(controller_response(terminal=case["final"]), "advance-final")
    elif defect == "terminal_with_a_label":  # a receipt that carried the verdict is not the receipt the controller issues
        suffix[-1] = execution_output(controller_response(terminal={**research.terminal_receipt(case["final"]),
            "verdict": case["final"]["decisions"][0]["verdict"]}), "advance-final")
    elif defect == "terminal_of_another_run":
        suffix[-1] = execution_output(controller_response(terminal={
            **research.terminal_receipt(case["final"]), "research_id": "0" * 64}), "advance-final")
    elif defect == "terminal_without_schema":
        shown = research.terminal_receipt(case["final"])
        suffix[-1] = execution_output(controller_response(terminal={key: value for key, value in shown.items() if key != "schema"}),
                                      "advance-final")
    elif defect in ("nonzero_exit", "unfinished_output"):
        capture = json.loads(suffix[-1]["payload"]["output"][0]["text"])
        capture["exit_code"] = 1 if defect == "nonzero_exit" else None
        suffix[-1]["payload"]["output"][0]["text"] = canonical_json(capture)
    if defect == "malformed_proof":
        append_trace(case["trace"], suffix[:-1])
        with case["trace"].open("ab") as stream:
            stream.write(b'{"private_sentinel":')
    else:
        append_trace(case["trace"], suffix)
    with pytest.raises(RecordIntegrityError) as error:
        verify(case)
    assert "private_sentinel" not in str(error.value)


@pytest.mark.parametrize("completed_first", [True, False])
def test_a_receipt_written_after_its_turn_completed_does_not_count(continuation_case: dict, completed_first: bool) -> None:
    """The registration is printed in the turn that called for it; the same output recorded once that turn has completed
    is not part of the automatic flow, so the terminal receipt of a later turn has no registration to follow."""
    case = continuation_case
    first = case["suffix"][:5]
    complete, output = event("task_complete", turn_id="automatic-turn"), first.pop()
    second = [event("task_started", turn_id="second-turn"), goal_message(case["spec"].identity, "second-turn"), *case["suffix"][5:]]
    append_trace(case["trace"], [*first, *([complete, output] if completed_first else [output, complete]), *second])
    if completed_first:
        with pytest.raises(RecordIntegrityError, match="missing native continuation"):
            verify(case)
    else:
        assert verify(case)["continuation_verified"] is True


def test_a_registration_before_the_boundary_cannot_prove_the_lifecycle(continuation_case: dict) -> None:
    """The registration receipt is real and inside the automatic flow, but the boundary was drawn after it."""
    case = continuation_case
    append_trace(case["trace"], case["suffix"][:5])
    size = case["trace"].stat().st_size
    context = research._native_boundary_context(case["trace"], size, case["spec"].identity, case["goal_reading"])
    later = dict(case["start"], context=context)
    append_trace(case["trace"], case["suffix"][5:])
    saved = case["root"] / "preflight-start.json"
    saved.write_text(canonical_json(later) + "\n")
    with pytest.raises(RecordIntegrityError, match="missing native continuation"):
        research.verify_continuation(case["root"], later)
    saved.write_text(canonical_json(case["start"]) + "\n")
    assert verify(case)["continuation_verified"] is True


def test_a_receipt_inside_the_first_turn_before_the_automatic_flow_does_not_count(unused_case: dict) -> None:
    case = unused_case
    start = research.begin_preflight(case["root"], trace=case["trace"], goal_reading=case["goal_reading"], grant=case["grant"])
    registered, _ = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": candidate(case, "protected proposal", protected=True), "hypothesis": "Registered in the first turn."},
        grant=case["grant"])
    final = research.advance_research(case["root"], grant=case["grant"])
    append_trace(case["trace"], [item("custom_tool_call", name="exec", call_id="advance-first", input="register"),
        registration_output(registered.identity), event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="automatic-turn"), goal_message(case["spec"].identity),
        item("custom_tool_call", name="exec", call_id="advance-final", input="report"),
        execution_output(controller_response(finished=True, terminal=research.terminal_receipt(final)), "advance-final")])
    with pytest.raises(RecordIntegrityError, match="missing native continuation"):
        research.verify_continuation(case["root"], start)


def test_the_wrong_thread_cannot_open_a_boundary(unused_case: dict) -> None:
    case = unused_case
    foreign = goal_reading(case["spec"].identity)
    foreign["goal"]["threadId"] = "unrelated-thread"
    with pytest.raises(RecordIntegrityError, match="this thread"):
        research.begin_preflight(case["root"], trace=case["trace"], goal_reading=foreign, grant=case["grant"])
    assert not (case["root"] / "preflight-start.json").exists()


def test_a_trace_from_another_thread_fails_the_boundary_replay(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    original = case["trace"].read_bytes()
    case["trace"].write_bytes(original.replace(THREAD.encode(), b"22222222-2222-4222-8222-222222222222", 1))
    with pytest.raises(RecordIntegrityError, match="this thread"):
        verify(case)


def test_a_prefix_changed_while_the_proof_is_read_is_refused(continuation_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    original = research._native_continuation_records
    def tampering(context, research_id, stop):
        changed = False
        for row in original(context, research_id, stop):
            if not changed:  # same-length change inside the frozen prefix, after the boundary replayed
                case["trace"].write_bytes(case["trace"].read_bytes().replace(b"first-turn", b"other-turn", 1))
                changed = True
            yield row
    monkeypatch.setattr(research, "_native_continuation_records", tampering)
    with pytest.raises(RecordIntegrityError, match="prefix changed during verification"):
        verify(case)


def test_the_boundary_refuses_a_foreign_run_a_changed_prefix_and_an_unfinished_run(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    wrong = dict(case["start"], bindings={**case["start"]["bindings"], "research_id": "0"*64})
    with pytest.raises(RecordIntegrityError, match="saved boundary"):
        research.verify_continuation(case["root"], wrong)
    original = case["trace"].read_bytes()
    case["trace"].write_bytes(original.replace(b"first-turn", b"other-turn", 1))
    with pytest.raises(RecordIntegrityError, match="does not replay|prefix"):
        verify(case)
    case["trace"].write_bytes(original)
    assert verify(case)["continuation_verified"]
    (case["root"] / "iterations/0001/decision.json").unlink()
    with pytest.raises(RecordIntegrityError):
        verify(case)


def test_a_definition_without_a_saved_boundary_has_no_proof(research_case: dict) -> None:
    research.initialize_research(research_case["spec"], research_case["grant"])
    with pytest.raises((ValueError, OSError)):
        research.verify_continuation(research_case["root"], {"record": "research_preflight_start"})


def test_continuation_cli_is_read_only_and_returns_json(continuation_case: dict, tmp_path: Path) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    start = tmp_path / "start.json"
    start.write_text(canonical_json(case["start"]))
    process = subprocess.run([sys.executable, "-I", research.__file__, "verify-continuation",
        str(case["root"]), "--start", str(start)], capture_output=True, timeout=20)
    assert process.returncode == 0 and not process.stderr
    assert json.loads(process.stdout)["continuation_verified"] is True
    assert not list(case["root"].glob("iterations/*/canary"))
    removed = subprocess.run([sys.executable, "-I", research.__file__, "checkpoint", str(case["root"])],
                             capture_output=True, timeout=20)
    assert removed.returncode == 2 and b"invalid choice" in removed.stderr


@pytest.mark.parametrize("defect,reason", [
    ("no_goal", "not active"), ("paused_goal", "not active"),
    ("foreign_objective", "not active"), ("foreign_thread", "this thread"),
    ("foreign_api_thread", "this thread"), ("missing_reading", "Goal API reading"),
    ("completed_goal", "not active"), ("missing_creation", "creation"),
    ("closed_turn", "active native turn"), ("duplicate_key", "invalid native trace JSON")])
def test_the_boundary_requires_an_observed_active_goal(unused_case: dict, defect: str, reason: str) -> None:
    case = unused_case
    rows = [json.loads(line) for line in case["trace"].read_text().splitlines()]
    reading = deepcopy(case["goal_reading"])
    if defect == "no_goal":
        reading["goal"] = None
    elif defect == "paused_goal":
        reading["goal"]["status"] = "paused"
    elif defect == "completed_goal":
        reading["goal"]["status"] = "complete"
    elif defect == "missing_creation":
        reading["goal"].pop("createdAt")
    elif defect == "missing_reading":
        reading = None
    elif defect == "foreign_objective":
        reading["goal"]["objective"] = "An unrelated goal"
    elif defect == "foreign_api_thread":
        reading["goal"]["threadId"] = "unrelated-thread"
    elif defect == "foreign_thread":
        rows[0]["payload"]["id"] = "unrelated-thread"
    elif defect == "closed_turn":
        rows.append(event("task_complete", turn_id="first-turn"))
    case["trace"].write_text("".join(canonical_json(row)+"\n" for row in rows))
    if defect == "duplicate_key":
        with case["trace"].open("ab") as stream:
            stream.write(b'{"type":"event_msg","payload":{},"payload":{}}\n')
    with pytest.raises(RecordIntegrityError, match=reason):
        research.begin_preflight(case["root"], trace=case["trace"], goal_reading=reading, grant=case["grant"])


def test_decoder_consumes_captured_native_execution_envelope() -> None:
    fixture = Path(__file__).parent / "fixtures/native-continuation-exec.json"
    record = json.loads(fixture.read_bytes())
    receipts = list(research._native_execution_outputs(record["payload"]))
    assert receipts == [{"iteration_id": "a1"*32, "number": 2, "provider_calls": 0,
                         "next_action": "advance with the same supplied grant"}]
    changed = deepcopy(record["payload"])
    captured = json.loads(changed["output"][0]["text"])
    captured["exit_code"] = 1
    changed["output"][0]["text"] = canonical_json(captured)
    assert not list(research._native_execution_outputs(changed))


@pytest.mark.parametrize("field,value", [("thread_id", "different-thread"),
    ("goal_created_at", 2), ("goal_objective_sha256", "0"*64)])
def test_boundary_metadata_must_replay_from_the_native_prefix(continuation_case: dict, field: str, value: object) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    changed = deepcopy(case["start"])
    changed["context"][field] = value
    saved = case["root"] / "preflight-start.json"
    original = saved.read_bytes()
    saved.write_text(canonical_json(changed) + "\n")
    with pytest.raises(RecordIntegrityError, match="does not replay"):
        research.verify_continuation(case["root"], changed)
    saved.write_bytes(original)


def test_idempotent_registration_cannot_prove_automatic_creation(unused_case: dict, tmp_path: Path) -> None:
    case = unused_case
    start = research.begin_preflight(case["root"], trace=case["trace"], goal_reading=case["goal_reading"], grant=case["grant"])
    proposal = tmp_path / "proposal.json"
    grant = tmp_path / "grant.json"
    proposal.write_text(canonical_json({"baseline": case["spec"].initial_baseline,
        "candidate": candidate(case, "proposal created before the automatic turn", protected=True),
        "hypothesis": "Repeat registration must not count as new work."}))
    grant.write_text(canonical_json(record_dict(case["grant"])))
    def register() -> dict:
        result = subprocess.run([sys.executable, "-I", research.__file__, "register", str(case["root"]),
            str(proposal), "--grant", str(grant)], capture_output=True, timeout=20)
        assert result.returncode == 0 and not result.stderr
        return json.loads(result.stdout)
    before_goal = register()
    after_goal = register()
    assert before_goal["iteration_id"] == after_goal["iteration_id"]
    assert before_goal["created"] is True and after_goal["created"] is False
    item_ = research._iterations(case["root"], case["spec"])[0]
    assert before_goal == research.registration_receipt(item_, True) and after_goal == research.registration_receipt(item_, False)
    final = research.advance_research(case["root"], grant=case["grant"])
    append_trace(case["trace"], [item("custom_tool_call", name="exec", call_id="before-goal", input="register"),
        execution_output(controller_response(registration=before_goal), "before-goal"), event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="automatic-turn"), goal_message(case["spec"].identity),
        item("custom_tool_call", name="exec", call_id="repeat", input="register"),
        execution_output(controller_response(registration=after_goal), "repeat"),
        item("custom_tool_call", name="exec", call_id="final", input="report"),
        execution_output(controller_response(finished=True, terminal=research.terminal_receipt(final)), "final")])
    with pytest.raises(RecordIntegrityError, match="missing native continuation"):
        research.verify_continuation(case["root"], start)


def test_one_response_may_carry_both_receipts_when_a_run_registers_and_finishes_in_one_step(continuation_case: dict) -> None:
    case = continuation_case
    both = controller_response(finished=True, registration=research.registration_receipt(case["item"], True),
                               terminal=research.terminal_receipt(case["final"]))
    suffix = [*case["suffix"][:3], case["suffix"][3], execution_output(both, "advance-first")]
    append_trace(case["trace"], suffix)
    assert verify(case)["continuation_verified"] is True


def test_the_receipts_are_compact_and_the_terminal_one_shows_no_science(continuation_case: dict) -> None:
    case = continuation_case
    terminal = research.terminal_receipt(case["final"])
    assert set(terminal) == {"schema", "record", "research_id", "report_sha256"}
    assert terminal["report_sha256"] == research.sha256_text(canonical_json(case["final"]))
    verdict = case["final"]["decisions"][0]["verdict"]
    assert verdict not in canonical_json(terminal) and "decision" not in canonical_json(terminal)
    for output in (controller_response(registration=research.registration_receipt(case["item"], True)),
                   controller_response(finished=True, terminal=terminal)):
        assert len(canonical_json(output)) < 1024  # an execution output is truncated past a few thousand tokens
    # A different report is a different digest: one changed measurement is enough.
    assert research.terminal_receipt({**case["final"], "spent_api_equivalent_usd": "1"}) != terminal


@pytest.mark.parametrize("later", ["complete", "user_message", "turn_aborted", "error", "partial_json"])
def test_events_after_terminal_receipt_do_not_revoke_continuation(continuation_case: dict, later: str) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    boundary = case["trace"].stat().st_size
    if later == "partial_json":
        with case["trace"].open("ab") as stream:
            stream.write(b'{"unfinished_later_event":')
    elif later == "complete":
        append_trace(case["trace"], [event("thread_goal_updated", threadId=THREAD, goal={
            "threadId": THREAD, "createdAt": 1, "status": "complete", "objective": "Research "+case["spec"].identity})])
    else:
        append_trace(case["trace"], [event(later, turn_id="automatic-turn")])
    result = verify(case)
    assert result["continuation_verified"] is True
    assert result["trace_verified_bytes"] == boundary
