"""H prompt-neutrality intent, narrowed to public/synthetic answer packaging."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from bench import harness, neutral_scorer as scorer
from bench.test_harness_json import public_task
from bench.test_harness_run_artifacts import python_command, synthetic_task
from bench.test_neutral_scorer import family_cases, policy
from bench.command_policy import resolve_toolkit, stage_condition


def test_expected_answers_never_enter_worker_inputs(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    task = replace(task, description="Submit the computed answer.", expected_artifact="json_envelope", scorer=policy("structural", json_canonical=True))
    (expected / "answer.md").write_bytes(b'{"private-synthetic-canary":1}')
    prompt = harness.build_prompt(task)
    assert "private-synthetic-canary" not in prompt
    assert str(expected) not in prompt
    script = "from pathlib import Path; import sys; p=sys.stdin.read(); assert 'private-synthetic-canary' not in p; assert sorted(str(x) for x in Path('.').rglob('*')) == ['input.md']; sys.stdout.write('{\"private-synthetic-canary\":1}')"
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
        command=python_command(script), results_dir=root / "receipt")
    assert result.grade.kind == "pass"


@pytest.mark.parametrize("task_id", ["T1", "T2", "T10", "T21"])
def test_public_prompts_keep_description_and_condition_neutral_contract(task_id: str) -> None:
    task = public_task(task_id)
    prompt = harness.build_prompt(task)
    assert task.description in prompt
    assert task.expected_output not in prompt
    assert all(name not in prompt for name in ("legacy", "current-compact", "no-md", "md outline", "md frontmatter"))
    assert scorer.answer_instructions(task.scorer, artifact=task.expected_artifact) in prompt
    if task_id == "T21":
        assert "format" in prompt


def test_core_inputs_unchanged_and_only_audited_contracts_amended() -> None:
    import json
    import subprocess
    repo = Path(__file__).resolve().parent.parent
    # Only declared output conventions may differ from the archived corpus;
    # input documents, task inventory and unrelated requirements remain pinned.
    subprocess.run(["git", "diff", "--exit-code", "c933520", "--", "bench/tasks", "bench/inputs", "bench/expected",
        ":(exclude)bench/tasks/tasks.json", ":(exclude)bench/expected/t2_inserted.md",
        ":(exclude)bench/expected/t7_checkbox_toggled.md", ":(exclude)bench/expected/t8_phase_inserted.md",
        ":(exclude)bench/expected/t9_pending.json"], cwd=repo, check=True, capture_output=True)
    original = json.loads(subprocess.run(["git", "show", "c933520:bench/tasks/tasks.json"],
        cwd=repo, check=True, capture_output=True).stdout)
    current = json.loads((repo / "bench/tasks/tasks.json").read_bytes())
    assert [row["id"] for row in current] == [row["id"] for row in original]
    for before, after in zip(original, current):
        expected = dict(before)
        if before["id"] in ("T9", "T22"):
            expected["description"] = after["description"]
        elif before["id"] == "T24":
            expected["scorer"] = {**before["scorer"], "kind": "structural",
                "normalize_line_endings": False, "ignore_trailing_whitespace": False,
                "compare_frontmatter_json": True}
        assert after == expected


def test_all_conditions_receive_same_answer_contract(cli_pins: dict, tmp_path: Path) -> None:
    stub = stage_condition(None, tmp_path.resolve() / "stub", toolkit=resolve_toolkit())
    for family, case in family_cases().items():
        task = harness.BenchTask("synthetic", "Compute the requested result.", ["input.md"], "expected", family, "synthetic", case["policy"], expected_stdout="text\n" if family == "stdout_and_file" else None)
        prompts = [harness.build_prompt(task, condition=condition) for condition in (stub, *cli_pins.values())]
        contracts = [prompt.split("\nTOOLS:\n")[0] for prompt in prompts]
        assert len(set(contracts)) == 1
        assert contracts[0] == harness.build_prompt(task)
        assert scorer.grade_submission(**case).kind == "pass"


def test_discovery_guidance_preserves_contract_and_avoids_eager_help(cli_pins: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    calls = []
    original = command_policy.inspect_candidate
    def observe(sandbox, argv, *args, **kwargs):
        calls.append(argv)
        return original(sandbox, argv, *args, **kwargs)
    monkeypatch.setattr(command_policy, "inspect_candidate", observe)
    task = public_task("T1")
    for pin in cli_pins.values():
        calls.clear()
        prompt = harness.build_prompt(task, condition=pin, guidance=command_policy.ToolGuidance.DISCOVERY)
        assert prompt.split("\nTOOLS:\n")[0] == harness.build_prompt(task)
        assert "md --help" in prompt and "md <command> --help" in prompt
        assert "Use raw JSON or one complete ```json fence; no prose." in prompt and "$TMPDIR" in prompt
        assert calls and all("--help" not in argv for argv in calls)
        assert len(prompt) < len(harness.build_prompt(task, condition=pin))
        assert any("--help" in argv for argv in calls)
    stub = stage_condition(None, tmp_path / "stub", toolkit=resolve_toolkit())
    assert harness.build_prompt(task, condition=stub, guidance=command_policy.ToolGuidance.DISCOVERY) == harness.build_prompt(task, condition=stub)


def test_historical_help_and_discovery_references_are_unchanged(cli_pins: dict) -> None:
    from bench.command_policy import ToolGuidance, tool_reference
    from bench.manifest import sha256_text
    expected = {
        ("legacy", "full_help"): "3d0b1d3ef29d522b4860ea76bac60785a2b45caa2bd99e42de10ad7e853a587d",
        ("current-compact", "full_help"): "1a47d27724dfeecb5ef37773dd36a3e7cf767491b5a9a907bb9ae8c43651ac55",
        ("legacy", "discovery"): "c203187983f450672c8ba8bfae91f11936478e1d53629935718bef800c5f0678",
        ("current-compact", "discovery"): "c203187983f450672c8ba8bfae91f11936478e1d53629935718bef800c5f0678",
    }
    for pin in cli_pins.values():
        for mode in (ToolGuidance.FULL_HELP, ToolGuidance.DISCOVERY):
            assert sha256_text(tool_reference(pin, guidance=mode)) == expected[pin.condition.value, mode.value]


def test_unknown_guidance_is_rejected_before_execution(tmp_path: Path) -> None:
    task, fixtures, expected = synthetic_task(tmp_path.resolve())
    with pytest.raises(ValueError):
        harness.prepare_agent(task, fixture_root=fixtures, expected_root=expected,
            command=python_command("raise SystemExit(99)"), results_dir=tmp_path / "receipt", guidance="unknown")
    assert not (tmp_path / "receipt").exists()


def test_reference_and_guided_profiles_have_distinct_rules_and_same_task_contract(cli_pins: dict,
        candidate_pin, tmp_path: Path) -> None:
    from bench.command_policy import ToolGuidance, tool_reference
    task = public_task("T10")
    for pin in (*cli_pins.values(), candidate_pin):
        options = {"condition": pin, "compact_source_commit": pin.source_commit}
        free = harness.build_prompt(task, guidance=ToolGuidance.REFERENCE, **options)
        guided = harness.build_prompt(task, guidance=ToolGuidance.GUIDED, **options)
        assert free.split("\nTOOLS:\n")[0] == guided.split("\nTOOLS:\n")[0] == harness.build_prompt(task)
        assert "Choose the best tool for each step" in free
        assert "Guided md exercise" not in free
        assert "Guided md exercise" in guided
        assert "perform requested Markdown edits through md" in guided
        assert "CLI condition:" not in free and "CLI condition:" not in guided
        assert [line for line in free.splitlines() if not line.startswith("Choose the best tool")] == [
            line for line in guided.splitlines() if not line.startswith("Guided md exercise")]
        assert "Remove collation overrides" not in free.split("\nTOOLS:\n")[1]
        for mode in (ToolGuidance.REFERENCE, ToolGuidance.GUIDED):
            reference = tool_reference(pin, guidance=mode, compact_source_commit=pin.source_commit)
            assert "md <command> --help" in reference
            assert "Document edits need --in-place" in reference
            if pin is candidate_pin:
                assert "--save-snapshot" in reference and "set-task-status" in reference
                assert "md patch <FILE> set-task-status" in reference
                assert "--target <PATH>" in reference
    stub = stage_condition(None, tmp_path.resolve() / "stub", toolkit=resolve_toolkit())
    no_md = []
    for mode in (ToolGuidance.REFERENCE, ToolGuidance.GUIDED):
        prompt = harness.build_prompt(task, condition=stub, guidance=mode)
        no_md.append(prompt)
        assert "starting working directory" in prompt
        assert "When OUTPUT requests JSON" in prompt
        assert "Guided md exercise" not in prompt and "Document edits need --in-place" not in prompt
        assert prompt.split("\nTOOLS:\n")[0] == harness.build_prompt(task)
    assert no_md[0] == no_md[1]


def test_new_profiles_share_workspace_and_answer_reminders_across_conditions(cli_pins: dict, tmp_path: Path) -> None:
    from bench.command_policy import ToolGuidance, tool_reference
    stub = stage_condition(None, tmp_path.resolve() / "stub", toolkit=resolve_toolkit())
    for mode in (ToolGuidance.REFERENCE, ToolGuidance.GUIDED):
        reminders = []
        for pin in (stub, *cli_pins.values()):
            reference = tool_reference(pin, guidance=mode)
            assert "starting working directory" in reference and "When OUTPUT requests JSON" in reference
            reminders.append(reference.split("Workspace: ")[1])
        assert len(set(reminders)) == 1


def test_concise_reference_refuses_missing_command_synopsis(cli_pins: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    original = command_policy.inspect_candidate
    def missing_usage(sandbox, argv, *args, **kwargs):
        if argv[-1] == "--help":
            return b"Unexpected help format\n"
        return original(sandbox, argv, *args, **kwargs)
    monkeypatch.setattr(command_policy, "inspect_candidate", missing_usage)
    with pytest.raises(ValueError, match="command synopsis"):
        command_policy.tool_reference(next(iter(cli_pins.values())), guidance=command_policy.ToolGuidance.REFERENCE)


def test_concise_reference_refuses_missing_action_synopsis(candidate_pin, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    original = command_policy.inspect_candidate
    def missing_usage(sandbox, argv, *args, **kwargs):
        if argv[1:3] == ["patch", "REFERENCE.md"]:
            return b"Unexpected action help\n"
        return original(sandbox, argv, *args, **kwargs)
    monkeypatch.setattr(command_policy, "inspect_candidate", missing_usage)
    with pytest.raises(ValueError, match="patch-action synopsis"):
        command_policy.tool_reference(candidate_pin, guidance=command_policy.ToolGuidance.REFERENCE,
            compact_source_commit=candidate_pin.source_commit)


@pytest.mark.parametrize("guidance", ["reference", "guided"])
def test_new_guidance_changes_only_the_prompt_identity(cli_pins: dict, tmp_path: Path, guidance: str) -> None:
    from bench.command_policy import ToolGuidance
    task, fixtures, expected = synthetic_task(tmp_path.resolve())
    pin = next(iter(cli_pins.values()))
    arguments = dict(fixture_root=fixtures, expected_root=expected,
        command=python_command("raise SystemExit(99)"), condition=pin, results_dir=tmp_path / "receipt")
    old = harness.prepare_agent(task, guidance=ToolGuidance.DISCOVERY, **arguments).spec
    new = harness.prepare_agent(task, guidance=ToolGuidance(guidance), **arguments).spec
    assert old.prompt_sha256 != new.prompt_sha256
    assert replace(old, prompt_sha256=new.prompt_sha256).identity == new.identity


def test_guidance_is_bound_by_prompt_identity(cli_pins: dict, tmp_path: Path) -> None:
    from bench.command_policy import ToolGuidance
    from bench.trial_records import RecordIntegrityError

    task, fixtures, expected = synthetic_task(tmp_path.resolve())
    stub = stage_condition(None, tmp_path / "stub", toolkit=resolve_toolkit())
    conditions = {pin.condition.value: pin for pin in (stub, *cli_pins.values())}
    arguments = dict(fixture_root=fixtures, expected_root=expected,
        command=python_command("raise SystemExit(99)"), conditions=conditions,
        results_dir=tmp_path / "campaign")
    control = harness.freeze_campaign([task], repetitions=1, **arguments)
    treatment = harness.freeze_campaign([task], repetitions=1,
        guidance=ToolGuidance.DISCOVERY, **arguments)
    assert control.identity != treatment.identity
    for name, member in control.members.items():
        other = treatment.members[name]
        if name.endswith("no-md"):
            assert member.identity == other.identity
        else:
            assert member.prompt_sha256 != other.prompt_sha256
            assert replace(member, prompt_sha256=other.prompt_sha256).identity == other.identity
    with pytest.raises(RecordIntegrityError, match="changed experiment content"):
        harness.run_campaign(treatment, [task], **arguments)
    assert not tuple((tmp_path / "campaign" / "attempts").iterdir())
    summary = harness.run_campaign(treatment, [task], stop_after=0,
        guidance=ToolGuidance.DISCOVERY, **arguments)
    assert summary["admission_hold"] == "operator_stop"
