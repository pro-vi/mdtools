"""Synthetic Codex 0.160.0 observation shapes; no Goal or provider is launched."""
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


def goal_message(research_id: str) -> dict:
    return item("message", role="user", content=[{"type": "input_text", "text":
        '<codex_internal_context source="goal">\nContinue working toward the active thread goal.\n'
        '<objective>Research '+research_id+'</objective>\n</codex_internal_context>'}],
        internal_chat_message_metadata_passthrough={"content_item_kinds": ["goal.internal_context"],
            "turn_id": "automatic-turn", "create_time": 3})


def goal_reading(research_id: str) -> dict:
    return {"goal": {"threadId": THREAD, "createdAt": 1, "updatedAt": 2,
        "status": "active", "objective": "Research "+research_id,
        "tokensUsed": 0, "timeUsedSeconds": 0},
        "remainingTokens": None, "completionBudgetReport": None}


def registration_output(iteration_id: str, call_id: str = "register-second") -> dict:
    receipt = {"iteration_id": iteration_id, "number": 2, "created": True, "provider_calls": 0,
               "next_action": "advance with the same supplied grant"}
    return execution_output(receipt, call_id)


def execution_output(receipt: dict, call_id: str) -> dict:
    captured = {"chunk_id": "fixture", "exit_code": 0, "output": canonical_json(receipt)+"\n",
                "wall_time_seconds": 0.1, "original_token_count": 30}
    return item("custom_tool_call_output", call_id=call_id,
                output=[{"type": "input_text", "text": canonical_json(captured)}])


def append_trace(path: Path, rows: list[dict]) -> None:
    with path.open("ab") as stream:
        for row in rows:
            stream.write((canonical_json(row)+"\n").encode())


@pytest.fixture
def first_iteration_case(research_case: dict, tmp_path: Path) -> dict:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    first = candidate(case, "first protected proposal", protected=True)
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": first, "hypothesis": "Exercise a safe precheck checkpoint."}, grant=case["grant"])
    report = research.advance_research(case["root"], grant=case["grant"])
    assert len(report["decisions"]) == 1 and report["started_attempts"] == 0
    trace = tmp_path / "native.jsonl"
    rows = [{"type": "session_meta", "payload": {"id": THREAD}},
        event("task_started", turn_id="first-turn")]
    append_trace(trace, rows)
    return {**case, "trace": trace, "goal_reading": goal_reading(case["spec"].identity)}


@pytest.fixture
def continuation_case(first_iteration_case: dict) -> dict:
    case = first_iteration_case
    trace = case["trace"]
    checkpoint = research.capture_continuation_checkpoint(case["root"], trace, goal_reading=case["goal_reading"])
    second = candidate(case, "second protected proposal", protected=True)
    registered, created = research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": second, "hypothesis": "Exercise the next manager iteration."}, grant=case["grant"])
    assert created is True
    final = research.advance_research(case["root"], grant=case["grant"])
    assert final["state"] == "finished" and final["started_attempts"] == 0
    suffix = [event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="automatic-turn"), goal_message(case["spec"].identity),
        item("custom_tool_call", name="exec", call_id="register-second", input="fixture command"),
        registration_output(registered.identity),
        item("custom_tool_call", name="exec", call_id="replay-second", input="fixture replay"),
        execution_output(final, "replay-second")]
    return {**case, "trace": trace, "checkpoint": checkpoint, "suffix": suffix,
            "second_iteration": registered.identity}


def test_native_continuation_binds_exact_decisions_and_turns(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    verified = research.verify_continuation(case["root"], case["checkpoint"])
    assert verified["continuation_verified"] is True
    assert verified["first_turn_id"] == "first-turn"
    assert verified["continuation_turn_id"] == "automatic-turn"
    assert verified["second_iteration_id"] == case["second_iteration"]
    assert verified["scope"] == "native continuation only; not live readiness"
    assert research.report_research(case["root"])["started_attempts"] == 0


@pytest.mark.parametrize("kinds", HOST_CONTEXT_KINDS)
def test_host_context_preserves_continuation(continuation_case: dict, kinds: list[str]) -> None:
    case = continuation_case
    suffix = case["suffix"]
    rows = [host_context_message(kinds, "first-turn"), suffix[0],
        host_context_message(kinds, "first-turn"), suffix[1], host_context_message(kinds), suffix[2],
        host_context_message(kinds), *suffix[3:5], host_context_message(kinds), *suffix[5:]]
    append_trace(case["trace"], rows)
    verified = research.verify_continuation(case["root"], case["checkpoint"])
    payload = case["trace"].read_bytes()
    assert verified["continuation_verified"] is True
    assert verified["trace_verified_bytes"] == len(payload)
    assert verified["trace_suffix_sha256"] == research.hashlib.sha256(payload[case["checkpoint"]["prefix_bytes"]:]).hexdigest()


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
        research.verify_continuation(case["root"], case["checkpoint"])


@pytest.mark.parametrize("kinds", REJECTED_USER_KINDS)
def test_disallowed_user_kinds_prevent_continuation(continuation_case: dict, kinds: list[str]) -> None:
    case = continuation_case
    append_trace(case["trace"], [*case["suffix"][:3], host_context_message(kinds), *case["suffix"][3:]])
    with pytest.raises(RecordIntegrityError, match="non-Goal user input"):
        research.verify_continuation(case["root"], case["checkpoint"])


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
        research.verify_continuation(case["root"], case["checkpoint"])


@pytest.mark.parametrize("kind", ["thread_goal_updated", "thread_settings_applied"])
@pytest.mark.parametrize("position", [1, 2])
def test_resume_events_prevent_continuation(continuation_case: dict, kind: str, position: int) -> None:
    case = continuation_case
    suffix = deepcopy(case["suffix"])
    suffix.insert(position, event(kind, goal=case["goal_reading"]["goal"]))
    append_trace(case["trace"], suffix)
    with pytest.raises(RecordIntegrityError, match="manual resume"):
        research.verify_continuation(case["root"], case["checkpoint"])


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
        research.verify_continuation(case["root"], case["checkpoint"])


def test_matching_settings_and_goal_events_inside_active_turns_allow_continuation(continuation_case: dict) -> None:
    case = continuation_case
    updates = [event("thread_settings_applied"),
               event("thread_goal_updated", goal=case["goal_reading"]["goal"])]
    append_trace(case["trace"], [*updates, *case["suffix"][:3], *updates, *case["suffix"][3:]])
    assert research.verify_continuation(case["root"], case["checkpoint"])["continuation_verified"]


def test_checkpoint_partial_tail_freezes_only_complete_records(first_iteration_case: dict) -> None:
    case = first_iteration_case
    prefix = case["trace"].read_bytes()
    with case["trace"].open("ab") as stream:
        stream.write(b'{"type":"event_msg","payload":')
    checkpoint = research.capture_continuation_checkpoint(case["root"], case["trace"],
        goal_reading=case["goal_reading"])
    assert checkpoint["prefix_bytes"] == len(prefix)
    assert checkpoint["prefix_sha256"] == research.hashlib.sha256(prefix).hexdigest()


def test_continuation_partial_tail_is_not_a_terminal_receipt(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"][:-1])
    terminal = (canonical_json(case["suffix"][-1])+"\n").encode()
    with case["trace"].open("ab") as stream:
        stream.write(terminal[:-1])
    with pytest.raises(RecordIntegrityError, match="missing native continuation"):
        research.verify_continuation(case["root"], case["checkpoint"])
    with case["trace"].open("ab") as stream:
        stream.write(b"\n")
    assert research.verify_continuation(case["root"], case["checkpoint"])["continuation_verified"]


def test_checkpoint_uses_goal_api_reading_despite_unrelated_historical_goal(first_iteration_case: dict) -> None:
    case = first_iteration_case
    append_trace(case["trace"], [event("thread_goal_updated", threadId=THREAD,
        goal={"threadId": THREAD, "createdAt": 0, "status": "paused", "objective": "Old unrelated work"})])
    checkpoint = research.capture_continuation_checkpoint(case["root"], case["trace"],
        goal_reading=case["goal_reading"])
    assert checkpoint["goal_reading"] == case["goal_reading"]
    assert checkpoint["goal_created_at"] == 1
    assert checkpoint["goal_reading_sha256"] == research.sha256_text(canonical_json(case["goal_reading"]))
    case["goal_reading"]["goal"]["status"] = "paused"
    assert checkpoint["goal_reading"]["goal"]["status"] == "active"


def test_goal_observation_can_be_checked_before_any_research_admission(research_case: dict, tmp_path: Path) -> None:
    case = research_case
    trace = tmp_path / "native.jsonl"
    append_trace(trace, [{"type": "session_meta", "payload": {"id": THREAD}},
        event("task_started", turn_id="preflight-turn")])
    context = research._native_checkpoint_context(trace, trace.stat().st_size,
        case["spec"].identity, goal_reading(case["spec"].identity))
    assert context["first_turn_id"] == "preflight-turn"
    assert not case["root"].exists()


def test_checkpoint_refuses_tampered_goal_api_reading(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    checkpoint = deepcopy(case["checkpoint"])
    checkpoint["goal_reading"]["goal"]["tokensUsed"] = 1
    with pytest.raises(RecordIntegrityError, match="checkpoint metadata"):
        research.verify_continuation(case["root"], checkpoint)


def test_multiline_native_objective_matches_goal_api_reading(continuation_case: dict) -> None:
    case = continuation_case
    suffix = deepcopy(case["suffix"])
    text = suffix[2]["payload"]["content"][0]["text"]
    suffix[2]["payload"]["content"][0]["text"] = text.replace("<objective>", "<objective>\n").replace(
        "</objective>", "\n</objective>")
    append_trace(case["trace"], suffix)
    assert research.verify_continuation(case["root"], case["checkpoint"])["continuation_verified"]


@pytest.mark.parametrize("defect", ["manual_message", "manual_event", "missing_metadata", "quoted_goal",
    "wrong_goal", "changed_goal", "paused_goal", "no_turn_end", "same_turn", "delayed_output",
    "missing_call", "wrong_iteration", "nonzero_exit", "unfinished_output", "malformed_proof",
    "missing_created", "false_created", "numeric_created", "completed_before_report",
    "journal_only", "terminal_before_registration", "stale_goal_turn", "missing_goal_turn",
    "changed_objective_same_research", "missing_objective"])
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
    elif defect in ("missing_created", "false_created", "numeric_created"):
        captured = json.loads(suffix[4]["payload"]["output"][0]["text"])
        receipt = json.loads(captured["output"])
        if defect == "missing_created":
            receipt.pop("created")
        else:
            receipt["created"] = False if defect == "false_created" else 1
        suffix[4] = execution_output(receipt, "register-second")
    elif defect == "completed_before_report":
        suffix.insert(5, event("thread_goal_updated", threadId=THREAD, goal={"threadId": THREAD,
            "createdAt": 1, "status": "complete", "objective": "Research "+case["spec"].identity}))
    elif defect == "journal_only":
        suffix[4] = item("message", role="assistant", content=[{"type": "output_text",
            "text": canonical_json({"iteration_id": case["second_iteration"], "number": 2})}])
    elif defect == "terminal_before_registration":
        suffix[3:] = [*suffix[5:], *suffix[3:5]]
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
        research.verify_continuation(case["root"], case["checkpoint"])
    assert "private_sentinel" not in str(error.value)


def test_checkpoint_refuses_changed_prefix_foreign_run_and_finished_run(continuation_case: dict) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    wrong = dict(case["checkpoint"], research_id="0"*64)
    with pytest.raises(RecordIntegrityError, match="checkpoint"):
        research.verify_continuation(case["root"], wrong)
    with pytest.raises(RecordIntegrityError, match="first completed iteration"):
        research.capture_continuation_checkpoint(case["root"], case["trace"], goal_reading=case["goal_reading"])
    original = case["trace"].read_bytes()
    case["trace"].write_bytes(original.replace(b"first-turn", b"other-turn", 1))
    with pytest.raises(RecordIntegrityError, match="prefix"):
        research.verify_continuation(case["root"], case["checkpoint"])


def test_continuation_cli_is_read_only_and_returns_json(continuation_case: dict, tmp_path: Path) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(canonical_json(case["checkpoint"]))
    process = subprocess.run([sys.executable, "-I", research.__file__, "verify-continuation",
        str(case["root"]), "--checkpoint", str(checkpoint)], capture_output=True, timeout=20)
    assert process.returncode == 0 and not process.stderr
    assert json.loads(process.stdout)["continuation_verified"] is True
    assert not list(case["root"].glob("iterations/*/canary"))


@pytest.mark.parametrize("defect,reason", [
    ("no_goal", "not active"), ("paused_goal", "not active"),
    ("foreign_objective", "not active"), ("foreign_thread", "this thread"),
    ("foreign_api_thread", "this thread"), ("missing_reading", "Goal API reading"),
    ("completed_goal", "not active"), ("missing_creation", "creation"),
    ("closed_turn", "active native turn"), ("duplicate_key", "invalid native trace JSON")])
def test_checkpoint_requires_observed_active_goal(first_iteration_case: dict, defect: str, reason: str) -> None:
    case = first_iteration_case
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
        research.capture_continuation_checkpoint(case["root"], case["trace"], goal_reading=reading)


def test_checkpoint_cli_emits_evidence_without_launching(first_iteration_case: dict) -> None:
    case = first_iteration_case
    reading = case["trace"].with_name("goal-api.json")
    reading.write_text(canonical_json(case["goal_reading"]))
    process = subprocess.run([sys.executable, "-I", research.__file__, "checkpoint",
        str(case["root"]), "--trace", str(case["trace"]), "--goal-reading", str(reading)],
        capture_output=True, timeout=20)
    assert process.returncode == 0 and not process.stderr
    checkpoint = json.loads(process.stdout)
    assert checkpoint["research_id"] == case["spec"].identity
    assert checkpoint["first_turn_id"] == "first-turn"
    assert not list(case["root"].glob("iterations/*/canary"))


@pytest.mark.parametrize("reading", [None, {"goal": None}, {"goal": {"status": "paused",
    "objective": "private_sentinel"}}])
def test_checkpoint_cli_refuses_invalid_api_reading_without_launching(first_iteration_case: dict,
                                                                    reading: object) -> None:
    case = first_iteration_case
    path = case["trace"].with_name("goal-api.json")
    path.write_text(canonical_json(reading))
    result = subprocess.run([sys.executable, "-I", research.__file__, "checkpoint",
        str(case["root"]), "--trace", str(case["trace"]), "--goal-reading", str(path)],
        capture_output=True, timeout=20)
    assert result.returncode == 2 and not result.stderr
    assert json.loads(result.stdout)["state"] == "invalid"
    assert b"private_sentinel" not in result.stdout
    assert not list(case["root"].glob("iterations/*/canary"))


def test_decoder_consumes_captured_native_execution_envelope() -> None:
    fixture = Path(__file__).parent / "fixtures/native-continuation-exec.json"
    record = json.loads(fixture.read_bytes())
    receipts = list(research._native_execution_receipts(record["payload"]))
    assert receipts == [{"iteration_id": "a1"*32, "number": 2, "provider_calls": 0,
                         "next_action": "advance with the same supplied grant"}]
    changed = deepcopy(record["payload"])
    captured = json.loads(changed["output"][0]["text"])
    captured["exit_code"] = 1
    changed["output"][0]["text"] = canonical_json(captured)
    assert not list(research._native_execution_receipts(changed))


@pytest.mark.parametrize("field,value", [("thread_id", "different-thread"),
    ("goal_created_at", 2), ("goal_objective_sha256", "0"*64)])
def test_checkpoint_metadata_must_replay_from_native_prefix(continuation_case: dict, field: str, value: object) -> None:
    case = continuation_case
    append_trace(case["trace"], case["suffix"])
    with pytest.raises(RecordIntegrityError, match="checkpoint metadata"):
        research.verify_continuation(case["root"], dict(case["checkpoint"], **{field: value}))


def test_idempotent_registration_cannot_prove_automatic_creation(first_iteration_case: dict, tmp_path: Path) -> None:
    case = first_iteration_case
    checkpoint = research.capture_continuation_checkpoint(case["root"], case["trace"], goal_reading=case["goal_reading"])
    second = candidate(case, "second proposal created before automatic turn", protected=True)
    proposal = tmp_path / "proposal.json"
    grant = tmp_path / "grant.json"
    proposal.write_text(canonical_json({"baseline": case["spec"].initial_baseline,
        "candidate": second, "hypothesis": "Repeat registration must not count as new work."}))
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
    final = research.advance_research(case["root"], grant=case["grant"])
    append_trace(case["trace"], [item("custom_tool_call", name="exec", call_id="before-goal", input="register"),
        execution_output(before_goal, "before-goal"), event("task_complete", turn_id="first-turn"),
        event("task_started", turn_id="automatic-turn"), goal_message(case["spec"].identity),
        item("custom_tool_call", name="exec", call_id="repeat", input="register"),
        execution_output(after_goal, "repeat"),
        item("custom_tool_call", name="exec", call_id="final", input="report"), execution_output(final, "final")])
    with pytest.raises(RecordIntegrityError, match="missing native continuation"):
        research.verify_continuation(case["root"], checkpoint)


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
    result = research.verify_continuation(case["root"], case["checkpoint"])
    assert result["continuation_verified"] is True
    assert result["trace_verified_bytes"] == boundary
