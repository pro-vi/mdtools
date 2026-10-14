"""P policy recovery narrowed to pinned producers and offline CLI recipes."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from bench.command_policy import (CliCondition, ORDINARY_TOOLS,
    UNAVAILABLE_MD, classify_md_argv, decode_schema,
    resolve_toolkit, stage_condition, tool_reference, verify_condition)
from bench.harness import ReadRequest, exercise_cli_examples, replay_read_pair


def test_inspection_accepts_exact_bound_on_both_streams() -> None:
    from bench import command_policy
    limit = 1024 * 1024
    source = "import os\nfor _ in range(16):\n os.write(1,b'a'*65536); os.write(2,b'b'*65536)"
    captured = command_policy.inspect_producer([sys.executable, "-c", source])
    assert captured == b"a" * limit


@pytest.mark.parametrize("stream", [1, 2])
def test_inspection_rejects_either_overflow(stream: int) -> None:
    from bench import command_policy
    with pytest.raises(ValueError, match="inspection .* exceeds"):
        command_policy.inspect_producer([sys.executable, "-c", f"import os,time; os.write({stream}, b'x'*258); time.sleep(30)"],
                                        output_limit=257, timeout_seconds=0.25)


@pytest.mark.parametrize("close_pipes", [False, True])
def test_inspection_deadline_stops_and_reaps_process(close_pipes: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    observed = []
    spawn = subprocess.Popen
    def capture(*args, **kwargs):
        process = spawn(*args, **kwargs)
        observed.append(process)
        return process
    monkeypatch.setattr(command_policy.subprocess, "Popen", capture)
    source = "import os,time; " + ("os.close(1); os.close(2); " if close_pipes else "") + "time.sleep(30)"
    with pytest.raises(ValueError, match="inspection deadline"):
        command_policy.inspect_producer([sys.executable, "-c", source], timeout_seconds=0.1)
    assert len(observed) >= 1 and observed[0].poll() is not None
    with pytest.raises(ChildProcessError):
        os.waitpid(observed[0].pid, os.WNOHANG)


def test_inspection_nonzero_exit_does_not_echo_output() -> None:
    from bench import command_policy
    with pytest.raises(ValueError, match="inspection exited 7") as caught:
        command_policy.inspect_producer([sys.executable, "-c", "import sys; print('private-output'); sys.exit(7)"])
    assert "private-output" not in str(caught.value)


@pytest.mark.parametrize("deadline", [0, -1, True, float("inf"), float("nan")])
def test_inspection_invalid_deadline_refuses_before_spawn(deadline: float, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    def forbidden(*args, **kwargs):
        pytest.fail("invalid inspection attempted to spawn")
    monkeypatch.setattr(command_policy.subprocess, "Popen", forbidden)
    with pytest.raises(ValueError, match="inspection deadline"):
        command_policy.inspect_producer([sys.executable, "-c", "pass"], timeout_seconds=deadline)


def test_inspection_interrupt_stops_owned_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    import selectors
    observed = []
    spawn = subprocess.Popen
    def capture(*args, **kwargs):
        process = spawn(*args, **kwargs)
        observed.append(process)
        return process
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(command_policy.subprocess, "Popen", capture)
    monkeypatch.setattr(selectors.DefaultSelector, "select", interrupt)
    with pytest.raises(KeyboardInterrupt):
        command_policy.inspect_producer([sys.executable, "-c", "import time; time.sleep(30)"])
    assert observed and observed[0].poll() is not None


def test_inspection_clears_inherited_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    monkeypatch.setenv("MDTOOLS_INSPECTION_TEST_VALUE", "not-for-the-child")
    assert command_policy.inspect_producer([sys.executable, "-c",
        "import os; print(os.environ.get('MDTOOLS_INSPECTION_TEST_VALUE', 'absent'))"]) == b"absent\n"


def test_development_roles_require_source_bindings_at_every_boundary(development_pins: dict, tmp_path: Path) -> None:
    from bench.command_policy import ToolGuidance, prepare_native_boundary
    sources = {role: pin.source_commit for role, pin in development_pins.items()}
    pin = development_pins["baseline"]
    for call in (lambda: verify_condition(pin),
                 lambda: stage_condition(pin, tmp_path / "unbound", toolkit=resolve_toolkit()),
                 lambda: tool_reference(pin, guidance=ToolGuidance.REFERENCE)):
        with pytest.raises(ValueError, match="development"):
            call()
    assert verify_condition(pin, producer_commits=sources)
    reference = tool_reference(pin, guidance=ToolGuidance.REFERENCE, producer_commits=sources)
    assert json.loads(Path(pin.schema_path).read_bytes())["agent_reference"] in reference
    assert "baseline" not in reference and "candidate" not in reference
    staged = stage_condition(pin, tmp_path / "bound", toolkit=resolve_toolkit(), producer_commits=sources)
    assert staged.content_identity == pin.content_identity
    assert verify_condition(staged, producer_commits=sources)
    for changes in ({"baseline": sources["candidate"], "candidate": sources["baseline"]}, {}):
        with pytest.raises(ValueError):
            verify_condition(pin, producer_commits=changes)
    with pytest.raises(ValueError, match="compact override"):
        verify_condition(pin, producer_commits=sources, compact_source_commit=pin.source_commit)
    if sys.platform == "darwin":
        workspace = tmp_path / "native-development"
        workspace.mkdir(mode=0o700)
        for name in ("fixtures", "scratch"):
            (workspace / name).mkdir(mode=0o700)
        prepare_native_boundary(workspace, pin, toolkit=resolve_toolkit(), producer_commits=sources).verify()


@pytest.mark.parametrize("field,expected", [("source_commit", "build source commit"), ("package_version", "pinned package version")])
def test_development_build_has_no_historical_receipt_fallback(development_pins: dict, tmp_path: Path,
                                                           field: str, expected: str) -> None:
    from bench.manifest import canonical_json, sha256_text
    import shutil
    pin = development_pins["baseline"]
    sources = {role: value.source_commit for role, value in development_pins.items()}
    schema = Path(pin.schema_path)
    build = json.loads(schema.with_name("build.json").read_bytes())
    build.pop(field)
    (tmp_path / "build.json").write_text(canonical_json(build))
    shutil.copyfile(schema, tmp_path / "schema.json")
    forged = replace(pin, schema_path=str(tmp_path / "schema.json"), build_sha256=sha256_text(canonical_json(build)))
    with pytest.raises(ValueError, match=expected):
        verify_condition(forged, producer_commits=sources)


def test_redesigned_pin_and_producer_reference_are_explicit(redesigned_pin, original_pin, candidate_pin) -> None:
    import hashlib
    from bench.command_policy import ToolGuidance, SOURCE_PINS
    pin = redesigned_pin
    assert pin.source_commit == SOURCE_PINS[CliCondition.REDESIGNED]
    commands = verify_condition(pin)
    assert {"tasks", "links", "frontmatter", "outline", "tables", "patch"} <= {row.name for row in commands}
    producer = json.loads(Path(pin.schema_path).read_bytes())
    reference = tool_reference(pin, guidance=ToolGuidance.REFERENCE)
    assert producer["agent_reference"] in reference and "--save-snapshot" not in reference
    for previous in (original_pin, candidate_pin):
        with pytest.raises(ValueError, match="source pin mismatch"):
            verify_condition(replace(previous, condition=CliCondition.REDESIGNED))
    original = tool_reference(original_pin, guidance=ToolGuidance.REFERENCE)
    assert hashlib.sha256(original.encode()).hexdigest() == "76282bb53a7666b30401755e9dbd2ef70f63331766854750fbf36c3bb6d21642"


def test_invalid_producer_reference_cannot_fall_back_to_other_instructions(redesigned_pin, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    monkeypatch.setattr(command_policy, "verify_condition", lambda *args, **kwargs: ())
    for invalid in (None, "", [], {}):
        path = tmp_path / "schema.json"
        path.write_text(json.dumps({"agent_reference": invalid}))
        with pytest.raises(ValueError, match="agent_reference"):
            tool_reference(replace(redesigned_pin, schema_path=str(path)), guidance=command_policy.ToolGuidance.REFERENCE)


def test_keyword_pin_guidance_and_strict_syntax(keyword_pin, redesigned_pin, tmp_path: Path) -> None:
    import hashlib
    from bench.command_policy import ToolGuidance, SOURCE_PINS
    pin = keyword_pin
    assert pin.source_commit == SOURCE_PINS[CliCondition.KEYWORD]
    for guidance in ToolGuidance:
        reference = tool_reference(pin, guidance=guidance)
        assert "--" not in reference
        assert "md help" in reference
    reference = tool_reference(redesigned_pin, guidance=ToolGuidance.REFERENCE)
    assert hashlib.sha256(reference.encode()).hexdigest() == "9cf44e8d00a28744ebe719f9b1f593ac0898bfcf08bc11fcfeff97844f104dfd"
    with pytest.raises(ValueError, match="source pin mismatch"):
        verify_condition(replace(redesigned_pin, condition=CliCondition.KEYWORD))
    document = tmp_path / "doc.md"
    document.write_text("# Work\n\n- [ ] ship\n")
    valid = subprocess.run([pin.executable, "tasks", str(document), "status", "pending"], capture_output=True)
    assert valid.returncode == 0 and json.loads(valid.stdout)[0]["text"] == "ship"
    for args in (["--help"], ["--version"], ["--json", "schema"],
            ["tasks", str(document), "--help"], ["tasks", str(document), "--status", "pending"],
            ["patch", str(document), "set-task-status"], ["patch", str(document), "--in-place"]):
        rejected = subprocess.run([pin.executable, *args], capture_output=True)
        assert rejected.returncode == 2 and b"md help" in rejected.stderr
    before = document.read_bytes()
    assert before == b"# Work\n\n- [ ] ship\n"


def test_flag_guidance_changes_only_reference_option_spellings(flag_pins) -> None:
    from bench.command_policy import ToolGuidance, flag_reference
    long, short = flag_pins["long-flags"], flag_pins["short-flags"]
    assert long.executable == short.executable and long.binary_sha256 == short.binary_sha256
    assert replace(short, condition=long.condition).content_identity == long.content_identity
    schema = json.loads(Path(long.schema_path).read_bytes())
    aliases = schema["cli_option_aliases"]
    first = tool_reference(long, guidance=ToolGuidance.REFERENCE)
    second = tool_reference(short, guidance=ToolGuidance.REFERENCE)
    assert first != second
    assert flag_reference(second, aliases, CliCondition.LONG_FLAGS) == first
    assert "--status pending" in first and "-s pending" in second
    assert "--in-place" in first and " -i" in second
    assert "set-task-status" in first and "set-task-status" in second
    assert "replace-table-row" not in first and "replace-table-row" not in second
    for pin in (long, short):
        for guidance in (ToolGuidance.FULL_HELP, ToolGuidance.DISCOVERY, ToolGuidance.GUIDED):
            with pytest.raises(ValueError, match="reference guidance"):
                tool_reference(pin, guidance=guidance)
    for invalid in (None, {}, {"--status": "-ss"}, {"--status": "-s", "--section": "-s"}, {"--status": "-s"}):
        with pytest.raises(ValueError):
            flag_reference(schema["agent_reference"], invalid, CliCondition.LONG_FLAGS)


def test_original_condition_pin(original_pin, tmp_path: Path) -> None:
    from bench.command_policy import ToolGuidance
    from bench.trial_records import AttemptKey
    pin = original_pin
    assert pin.source_commit == "0a02ee23fa61ae503b5d858e7440f6c22bb7a196"
    assert pin.schema_sha256 is None and pin.schema_path is None
    assert pin.help_sha256 and pin.help_path
    commands = verify_condition(pin)
    assert len(commands) == 18
    assert {item.name for item in commands if item.kind == "mutation"} == {
        "replace-section", "delete-section", "replace-block", "insert-block",
        "delete-block", "set", "set-task", "move-section"}
    staged = stage_condition(pin, tmp_path / "bin", toolkit=resolve_toolkit())
    assert staged.content_identity == pin.content_identity
    assert verify_condition(staged) == commands
    assert AttemptKey("0" * 64, "synthetic", "original-md", 0, 0).condition == "original-md"
    reference = tool_reference(staged, guidance=ToolGuidance.REFERENCE)
    assert "md outline" in reference and "md set-task" in reference
    assert "md schema" not in reference
    examples = exercise_cli_examples(pin, output=tmp_path / "examples")
    assert examples["committed_mutations"] == 0


def test_original_inspection_does_not_call_schema_or_version(original_pin, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    calls = []
    run = command_policy.inspect_candidate
    def observe(sandbox, argv, *args, **kwargs):
        calls.append(argv)
        return run(sandbox, argv, *args, **kwargs)
    monkeypatch.setattr(command_policy, "inspect_candidate", observe)
    assert verify_condition(original_pin)
    assert calls and all(argv[-1] == "--help" for argv in calls)
    assert not any("schema" in argv or "--version" in argv for argv in calls)


@pytest.mark.parametrize("field", ["binary_sha256", "source_sha256", "build_sha256", "help_sha256"])
def test_original_pin_rejects_changed_evidence(original_pin, field: str) -> None:
    with pytest.raises(ValueError):
        verify_condition(replace(original_pin, **{field: "0" * 64}))


def test_original_producer_cannot_be_relabelled_or_lose_help(original_pin) -> None:
    with pytest.raises(ValueError, match="source pin mismatch"):
        verify_condition(replace(original_pin, condition=CliCondition.LEGACY))
    with pytest.raises(ValueError, match="help evidence"):
        verify_condition(replace(original_pin, help_sha256=None, help_path=None))


def test_original_rejects_rehashed_but_false_help(original_pin, tmp_path: Path) -> None:
    from bench.manifest import canonical_json, sha256_text
    import shutil
    evidence = json.loads(Path(original_pin.help_path).read_bytes())
    evidence["commands"]["outline"] += "\nInvented capability.\n"
    payload = canonical_json(evidence)
    (tmp_path / "help.json").write_text(payload)
    shutil.copyfile(Path(original_pin.help_path).with_name("build.json"), tmp_path / "build.json")
    forged = replace(original_pin, help_path=str(tmp_path / "help.json"), help_sha256=sha256_text(payload))
    with pytest.raises(ValueError, match="runtime original help mismatch"):
        verify_condition(forged)


def test_original_requires_explicit_build_source(original_pin, tmp_path: Path) -> None:
    from bench.manifest import canonical_json, sha256_text
    import shutil
    build = json.loads(Path(original_pin.help_path).with_name("build.json").read_bytes())
    build.pop("source_commit")
    (tmp_path / "build.json").write_text(canonical_json(build))
    shutil.copyfile(original_pin.help_path, tmp_path / "help.json")
    forged = replace(original_pin, help_path=str(tmp_path / "help.json"), build_sha256=sha256_text(canonical_json(build)))
    with pytest.raises(ValueError, match="original build receipt"):
        verify_condition(forged)


def test_schema_backed_pin_identity_is_unchanged(cli_pins: dict) -> None:
    from bench.manifest import canonical_json, sha256_text
    from bench.trial_records import record_dict
    for pin in cli_pins.values():
        old = json.loads(Path(pin.schema_path).with_name("pin.json").read_bytes())
        assert record_dict(pin) == old
        old.pop("executable")
        old.pop("schema_path")
        assert pin.content_identity == sha256_text(canonical_json(old))


def test_explicit_source_selection_cannot_relabel_an_old_build(cli_pins, tmp_path: Path) -> None:
    pin = cli_pins[CliCondition.CURRENT_COMPACT]
    expected = pin.source_commit
    assert verify_condition(pin, compact_source_commit=expected) == verify_condition(pin)
    assert tool_reference(pin, compact_source_commit=expected) == tool_reference(pin)
    staged = stage_condition(pin, tmp_path / "explicit", toolkit=resolve_toolkit(), compact_source_commit=expected)
    assert staged.content_identity == pin.content_identity
    foreign = "0" * 40
    with pytest.raises(ValueError, match="source pin mismatch"):
        verify_condition(pin, compact_source_commit=foreign)
    with pytest.raises(ValueError, match="build source commit mismatch"):
        verify_condition(replace(pin, source_commit=foreign), compact_source_commit=foreign)


def test_candidate_requires_explicit_selection_at_every_cli_boundary(candidate_pin, tmp_path: Path) -> None:
    pin = candidate_pin
    with pytest.raises(ValueError, match="source pin mismatch"):
        verify_condition(pin)
    with pytest.raises(ValueError, match="source pin mismatch"):
        stage_condition(pin, tmp_path / "unselected", toolkit=resolve_toolkit())
    assert not (tmp_path / "unselected").exists()
    selected = pin.source_commit
    assert verify_condition(pin, compact_source_commit=selected)
    request = ReadRequest(b"# Heading\n\nbody\n", ('read', 'document with "quotes".md', '--address', '{"kind":"document"}'))
    replay = replay_read_pair(pin, request, request, output=tmp_path / "replay", compact_source_commit=selected)
    assert replay["category"] == "successful_read"
    for field in ("binary_sha256", "schema_sha256", "source_sha256", "build_sha256"):
        with pytest.raises(ValueError):
            verify_condition(replace(pin, **{field: "0" * 64}), compact_source_commit=selected)


def test_staging_rechecks_the_copied_binary(candidate_pin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import command_policy
    copy = command_policy.shutil.copyfile
    def changed_copy(source, destination):
        result = copy(source, destination)
        Path(destination).write_bytes(b"different bytes after verification")
        return result
    monkeypatch.setattr(command_policy.shutil, "copyfile", changed_copy)
    with pytest.raises(ValueError, match="staged condition binary digest mismatch"):
        stage_condition(candidate_pin, tmp_path / "bin", toolkit=resolve_toolkit(),
                        compact_source_commit=candidate_pin.source_commit)


def test_toolkit_is_complete_and_resolved(tmp_path: Path) -> None:
    toolkit = resolve_toolkit()
    assert set(toolkit) == set((*ORDINARY_TOOLS, "bash", "sh"))
    assert all(str(Path(path).resolve()) == path for path in toolkit.values())
    pin = stage_condition(None, tmp_path.resolve() / "bin", toolkit=toolkit)
    assert Path(pin.executable).read_bytes() == UNAVAILABLE_MD
    assert verify_condition(pin) == ()
    result = subprocess.run([pin.executable, "read", "missing.md"], capture_output=True)
    assert result.returncode == 1 and b"unavailable" in result.stderr
    assert b"permission_denied" not in result.stderr
    scratch = tmp_path.resolve() / "scratch"
    scratch.mkdir()
    result = subprocess.run([toolkit["mktemp"], str(scratch / "example.XXXXXX")], env={"TMPDIR": str(scratch)}, capture_output=True, check=True)
    assert Path(result.stdout.decode().strip()).parent == scratch
    with pytest.raises(ValueError, match="toolkit names"):
        stage_condition(None, tmp_path / "other", toolkit={"cat": toolkit["cat"]})


@pytest.mark.parametrize("condition", [CliCondition.LEGACY, CliCondition.CURRENT_COMPACT])
def test_producer_identity_and_relocation(cli_pins: dict, condition: CliCondition, tmp_path: Path) -> None:
    pin = cli_pins[condition]
    commands = verify_condition(pin)
    assert commands and len({item.name for item in commands}) == len(commands)
    relocated = stage_condition(pin, tmp_path.resolve() / "bin", toolkit=resolve_toolkit())
    assert relocated.content_identity == pin.content_identity
    assert verify_condition(relocated) == commands
    reference = tool_reference(pin)
    assert all(f"md {item.name}" in reference for item in commands)
    assert all(name in reference for name in ORDINARY_TOOLS)
    assert classify_md_argv([pin.executable, "--json", commands[0].name], commands) == commands[0].kind
    assert classify_md_argv([pin.executable, "unknown"], commands) is None
    with pytest.raises(ValueError, match="binary digest"):
        verify_condition(replace(pin, binary_sha256="0" * 64))
    with pytest.raises(ValueError, match="schema digest"):
        verify_condition(replace(pin, schema_sha256="0" * 64))
    with pytest.raises(ValueError, match="source/build digest"):
        verify_condition(replace(pin, source_sha256="0" * 64))
    raw = json.loads(Path(pin.schema_path).read_bytes())
    raw["commands"] = []
    with pytest.raises(ValueError, match="no commands"):
        decode_schema(json.dumps(raw).encode(), condition)
    raw = json.loads(Path(pin.schema_path).read_bytes())
    raw["commands"].append(raw["commands"][0])
    with pytest.raises(ValueError, match="duplicate"):
        decode_schema(json.dumps(raw).encode(), condition)


def test_all_documented_examples(cli_pins: dict, tmp_path: Path) -> None:
    for condition, pin in cli_pins.items():
        record = exercise_cli_examples(pin, output=tmp_path.resolve() / condition.value)
        assert record["committed_mutations"] == int(condition == CliCondition.CURRENT_COMPACT)
    stub = stage_condition(None, tmp_path.resolve() / "stub-bin", toolkit=resolve_toolkit())
    assert exercise_cli_examples(stub, output=tmp_path.resolve() / "no-md")["committed_mutations"] == 0


@pytest.mark.parametrize("argv,document,stdin", [
    (("map", 'document with "quotes".md'), b"# Heading\n\nBefore\n", b""),
    (("query", 'document with "quotes".md', "--query", '{"type":"section","text":"A \\\"quote\\\"","match_mode":"exact"}'), b'# A "quote"\n\nBefore\n', b""),
    (("read", 'document with "quotes".md', "--query", '{"type":"section","text":"Heading","match_mode":"exact"}'), b"# Heading\n\nBefore\n", b""),
    (("read", 'document with "quotes".md', "--from", "-"), b"", b'{"kind":"preamble"}'),
    (("read", 'document with "quotes".md', "--query", '{"type":"section","text":"Absent","match_mode":"exact"}'), b"", b""),
])
def test_direct_replay_identity_and_measurement(cli_pins: dict, tmp_path: Path,
        argv: tuple[str, ...], document: bytes, stdin: bytes) -> None:
    pin = cli_pins[CliCondition.CURRENT_COMPACT]
    request = ReadRequest(document, argv, stdin)
    output = tmp_path.resolve() / "replay"
    record = replay_read_pair(pin, request, request, output=output)
    compact, full = record["invocations"]
    assert full["argv"] == [compact["argv"][0], "--json", *compact["argv"][1:]]
    assert compact["stdin_sha256"] == full["stdin_sha256"]
    assert record["binary_sha256"] == pin.binary_sha256
    assert not record["agent_trial"] and not record["provider_usage"]
    for invocation in record["invocations"]:
        assert invocation["tokenizer"]["encoding"] == "o200k_base"
        assert all(type(stream["tokens"]) is int for stream in invocation["streams"].values())
    if argv[0] == "read" and record["category"] == "successful_read":
        typed = json.loads((output / "full/stdout.bin").read_bytes())
        assert typed["markdown"].encode() == (output / "compact/stdout.bin").read_bytes()
    with pytest.raises(ValueError, match="nonidentical"):
        replay_read_pair(pin, request, replace(request, document=document + b"x"), output=tmp_path / "refused")
    assert not (tmp_path / "refused").exists()


def test_replay_rejects_mutation_and_forced_json(cli_pins: dict, tmp_path: Path) -> None:
    pin = cli_pins[CliCondition.CURRENT_COMPACT]
    for argv in (("patch", 'document with "quotes".md'), ("read", 'document with "quotes".md', "--json")):
        request = ReadRequest(b"", argv)
        with pytest.raises(ValueError):
            replay_read_pair(pin, request, request, output=tmp_path / "rejected")
    assert not (tmp_path / "rejected").exists()
    request = ReadRequest(b"", ("read", 'document with "quotes".md', "--from", "/synthetic/outside.json"))
    with pytest.raises(ValueError, match="external input files"):
        replay_read_pair(pin, request, request, output=tmp_path / "outside")
    assert not (tmp_path / "outside").exists()


def test_same_bytes_via_symlink_retains_identity(cli_pins: dict, tmp_path: Path) -> None:
    pin = cli_pins[CliCondition.CURRENT_COMPACT]
    linked = tmp_path.resolve() / "selected-md"
    linked.symlink_to(pin.executable)
    relocated = replace(pin, executable=str(linked))
    assert relocated.content_identity == pin.content_identity
    assert verify_condition(relocated) == verify_condition(pin)


@pytest.mark.parametrize("task_id", ["T1", "T2", "T10"])
def test_public_frozen_document_replay(cli_pins: dict, tmp_path: Path, task_id: str) -> None:
    from bench.test_harness_json import public_task
    task = public_task(task_id)  # Explicit non-holdout ID projection only.
    repo = Path(__file__).resolve().parent.parent
    document = (repo / task.input_files[0]).read_bytes()
    request = ReadRequest(document, ("read", 'document with "quotes".md', "--address", '{"kind":"document"}'))
    record = replay_read_pair(cli_pins[CliCondition.CURRENT_COMPACT], request, request, output=tmp_path.resolve() / task_id)
    assert record["category"] == "successful_read"
    assert (tmp_path / task_id / "compact/stdout.bin").read_bytes() == document


def test_unavailable_measurement_is_not_zero(cli_pins: dict, tmp_path: Path) -> None:
    from bench.harness import _capture_cli
    pin = cli_pins[CliCondition.CURRENT_COMPACT]
    record = _capture_cli(pin, ["schema"], cwd=tmp_path.resolve(), stdin=b"", output=tmp_path.resolve() / "capture")
    assert record["tokenizer"] is None
    assert all(stream["tokens"] is None and stream["unavailable"] == "measurement_not_supplied" for stream in record["streams"].values())


def test_selected_cli_reaches_actual_synthetic_worker(cli_pins: dict, tmp_path: Path) -> None:
    from bench.harness import run_agent
    from bench.test_harness_run_artifacts import python_command, synthetic_task
    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    stub = stage_condition(None, root / "stub", toolkit=resolve_toolkit())
    for index, pin in enumerate((stub, *cli_pins.values())):
        script = ("from pathlib import Path; import subprocess; "
            "p=subprocess.run(['md','--json','schema'],capture_output=True); "
            f"assert p.returncode == {int(pin.condition == CliCondition.NO_MD)}; "
            "Path('input.md').write_bytes(b'after\\n')")
        result = run_agent(task, fixture_root=fixtures, expected_root=expected,
            command=python_command(script), condition=pin, results_dir=root / f"receipt-{index}")
        assert result.grade.kind == "pass"
        stored = json.loads((root / f"receipt-{index}/experiment.json").read_bytes())
        assert stored["condition_sha256"] == pin.content_identity
        assert set(stored["toolkit_sha256"]) == set((*ORDINARY_TOOLS, "bash", "sh"))


def test_native_frontmatter_format_spelling_is_semantic(cli_pins: dict, tmp_path: Path) -> None:
    from bench.harness import _capture_cli
    from bench.test_harness_json import public_task
    from bench.neutral_scorer import grade_json
    task = public_task("T21")
    repo = Path(__file__).resolve().parent.parent
    expected = (repo / task.expected_output).read_bytes()
    # The binary runs contained in a working directory the test makes, never in the checkout.
    work = tmp_path.resolve() / "work"
    (work / task.input_files[0]).parent.mkdir(parents=True)
    shutil.copyfile(repo / task.input_files[0], work / task.input_files[0])
    observed = []
    for condition, pin in cli_pins.items():
        output = tmp_path.resolve() / condition.value
        argv = (["--json", "frontmatter", task.input_files[0]] if condition == CliCondition.LEGACY else
                ["--json", "read", task.input_files[0], "--address", '{"kind":"frontmatter"}'])
        assert _capture_cli(pin, argv, cwd=work, stdin=b"", output=output)["exit_code"] == 0
        native = json.loads((output / "stdout.bin").read_bytes())
        payload = native["frontmatter"] if condition == CliCondition.LEGACY else native
        observed.append(payload["format"])
        projected = {"present": native["present"], "format": payload["format"], "value": payload["data"]}
        raw = json.dumps(projected).encode()
        assert grade_json(task.scorer, raw, expected).kind == "pass"
        projected["format"] = "toml"
        assert grade_json(task.scorer, json.dumps(projected).encode(), expected).kind == "fail"
        assert json.loads((output / "stdout.bin").read_bytes()) == native
    assert observed == ["Yaml", "yaml"]
