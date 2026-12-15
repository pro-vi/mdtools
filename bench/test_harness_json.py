"""Independent answer contracts and core-corpus expectations."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import shutil
import os
import copy

import pytest
from markdown_it import MarkdownIt

from bench import harness, neutral_scorer as scorer
from bench.test_harness_run_artifacts import python_command, synthetic_task
from bench.test_neutral_scorer import family_cases, policy
from bench.test_trial_records import synthetic_cli_events
from bench.trial_records import (RecordIntegrityError, ToolCall, ToolResult, RunReceipt,
    ExecutionOutcome, Grade, Usage, event_from_dict, record_dict)


@pytest.mark.parametrize("actual,expected,passes", [
    (b'{"pending":true}', b'{"pending":1}', False),
    (b'{"pending":1.0}', b'{"pending":1}', True),
    (b'{"value":1.0000000000000001}', b'{"value":1.0}', False),
    (b'{"pending":1,"pending":1}', b'{"pending":1}', False),
    (b'{"pending":NaN}', b'{"pending":1}', False),
    (b'{"pending":Infinity}', b'{"pending":1}', False),
    (b'{"pending":1e999}', b'{"pending":1}', False),
    (b'{}', b'{"pending":1}', False),
    (b'{"a":1,"b":[]}', b'{"b":[],"a":1}', True),
    (b'[]', b'[]', True),
    (b'[1,2]', b'[2,1]', False),
    (b'{"a":{"n":true}}', b'{"a":{"n":1}}', False),
    (b'```json\n{"pending":1}\n```', b'{"pending":1}', True),
    (b'correct: {"pending":1}', b'{"pending":1}', False),
    (b'', b'{"pending":1}', False),
    (b'\xff', b'{"pending":1}', False),
])
def test_json_types_and_required_fields(actual: bytes, expected: bytes, passes: bool) -> None:
    comparison = scorer.grade_json(policy("structural", json_canonical=True), actual, expected)
    assert (comparison.kind == "pass") is passes


@pytest.mark.parametrize("wrapper", [b"%s", b"```json\n%s\n```", b"```\r\n%s\r\n```", b" \t\n```json\n%s\n```\r\n"])
def test_terminal_json_raw_and_single_fence_equivalence(wrapper: bytes) -> None:
    payload = b'{"text":"```", "values":[]}'
    declared = policy("structural", json_canonical=True)
    assert scorer.grade_json(declared, wrapper % payload, payload).kind == "pass"
    assert scorer.grade_json(declared, wrapper % b'{"text":"wrong", "values":[]}', payload).kind == "fail"


@pytest.mark.parametrize("answer", [b'prose {"n":1}', b'```JSON\n{"n":1}\n```',
    b'```python\n{"n":1}\n```', b'~~~json\n{"n":1}\n~~~', b'````json\n{"n":1}\n````',
    b'```json\n{"n":1}\n``` trailing', b'```json\n{"n":1}\n```\n```json\n{"n":1}\n```',
    b'```json\n{"n":1}', b'```json {"n":1}\n```', b'{"n":1} {"n":1}',
    b'```json\n{"n":1,"n":1}\n```', b'```json\n{"n":NaN}\n```', b'```json\n{"n":true}\n```'])
def test_terminal_json_wrapper_rejects_ambiguity_and_wrong_values(answer: bytes) -> None:
    assert scorer.grade_json(policy("structural", json_canonical=True), answer, b'{"n":1}').kind == "fail"


def test_submission_format_matches_recorded_terminal_answer(tmp_path: Path) -> None:
    task, fixtures, expected = synthetic_task(tmp_path.resolve())
    task = replace(task, expected_artifact="json_envelope", scorer=policy("structural", json_canonical=True))
    (expected / "answer.md").write_bytes(b'{"n":1}')
    answer = b'```json\n{"n":1}\n```'
    receipt = tmp_path.resolve() / "receipt"
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
        command=python_command(f"import sys; sys.stdout.buffer.write({answer!r})"), results_dir=receipt)
    assert result.grade.kind == "pass"
    assert (receipt / "artifacts/final_submission.bin").read_bytes() == answer
    observed = json.loads((receipt / "artifacts/submission_format.json").read_bytes())
    assert observed["json_form"] == "fenced"
    assert observed["answer_policy"]["artifact"] == "json_envelope"
    assert "artifacts/submission_format.json" in result.artifacts


@pytest.mark.parametrize("value", [b'[]', b'{}', b'{"n":1}', b'```\n{}\n```', b'```json\r\n[]\r\n```'])
def test_submission_format_roundtrip_and_policy_binding(value: bytes) -> None:
    declared = policy("structural", json_canonical=True)
    observation = scorer.SubmissionFormat.observe(declared, "json_envelope", value)
    raw = harness.asdict(observation)
    assert scorer.SubmissionFormat.from_dict(raw) == observation
    observation.assert_matches(value)
    raw["json_form"] = None
    with pytest.raises(ValueError, match="artifact family"):
        scorer.SubmissionFormat.from_dict(raw)


def test_submission_format_rejects_forged_family_and_missing_evidence(tmp_path: Path) -> None:
    receipt = tmp_path.resolve() / "receipt"
    result = harness.offline_exercise(receipt)
    store = harness.AttemptStore(receipt)
    with pytest.raises(RecordIntegrityError, match="lacks submission format"):
        store.submission_format(result.grade, {})
    reference = "artifacts/submission_format.json"
    raw = json.loads((receipt / reference).read_bytes())
    raw["answer_policy"] = scorer.answer_policy_snapshot(policy("structural", json_canonical=True), "json_envelope")
    raw["json_form"] = "raw"
    (receipt / reference).write_text(json.dumps(raw))
    changed = dict(result.artifacts)
    changed[reference] = harness.sha256_file(receipt / reference)
    with pytest.raises(RecordIntegrityError, match="policy contradicts"):
        store.submission_format(result.grade, changed)


def test_json_required_key_projection_preserves_array_order_and_facts() -> None:
    declared = policy("structural", json_canonical=True, json_required_keys=["loc", "text"])
    expected = b'[{"loc":"unchanged-original-locator","text":"first","extra":1},{"loc":"second","text":"last"}]'
    good = b'[{"text":"first","loc":"unchanged-original-locator"},{"text":"last","loc":"second","extra":99}]'
    assert scorer.grade_json(declared, good, expected).kind == "pass"
    assert scorer.grade_json(declared, b'[{"text":"first"}]', expected).reason == "invalid_submission:missing_required_keys"
    assert scorer.grade_json(declared, good.replace(b"unchanged-original-locator", b"new-address"), expected).kind == "fail"
    assert scorer.grade_json(declared, b'[]', b'[]').kind == "pass"
    with pytest.raises(ValueError, match="invalid_expected_json:missing_required_keys"):
        scorer.grade_json(declared, b'[]', b'[{"text":"no locator"}]')


def test_json_validation_detection_and_non_detection() -> None:
    empty = policy("structural", json_canonical=True, json_required_keys=[])
    assert scorer.grade_json(empty, b'{"a":1.0}', b'{"a":1}').kind == "pass"
    assert scorer.grade_json(empty, b'{"a":2}', b'{"a":1}').kind == "fail"
    empty_key = replace(empty, json_required_keys=[""])
    assert scorer.grade_json(empty_key, b'{"":1.0,"other":2}', b'{"":1}').kind == "pass"
    assert scorer.grade_json(empty_key, b'{"other":1}', b'{"":1}').kind == "fail"
    assert scorer.grade_json(empty, b'{"a":1e999}', b'{"a":10e998}').kind == "pass"


def test_semantic_heading_projection_and_required_empty_list() -> None:
    declared = policy("structural", compare_heading_tree=True)
    expected = b'{"entries":[{"heading":{"level":2,"text":"Repeat","span":1}},{"heading":{"level":2,"text":"Repeat"}}]}'
    answer = b'[{"level":2,"text":"Repeat"},{"text":"Repeat","level":2}]'
    assert scorer.grade_json(declared, answer, expected).kind == "pass"
    for bad in (b'[]', b'[{"level":true,"text":"Repeat"}]', b'[{"level":2}]', expected, b'{}'):
        assert scorer.grade_json(declared, bad, expected).kind == "fail"
    assert scorer.grade_json(declared, b'[]', b'{"entries":[]}').kind == "pass"
    assert scorer.grade_json(declared, b'{}', b'{"entries":[]}').kind == "fail"
    with pytest.raises(ValueError, match="missing_heading_entries"):
        scorer.grade_json(declared, b'[]', b'{}')


def test_frontmatter_payload_presence_and_format_are_required() -> None:
    declared = policy("structural", compare_frontmatter_json=True)
    expected = b'{"present":true,"frontmatter":{"format":"Yaml","data":{"n":1}}}'
    actual = b'{"present":true,"format":"Yaml","value":{"n":1}}'
    assert scorer.grade_json(declared, actual, expected).kind == "pass"
    for expected_format in (b"Yaml", b"yaml", b"YAML"):
        for actual_format in (b"Yaml", b"yaml", b"YAML"):
            assert scorer.grade_json(declared, actual.replace(b"Yaml", actual_format),
                expected.replace(b"Yaml", expected_format)).kind == "pass"
    assert scorer.grade_json(declared, actual.replace(b"Yaml", b"Custom"), expected.replace(b"Yaml", b"custom")).kind == "fail"
    assert scorer.grade_json(declared, actual.replace(b"Yaml", b" YAML "), expected).kind == "fail"
    for bad in (actual.replace(b"Yaml", b"Toml"), actual.replace(b"Yaml", b"toml"), actual.replace(b'"n":1', b'"n":true'), b'{"present":true,"value":{"n":1}}', b'{"present":1,"format":"Yaml","value":{"n":1}}'):
        assert scorer.grade_json(declared, bad, expected).kind == "fail"
    absent = b'{"present":false,"format":null,"value":null}'
    assert scorer.grade_json(declared, absent, b'{"present":false,"frontmatter":null}').kind == "pass"
    assert scorer.grade_json(declared, absent.replace(b'"value":null', b'"value":{}'), b'{"present":false}').kind == "fail"


def test_link_destinations_keep_collection_order_and_required_fields() -> None:
    declared = policy("structural", compare_link_destinations=True)
    expected = b'{"links":[{"kind":"link","destination":"a","span":1},{"kind":"image","destination":"b"}]}'
    good = b'[{"kind":"link","destination":"a"},{"kind":"image","destination":"b"}]'
    assert scorer.grade_json(declared, good, expected).kind == "pass"
    assert scorer.grade_json(declared, b'[]', b'{"links":[]}').kind == "pass"
    for bad in (b'{}', b'[{"destination":"a"}]', good.replace(b'"a"', b'"wrong"'), expected):
        assert scorer.grade_json(declared, bad, expected).kind == "fail"
    with pytest.raises(ValueError, match="missing_links"):
        scorer.grade_json(declared, b'[]', b'{}')


@pytest.mark.parametrize("task_id", ["T7", "T8", "T24"])
def test_core_file_contracts(task_id: str) -> None:
    root = Path(__file__).resolve().parent.parent
    rows = json.loads((root / "bench/tasks/tasks.json").read_bytes())
    task = next(row for row in rows if row["id"] == task_id)
    source = (root / task["input_files"][0]).read_bytes()
    expected = (root / task["expected_output"]).read_bytes()
    if task_id == "T7":
        old = b"- [ ] 0.4 Remove collation overrides"
        assert source.count(old) == 1
        actual = source.replace(old, b"- [x] 0.4 Remove collation overrides")
        assert actual == expected
    elif task_id == "T8":
        payload = task["description"].split("content is exactly:", 1)[1].lstrip("\n").encode()
        anchor = b"## Checkpoint Notes Template"
        assert source.count(anchor) == 1
        actual = source.replace(anchor, payload + b"\n" + anchor)
        assert actual == expected
    else:
        actual = source.replace(b'channel = "beta"', b'channel = "stable"')
        assert actual != source
    declared = scorer.StructuralDiffPolicy(**task["scorer"])
    assert scorer.score_task(declared, actual, expected).kind == "pass"
    assert scorer.score_task(declared, source, expected).kind == "fail"


def test_core_task_locations_use_declared_source_lines() -> None:
    root = Path(__file__).resolve().parent.parent
    task = next(row for row in json.loads((root / "bench/tasks/tasks.json").read_bytes()) if row["id"] == "T9")
    assert "one-based" in task["description"] and "integer" in task["description"]
    source = (root / task["input_files"][0]).read_text()
    tokens = MarkdownIt("commonmark", {"html": True}).enable("table").parse(source)
    expected = json.loads((root / task["expected_output"]).read_bytes())
    heading = None
    list_items = []
    actual = []
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            heading = tokens[index + 1].content
        elif token.type == "list_item_open":
            list_items.append(False)
        elif token.type == "list_item_close":
            list_items.pop()
        elif token.type == "inline" and list_items and not list_items[-1]:
            list_items[-1] = True
            if token.content.startswith("[ ] "):
                actual.append({"loc": token.map[0] + 1, "nearest_heading": heading,
                               "summary_text": token.content.split("\n")[0][4:]})
    assert actual == expected
    declared = scorer.StructuralDiffPolicy(**task["scorer"])
    assert scorer.grade_json(declared, json.dumps(actual).encode(), json.dumps(expected).encode()).kind == "pass"
    for wrong in ({**actual[0], "loc": actual[0]["loc"] + 1},
                  {**actual[0], "loc": str(actual[0]["loc"])},
                  {**actual[0], "summary_text": "wrong"}):
        assert scorer.grade_json(declared, json.dumps([wrong, *actual[1:]]).encode(), json.dumps(expected).encode()).kind == "fail"


def test_core_link_contract_declares_kind_label() -> None:
    root = Path(__file__).resolve().parent.parent
    task = next(row for row in json.loads((root / "bench/tasks/tasks.json").read_bytes()) if row["id"] == "T22")
    assert "'Inline'" in task["description"]
    expected = (root / task["expected_output"]).read_bytes()
    declared = scorer.StructuralDiffPolicy(**task["scorer"])
    answer = scorer.expected_answer(declared, expected)
    assert scorer.grade_json(declared, json.dumps(answer).encode(), expected).kind == "pass"
    answer[0]["kind"] = "Image"
    assert scorer.grade_json(declared, json.dumps(answer).encode(), expected).kind == "fail"


def test_duplicate_section_edit_requires_the_declared_layout() -> None:
    root = Path(__file__).resolve().parent.parent
    row = next(t for t in json.loads((root / "bench/tasks/tasks.json").read_bytes()) if t["id"] == "T3")
    task = harness.task_from_row(row)
    assert "Remove the blank line before ## Changelog." in task.description
    original = scorer.StructuralDiffPolicy(**row["scorer"])
    assert harness.build_prompt(task) == harness.build_prompt(replace(task, scorer=original))

    # The same text inside a fence is not the heading the edit specifies.
    source = b"## Methods\n\nFirst.\n\n```\n\n## Changelog\n```\n\n## Methods\n\nSecond.\n## Changelog\n\nEntry.\n"
    for newline in (b"\n", b"\r\n"):
        correct = source.replace(b"\n", newline)
        for view in (correct, correct.replace(b"First.", b"First.  " + newline)):
            assert scorer.score_task(task.scorer, view, correct).kind == "pass"
        for gap in (newline, b" \t" + newline, newline * 2):
            bad = correct.replace(b"Second." + newline, b"Second." + newline + gap)
            assert scorer.score_task(original, bad, correct).kind == "pass"
            assert scorer.score_task(task.scorer, bad, correct) == Grade("fail", "heading_spacing_mismatch")
        wrong_target = correct.replace(b"First.", b"Revised.")
        assert scorer.score_task(task.scorer, wrong_target, correct).kind == "fail"


def test_heading_layout_is_bound_only_to_the_declared_task() -> None:
    root = Path(__file__).resolve().parent.parent
    rows = json.loads((root / "bench/tasks/tasks.json").read_bytes())
    changed = []
    for row in rows:
        if row["id"] not in harness.CORE_TASK_IDS:
            continue
        original = scorer.StructuralDiffPolicy(**row["scorer"])
        task = harness.task_from_row(row)
        snapshot = scorer.SubmissionFormat.observe(task.scorer, task.expected_artifact, b"")
        assert scorer.SubmissionFormat.from_dict(json.loads(json.dumps(record_dict(snapshot)))) == snapshot
        snapshot.assert_matches(b"")
        if task.scorer != original:
            changed.append(task.id)
            assert snapshot.answer_policy["scorer"]["no_blank_before_heading"] == "## Changelog"
            assert snapshot.answer_policy != scorer.answer_policy_snapshot(original, task.expected_artifact)
            assert harness.task_from_row({**row, "id": "T4"}).scorer == original
    assert changed == ["T3"]


def test_heading_requirement_survives_task_and_record_round_trips() -> None:
    root = Path(__file__).resolve().parent.parent
    row = next(item for item in json.loads((root / "bench/tasks/tasks.json").read_bytes()) if item["id"] == "T3")
    task = harness.task_from_row(row)
    assert harness.task_from_row({**row, "provenance": None}) == task
    assert harness.task_from_row(harness.asdict(task)) == task
    unrelated = harness.task_from_row({**row, "description": "Edit the body text."})
    assert unrelated.scorer == scorer.StructuralDiffPolicy(**row["scorer"])
    for declared in (task.scorer, unrelated.scorer):
        snapshot = scorer.SubmissionFormat.observe(declared, "file_contents", b"")
        recorded = json.loads(json.dumps(record_dict(snapshot)))
        assert scorer.SubmissionFormat.from_dict(recorded) == snapshot
        del recorded["answer_policy"]["scorer"]["ignore_trailing_whitespace"]
        with pytest.raises(ValueError, match="invalid submission format policy"):
            scorer.SubmissionFormat.from_dict(recorded)
    override = {**row["scorer"], "no_blank_before_heading": "## Other"}
    with pytest.raises(ValueError, match="heading"):
        harness.task_from_row({**row, "scorer": override})


@pytest.mark.parametrize("target", [b"## Other", b"\n## Changelog", b"## Changelog\n## Changelog",
                                    b"```\n## Changelog\n```", b"> ## Changelog"])
def test_invalid_heading_spacing_expectation_is_refused(target: bytes) -> None:
    declared = scorer.HeadingSpacingPolicy(**vars(policy(compare_heading_tree=True, compare_block_text=True)),
        no_blank_before_heading="## Changelog")
    with pytest.raises(ValueError, match="invalid_expected_heading_spacing"):
        scorer.validate_expected(declared, b"Intro.\n" + target + b"\n")


@pytest.mark.parametrize("change", [{"no_blank_before_heading": ""}, {"no_blank_before_heading": 3},
                                    {"no_blank_before_heading": "## A\n## B"}, {"compare_heading_tree": False},
                                    {"compare_block_text": False}, {"kind": "raw_bytes"}])
def test_reject_invalid_heading_spacing_contract(change: dict) -> None:
    declared = scorer.HeadingSpacingPolicy(**vars(policy(compare_heading_tree=True, compare_block_text=True)),
        no_blank_before_heading="## Changelog")
    with pytest.raises(ValueError):
        scorer.validate_policy(replace(declared, **change), artifact="file_contents")
    with pytest.raises(ValueError):
        scorer.validate_policy(declared, artifact="json_envelope")


@pytest.mark.parametrize("bad_description", [None, 7])
def test_invalid_duplicate_section_description_keeps_the_registry_error(bad_description) -> None:
    root = Path(__file__).resolve().parent.parent
    row = next(item for item in json.loads((root / "bench/tasks/tasks.json").read_bytes()) if item["id"] == "T3")
    with pytest.raises(ValueError, match="task requires a string identity and description"):
        harness.task_from_row({**row, "description": bad_description})


@pytest.mark.parametrize("boundary", [
    b"\r\r\n", b"\r \n", b"\r\t\r\n",
    b"\n\n[x]: /\n", b"\n\n[x]: /\r\r\n",
])
def test_heading_spacing_uses_the_physical_boundary_before_normalization(boundary: bytes) -> None:
    declared = scorer.HeadingSpacingPolicy(**vars(policy(compare_heading_tree=True, compare_block_text=True)),
        no_blank_before_heading="## Changelog")
    expected = b"Second.\n## Changelog\n"
    changed = b"Second." + boundary + b"## Changelog\n"
    verdict = scorer.score_task(declared, changed, expected)
    assert verdict.kind == "fail" and "heading_spacing" in verdict.reason
    with pytest.raises(ValueError, match="expected_heading_spacing"):
        scorer.validate_expected(declared, changed)


def test_core_answer_contracts() -> None:
    root = Path(__file__).resolve().parent.parent
    tasks = [row for row in json.loads((root / "bench/tasks/tasks.json").read_bytes()) if row.get("provenance", "core") == "core"]
    assert {task["id"] for task in tasks} == set(harness.CORE_TASK_IDS)
    for task in tasks:
        declared = scorer.StructuralDiffPolicy(**task["scorer"])
        artifact = task["expected_artifact"]
        expected = (root / task["expected_output"]).read_bytes()
        stdout = task["expected_stdout"].encode() if "expected_stdout" in task else None
        final = json.dumps(scorer.expected_answer(declared, expected)).encode() if artifact == "json_envelope" else stdout or expected
        case = dict(policy=declared, artifact=artifact, expected=expected, expected_stdout=stdout)
        assert scorer.grade_submission(**case, final_text=final, actual_file=expected).kind == "pass", task["id"]
        assert scorer.grade_submission(**case, final_text=b"wrong", actual_file=b"wrong").kind == "fail", task["id"]


@pytest.mark.parametrize("artifact,declared,expected,expected_stdout", [
    ("json_envelope", policy("structural", json_canonical=True), b'{"n":1,"n":1}', None),
    ("json_envelope", policy("structural", compare_heading_tree=True), b'{"entries":[{"heading":{"level":true,"text":"x"}}]}', None),
    ("json_envelope", policy("structural", json_canonical=True), b'{"n":NaN}', None),
    ("stdout_text", policy("raw_bytes"), b'\xff', None),
    ("stdout_and_file", policy("raw_bytes"), b'file', None),
    ("stdout_and_file", policy("raw_bytes"), b'file', b'\xff'),
])
def test_invalid_expectation_rejects_before_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: str, declared: scorer.StructuralDiffPolicy, expected: bytes, expected_stdout: bytes | None) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected_root = synthetic_task(root)
    task = replace(task, expected_artifact=artifact, scorer=declared, expected_stdout=expected_stdout.decode("latin1") if expected_stdout is not None else None)
    (expected_root / "answer.md").write_bytes(expected)
    calls = []
    monkeypatch.setattr(harness.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    # Python strings encode as valid UTF-8, so the invalid stdout bytes boundary
    # itself is tested directly; the controller never accepts arbitrary bytes.
    if expected_stdout == b'\xff':
        with pytest.raises(ValueError, match="invalid_expected_stdout_utf8"):
            scorer.validate_expected(declared, expected, artifact=artifact, expected_stdout=expected_stdout)
        return
    with pytest.raises(ValueError):
        harness.run_agent(task, fixture_root=fixtures, expected_root=expected_root,
            command=python_command("raise SystemExit(99)"), results_dir=root / "receipt")
    assert calls == []
    assert not (root / "receipt").exists()


@pytest.mark.parametrize("artifact,declared,expected,final,file_bytes,expected_stdout", [
    ("json_envelope", policy("structural", json_canonical=True), b'{"count":1}', b'{"count":1}', None, None),
    ("json_envelope", policy("structural", compare_heading_tree=True), b'{"entries":[{"heading":{"level":1,"text":"H"}}]}', b'[{"level":1,"text":"H"}]', None, None),
    ("json_envelope", policy("structural", compare_frontmatter_json=True), b'{"present":true,"frontmatter":{"format":"Yaml","data":{"a":1}}}', b'{"present":true,"format":"Yaml","value":{"a":1}}', None, None),
    ("json_envelope", policy("structural", compare_link_destinations=True), b'{"links":[{"kind":"link","destination":"a"}]}', b'[{"kind":"link","destination":"a"}]', None, None),
    ("stdout_text", policy(), b'text\n', b'text\n', None, None),
    ("stdout_and_file", policy("raw_bytes"), b'after\n', b'text\n', b'after\n', "text\n"),
    ("file_contents", policy(compare_heading_tree=True, compare_block_order=True, compare_block_text=True), b'# After\n', b'ignored', b'# After\n', None),
])
def test_synthetic_subprocess_admitted_families(tmp_path: Path, artifact: str, declared: scorer.StructuralDiffPolicy, expected: bytes, final: bytes, file_bytes: bytes | None, expected_stdout: str | None) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected_root = synthetic_task(root)
    task = replace(task, expected_artifact=artifact, scorer=declared, expected_stdout=expected_stdout, input_files=["input.md", "second.md"])
    (fixtures / "second.md").write_bytes(b"second independent input\n")
    (expected_root / "answer.md").write_bytes(expected)
    script = "from pathlib import Path; import sys; assert Path('second.md').read_bytes() == b'second independent input\\n'; "
    if file_bytes is not None:
        script += f"Path('input.md').write_bytes({file_bytes!r}); "
    script += f"sys.stdout.buffer.write({final!r})"
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected_root,
        command=python_command(script), results_dir=root / "receipt")
    assert result.execution.kind == "completed"
    assert result.grade.kind == "pass"
    if artifact != "file_contents":
        assert (root / "receipt/artifacts/final_submission.bin").read_bytes() == final


def test_intermediate_output_cannot_replace_submission(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    task = replace(task, expected_artifact="json_envelope", scorer=policy("structural", json_canonical=True))
    (expected / "answer.md").write_bytes(b'{"pending":1}')
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
        command=python_command("import sys; sys.stderr.write('{\"pending\":1}'); sys.stdout.write('{\"pending\":0}')"), results_dir=root / "receipt")
    assert result.execution.kind == "completed"
    assert result.grade.kind == "fail"
    assert result.grade.reason == "json_mismatch"
    assert (root / "receipt/artifacts/stderr.bin").read_bytes() == b'{"pending":1}'
    assert (root / "receipt/artifacts/final_submission.bin").read_bytes() == b'{"pending":0}'


@pytest.mark.parametrize("text,file_bytes,passes", [(b"text\n", b"after\n", True), (b"wrong\n", b"after\n", False), (b"text\n", b"wrong\n", False), (b"", b"after\n", False)])
def test_stdout_and_file_composition(tmp_path: Path, text: bytes, file_bytes: bytes, passes: bool) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    task = replace(task, expected_artifact="stdout_and_file", expected_stdout="text\n")
    script = f"from pathlib import Path; import sys; Path('input.md').write_bytes({file_bytes!r}); sys.stdout.buffer.write({text!r})"
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
        command=python_command(script), results_dir=root / "receipt")
    assert (result.grade.kind == "pass") is passes


def public_task(task_id: str) -> harness.BenchTask:
    return harness.public_task(task_id)


def test_section_insertion_expectation_matches_instruction() -> None:
    repo = Path(__file__).resolve().parent.parent
    task = public_task("T2")
    anchor = "Added pagination and search endpoints."
    assert f"immediately after the paragraph that ends '{anchor}'" in task.description
    fragment = task.description.split("The new section content is exactly:\n", 1)[1].encode()
    original = (repo / task.input_files[0]).read_bytes()
    boundary = (anchor + "\n").encode()
    assert original.count(boundary) == 1
    correct = original.replace(boundary, boundary + b"\n" + fragment, 1)
    expected = (repo / task.expected_output).read_bytes()
    assert expected == correct
    assert scorer.score_task(task.scorer, correct, expected).kind == "pass"
    historical = subprocess.run(["git", "show", f"c933520:{task.expected_output}"],
        cwd=repo, check=True, capture_output=True).stdout
    assert scorer.score_task(task.scorer, historical, expected).kind == "fail"


@pytest.mark.parametrize("task_id", ["T1", "T2", "T10", "T21"])
def test_public_packaging_preserves_frozen_bytes(tmp_path: Path, task_id: str) -> None:
    root, repo = tmp_path.resolve(), Path(__file__).resolve().parent.parent
    task = public_task(task_id)
    fixtures, expected_root = root / "inputs", root / "expected"
    for reference in [*task.input_files, *(task.support_files or [])]:
        target = fixtures / reference
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((repo / reference).read_bytes())
    expected = (repo / task.expected_output).read_bytes()
    target = expected_root / task.expected_output
    target.parent.mkdir(parents=True)
    target.write_bytes(expected)
    historical = subprocess.run(["git", "show", f"c933520:{task.expected_output}"], cwd=repo, check=True, capture_output=True).stdout
    if task_id == "T2":
        assert historical != expected
    else:
        assert historical == expected
    if task.expected_artifact == "json_envelope":
        answer = json.dumps(scorer.expected_answer(task.scorer, expected), ensure_ascii=False).encode()
        script = f"import sys; sys.stdout.buffer.write({answer!r})"
    else:
        script = f"from pathlib import Path; Path({task.input_files[0]!r}).write_bytes({expected!r})"
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected_root,
        command=python_command(script), results_dir=root / "receipt")
    assert result.grade.kind == "pass"
    assert (repo / task.expected_output).read_bytes() == expected


@pytest.mark.parametrize("adapter,affected", [("grade_stdout_text", "stdout_text"), ("grade_stdout_and_file", "stdout_and_file")])
@pytest.mark.parametrize("fault", ["exception", "wrong_grade"])
def test_text_adapter_fault_preserves_other_families_stored_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str, affected: str, fault: str) -> None:
    root = tmp_path.resolve()
    cases = family_cases()
    def exercise(directory: Path, family: str, case: dict[str, object]) -> tuple[harness.AttemptResult, dict[str, bytes], str]:
        directory.mkdir()
        task, fixtures, expected = synthetic_task(directory)
        task = replace(task, description="Compute the requested result.", expected_artifact=family, scorer=case["policy"], expected_stdout=case.get("expected_stdout", b"").decode() if family == "stdout_and_file" else None)
        (expected / "answer.md").write_bytes(case["expected"])
        script = "from pathlib import Path; import sys; "
        if case["actual_file"] is not None:
            script += f"Path('input.md').write_bytes({case['actual_file']!r}); "
        script += f"sys.stdout.buffer.write({case['final_text']!r})"
        result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
            command=python_command(script), results_dir=directory / "receipt")
        evidence = {name: (directory / "receipt" / name).read_bytes() for name in result.artifacts}
        return result, evidence, harness.build_prompt(task)
    before = {family: exercise(root / (family + "_before"), family, case) for family, case in cases.items()}
    def broken(*args: object) -> scorer.Grade:
        if fault == "exception":
            raise RuntimeError("synthetic adapter defect")
        return scorer.Grade("fail", "injected_wrong_grade")
    monkeypatch.setattr(scorer, adapter, broken)
    for family, case in cases.items():
        result, evidence, prompt = exercise(root / (family + "_after"), family, case)
        original_result, original_evidence, original_prompt = before[family]
        if family == affected and fault == "exception":
            assert "artifacts/submission_format.json" not in evidence
            original_evidence = {key: value for key, value in original_evidence.items()
                if key != "artifacts/submission_format.json"}
        assert evidence == original_evidence
        expected_artifacts = dict(original_result.artifacts)
        if family == affected and fault == "exception":
            expected_artifacts.pop("artifacts/submission_format.json")
        assert result.artifacts == expected_artifacts
        assert prompt == original_prompt
        assert result.key.experiment_id == original_result.key.experiment_id
        if family == affected:
            if fault == "exception":
                assert result.grade.kind in ("not_run", "unavailable")
                assert result.grade.reason == "grader_unavailable"
                assert result.execution.kind == "completed"
            else:
                assert result.grade.kind == "fail"
        else:
            assert result.key == original_result.key
            assert result.grade == original_result.grade
            assert result.execution == original_result.execution


def test_grader_source_digest_changes_synthetic_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    command = python_command("from pathlib import Path; Path('input.md').write_bytes(b'after\\n')")
    before = harness.run_agent(task, fixture_root=fixtures, expected_root=expected, command=command, results_dir=root / "before")
    original_hash = harness.sha256_file
    def changed_grader(path: str | Path) -> str:
        return "0" * 64 if Path(path).name == "neutral_scorer.py" else original_hash(path)
    monkeypatch.setattr(harness, "sha256_file", changed_grader)
    after = harness.run_agent(task, fixture_root=fixtures, expected_root=expected, command=command, results_dir=root / "after")
    assert before.grade == after.grade
    assert before.artifacts == after.artifacts
    assert before.key.experiment_id != after.key.experiment_id
    before_spec = json.loads((root / "before/experiment.json").read_bytes())
    after_spec = json.loads((root / "after/experiment.json").read_bytes())
    assert before_spec["task_sha256"] == after_spec["task_sha256"]
    assert before_spec["task_sha256"] == harness.sha256_text(harness.canonical_json(harness.asdict(task)))
    assert before_spec["harness_sha256"] == after_spec["harness_sha256"]
    assert before_spec["grader_sha256"] != after_spec["grader_sha256"]


@pytest.mark.parametrize("artifact,declared", [
    ("json_envelope", policy("structural", compare_heading_tree=True, compare_link_destinations=True)),
    ("json_envelope", policy("structural", json_canonical=True, json_required_keys=["a", "a"])),
    ("file_contents", policy(compare_frontmatter_json=True)),
    ("stdout_text", policy(compare_block_text=True)),
])
def test_denied_unsupported_policy_before_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: str, declared: scorer.StructuralDiffPolicy) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    calls = []
    monkeypatch.setattr(harness.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError):
        harness.run_agent(replace(task, expected_artifact=artifact, scorer=declared), fixture_root=fixtures,
            expected_root=expected, command=python_command("raise SystemExit(99)"), results_dir=root / "receipt")
    assert calls == []
    assert not (root / "receipt").exists()


@pytest.mark.parametrize("artifact", ["json_envelope", "stdout_text", "stdout_and_file"])
def test_missing_submission_is_semantic_failure(tmp_path: Path, artifact: str) -> None:
    root = tmp_path.resolve()
    task, fixtures, expected = synthetic_task(root)
    declared = policy("structural", json_canonical=True) if artifact == "json_envelope" else policy("raw_bytes")
    task = replace(task, scorer=declared, expected_artifact=artifact, expected_stdout="text\n" if artifact == "stdout_and_file" else None)
    (expected / "answer.md").write_bytes(b'{"n":1}' if artifact == "json_envelope" else b"after\n")
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
        command=python_command("from pathlib import Path; Path('input.md').write_bytes(b'after\\n')"), results_dir=root / "receipt")
    assert result.execution.kind == "completed"
    assert result.grade.kind == "fail"
    assert result.execution.reason is None


def emit_events(events: list[dict[str, object]]) -> list[str]:
    encoded = b"".join((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8") for event in events)
    return python_command(f"import sys; sys.stdout.buffer.write({encoded!r}); sys.stdout.buffer.flush()")


def run_event_fixture(root: Path, events: list[dict[str, object]]) -> harness.AttemptResult:
    task, fixtures, expected = synthetic_task(root)
    task = replace(task, expected_artifact="stdout_text")
    (expected / "answer.md").write_bytes(events[-1].get("result", "after").encode("utf-8"))
    return harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
        command=emit_events(events), results_dir=root / "receipt", event_format="claude_stream")


@pytest.mark.parametrize("denied", [False, True])
def test_permission_denial_precedes_grading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: bool) -> None:
    calls = []
    original = harness.grade_submission
    def spy(*args: object, **kwargs: object) -> Grade:
        calls.append(kwargs["final_text"])
        return original(*args, **kwargs)
    monkeypatch.setattr(harness, "grade_submission", spy)
    events = synthetic_cli_events(denied=denied, final_text=" intact\n中文 ")
    # This case requires the charge. Deliver the denial in the terminal
    # receipt itself so an earlier stop cannot prevent its delivery.
    events = [event for event in events if event.get("subtype") != "permission_denied"]
    result = run_event_fixture(tmp_path.resolve(), events)
    if denied:
        assert result.execution == ExecutionOutcome("infrastructure_error", "permission_denied")
        assert result.permission_fault == "permission_denied" and result.grade.kind == "not_run"
        assert calls == []
        assert result.usage.estimated_usd == 0.01
        with pytest.raises(RecordIntegrityError, match="permission_denied"):
            harness.AttemptStore(tmp_path / "receipt").assert_admission()
    else:
        assert result.grade.kind == "pass" and calls == [" intact\n中文 ".encode()]
    assert harness.AttemptStore(tmp_path / "receipt").load()[1] == result


def test_early_denial_only_accounts_for_usage_that_crossed_the_pipe(tmp_path: Path) -> None:
    events = synthetic_cli_events(denied=True, final_text=" intact\n中文 ")
    result = run_event_fixture(tmp_path.resolve(), events)
    # A single write can exceed PIPE_BUF. Stopping on the first denial
    # may leave the final cumulative receipt in the writer's buffer.
    sent = b"".join((json.dumps(event, ensure_ascii=False) + "\n").encode() for event in events)
    received = (tmp_path / "receipt/artifacts/stdout.bin").read_bytes()
    assert sent.startswith(received)
    assert result.execution == ExecutionOutcome("infrastructure_error", "permission_denied")
    assert result.permission_fault == "permission_denied" and result.grade.kind == "not_run"
    if received.rstrip(b"\n") == sent.rstrip(b"\n"):
        assert result.usage.estimated_usd == 0.01
    else:
        assert result.usage.estimated_usd is None and not result.evidence_complete
    assert harness.AttemptStore(tmp_path / "receipt").load()[1] == result


@pytest.mark.parametrize("tool_id", ["call:A", "01", "1", "toolu_local_permission_probe", " Call:中 ", " ", "a", "A"])
@pytest.mark.parametrize("denied", [False, True])
def test_tool_use_ids_are_opaque(tool_id: str, denied: bool) -> None:
    for _ in range(2):  # Reuse in another attempt is independent.
        decoder = harness.ClaudeStreamDecoder()
        events = synthetic_cli_events(tool_id=tool_id, denied=denied)
        for event in events:
            decoder.accept(event)
            decoder.accept(copy.deepcopy(event))
        parsed = decoder.finish()
        assert len([e for e in parsed.events if isinstance(e, ToolCall)]) == 1
        assert len([e for e in parsed.events if isinstance(e, ToolResult)]) == 1
        assert len([e for e in parsed.events if isinstance(e, RunReceipt)]) == 1
        assert parsed.events[0].tool_use_id == tool_id
        assert parsed.events[1].tool_use_id == tool_id
        for normalized in parsed.events:
            assert event_from_dict(record_dict(normalized)) == normalized
        assert parsed.receipt.usage.input_tokens == 3


@pytest.mark.parametrize("target", ["call", "result", "receipt", "reference", "denial_reference", "denial_input"])
def test_conflicting_or_uncorrelated_cli_events_are_integrity_errors(target: str) -> None:
    events = synthetic_cli_events(denied=target.startswith("denial"))
    decoder = harness.ClaudeStreamDecoder()
    if target == "call":
        decoder.accept(events[1])
        events[1]["message"]["content"][0]["input"]["command"] = "different"
        bad = events[1]
    elif target == "result":
        for event in events[:-1]:
            decoder.accept(event)
        events[2]["message"]["content"][0]["content"] = "different"
        bad = events[2]
    elif target == "receipt":
        for event in events:
            decoder.accept(event)
        events[-1]["total_cost_usd"] = 0.02
        bad = events[-1]
    elif target == "reference":
        decoder.accept(events[1])
        events[2]["message"]["content"][0]["tool_use_id"] = "foreign"
        bad = events[2]
    else:
        for event in events[:-1]:
            decoder.accept(event)
        if target == "denial_reference":
            events[-1]["permission_denials"][0]["tool_use_id"] = "foreign"
        else:
            events[-1]["permission_denials"][0]["tool_input"] = {"command": "different"}
        bad = events[-1]
    with pytest.raises(RecordIntegrityError):
        decoder.accept(bad)
    assert decoder.integrity_fault is not None


@pytest.mark.parametrize("metadata", ["missing", None, {}, True, "[]", [None], [{}],
    [{"tool_name": "Bash", "tool_use_id": "", "tool_input": {}}]])
def test_missing_or_malformed_denials_never_grade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: object) -> None:
    events = synthetic_cli_events()
    if metadata == "missing":
        del events[-1]["permission_denials"]
    else:
        events[-1]["permission_denials"] = metadata
    calls = []
    monkeypatch.setattr(harness, "grade_submission", lambda *a, **kw: calls.append(kw))
    result = run_event_fixture(tmp_path.resolve(), events)
    assert result.execution == ExecutionOutcome("infrastructure_error", "receipt_integrity")
    assert result.grade.kind == "not_run" and calls == []
    assert not result.evidence_complete
    assert result.usage.estimated_usd == 0.01 and result.usage.completeness == "partial"
    with pytest.raises(RecordIntegrityError, match="receipt_integrity"):
        harness.AttemptStore(tmp_path / "receipt").assert_admission()


def test_recovered_tool_error_is_not_infrastructure_error(tmp_path: Path) -> None:
    result = run_event_fixture(tmp_path.resolve(), synthetic_cli_events(tool_error=True))
    assert result.execution.kind == "completed" and result.grade.kind == "pass"
    assert result.permission_fault is None


def test_earlier_tool_output_cannot_replace_terminal_text(tmp_path: Path) -> None:
    events = synthetic_cli_events(final_text="wrong")
    task, fixtures, expected = synthetic_task(tmp_path.resolve())
    task = replace(task, expected_artifact="stdout_text")
    events[2]["message"]["content"][0]["content"] = "after\n"
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected, command=emit_events(events),
        results_dir=tmp_path / "receipt", event_format="claude_stream")
    assert result.grade.kind == "fail"
    assert (tmp_path / "receipt/artifacts/final_submission.bin").read_bytes() == b"wrong"


def test_unicode_stream_chunk_boundaries_and_partial_messages() -> None:
    events = synthetic_cli_events(final_text=" 中文\n intact ")
    events.insert(1, {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "id": "partial"}}})
    encoded = b"".join((json.dumps(e, ensure_ascii=False) + "\n").encode() for e in events)
    decoder = harness.ClaudeStreamDecoder()
    for byte in encoded:
        decoder.feed(bytes([byte]))
    assert decoder.finish().receipt.final_text == " 中文\n intact "
    assert len(decoder.parsed.events) == 3


@pytest.mark.parametrize("subtype,reason,expected_kind,expected_reason", [
    ("error_max_turns", "max_turns", "budget_exhausted", "turn_limit"),
    ("error_during_execution", "authentication_error", "infrastructure_error", "authentication_error"),
    ("error_during_execution", "transport_error", "infrastructure_error", "transient_transport"),
    ("error_during_execution", "startup_error", "infrastructure_error", "transient_startup"),
])
def test_explicitly_synthetic_unobserved_error_variants(subtype: str, reason: str, expected_kind: str, expected_reason: str) -> None:
    events = synthetic_cli_events()
    events[-1].update(subtype=subtype, terminal_reason=reason, is_error=True)
    decoder = harness.ClaudeStreamDecoder()
    for event in events:
        decoder.accept(event)
    assert decoder.finish().receipt.execution == ExecutionOutcome(expected_kind, expected_reason)


def test_observed_cost_limit_receipt_is_operational_not_integrity_failure() -> None:
    events = synthetic_cli_events()
    events[-1].update(subtype="error_max_budget_usd", terminal_reason="budget_exhausted",
                      is_error=True, stop_reason="tool_use", total_cost_usd=0.1019513)
    # A budget stop may leave the just-proposed tool call unexecuted.
    events = [event for event in events if event["type"] != "user"]
    decoder = harness.ClaudeStreamDecoder()
    for event in events:
        decoder.accept(event)
    parsed = decoder.finish()
    assert parsed.integrity_fault is None
    assert parsed.receipt.execution == ExecutionOutcome("budget_exhausted", "cost_limit")
    assert parsed.receipt.usage.estimated_usd == 0.1019513
    assert parsed.receipt.usage.completeness == "complete"


@pytest.mark.parametrize("model,reason", [(None, "model_identity_unavailable"), ("different", "model_mismatch"),
                                             ("synthetic-model", None)])
def test_limit_receipts_report_the_observed_model_before_admission(model, reason) -> None:
    events = synthetic_cli_events()
    events[-1].update(subtype="error_max_turns", terminal_reason="max_turns", is_error=True,
                      modelUsage={model: {}} if model else {})
    faults = []
    decoder = harness.ClaudeStreamDecoder(backend="claude_cli", requested_model="synthetic-model", on_fault=faults.append)
    for event in events:
        decoder.accept(event)
    receipt = decoder.finish().receipt
    assert receipt.observed_model == model and receipt.usage.estimated_usd == 0.01
    assert faults == ([reason] if reason else [])
    expected = ExecutionOutcome("infrastructure_error", reason) if reason else ExecutionOutcome("budget_exhausted", "turn_limit")
    assert receipt.execution == expected


@pytest.mark.parametrize("case", ["executed", "last_unexecuted", "missing_init", "missing_profile", "wrong_profile",
                                  "missing_launch", "unreported_launch", "missing_earlier_result", "different_limit",
                                  "unlisted_launch", "unlisted_after_close", "wrong_parent", "missing_owner",
                                  "upgraded_usage", "relabelled_usage", "pending_other_tool"])
def test_archived_limits_prove_the_terminal_reason_and_shell_history(tmp_path: Path, case: str) -> None:
    from bench.test_trial_records import key
    from bench.trial_records import AttemptStart

    directory = tmp_path.resolve() / "attempt"
    store = harness.AttemptStore(directory)
    store.start(AttemptStart(key(), "claude_cli", 0.1, "synthetic-model"))
    events = synthetic_cli_events()
    events[0].update(tools=["Bash"], permissionMode="dontAsk")
    events[-1].update(subtype="error_max_budget_usd", terminal_reason="budget_exhausted", is_error=True)
    if case == "missing_init":
        events.pop(0)
    if case in ("upgraded_usage", "relabelled_usage"):
        events[-1].pop("duration_ms")
    if case == "pending_other_tool":
        events[1]["message"]["content"][0]["name"] = "Read"
        del events[2]
    if case in ("last_unexecuted", "missing_earlier_result"):
        second = synthetic_cli_events(tool_id="call:B")
        events = [events[0], events[1]]
        if case == "last_unexecuted":
            events.extend([synthetic_cli_events()[2], second[1]])
        else:
            events.extend([second[1], second[2]])
        events.append({**second[-1], "subtype": "error_max_budget_usd", "terminal_reason": "budget_exhausted", "is_error": True})
    decoder = harness.ClaudeStreamDecoder(backend="claude_cli", requested_model="synthetic-model")
    for event in events:
        store.append_event(event)
        decoder.accept(event)
    receipt = decoder.finish().receipt
    artifacts = {}

    def evidence(name, data):
        file = directory / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(data)
        artifacts[name] = harness.sha256_file(file)

    profile = "workspace/control/profile.sb"
    evidence(profile, b"synthetic profile")
    commands = ["env", "true && eval 'echo synthetic'"]
    owner = {"pid": 999, "seconds": 100, "microseconds": 1}
    if case != "missing_owner":
        evidence("workspace/control/registry/closed", json.dumps({"owner": owner}).encode())
    if case in ("unreported_launch", "unlisted_launch"):
        commands.append("true && eval 'echo additional'")
    if case in ("missing_launch", "pending_other_tool"):
        commands.pop()
    for i, command in enumerate(commands):
        entry = f"workspace/control/registry/shell-{1000+i}-101-1.json"
        row = {"identity": {"pid": 1000+i, "seconds": 101, "microseconds": 1},
               "parent": {**owner, "pid": 998} if case == "wrong_parent" else owner, "cwd": str(directory),
               "argv": ["-c", command], "profile_sha256": "0" * 64 if case == "wrong_profile" else artifacts[profile]}
        evidence(entry, json.dumps(row).encode())
    if case == "unlisted_launch":
        del artifacts[entry]
    if case == "missing_profile":
        del artifacts[profile]
    execution = ExecutionOutcome("budget_exhausted", "turn_limit") if case == "different_limit" else receipt.execution

    def record():
        charged = receipt.usage
        if case in ("upgraded_usage", "relabelled_usage"):
            charged = replace(charged, elapsed_seconds=1, completeness="complete" if case == "upgraded_usage" else "partial")
        return store.finalize(execution=execution, grade=Grade("not_run", execution.reason), usage=charged,
                              artifacts=artifacts, evidence_complete=True, observed_model=receipt.observed_model)

    if case in ("unlisted_after_close", "relabelled_usage"):
        saved = record()
        assert store.load()[1] == saved
        if case == "unlisted_after_close":
            (directory / "workspace/control/registry/shell-1002-101-1.json").write_bytes((directory / entry).read_bytes())
        else:
            assert not saved.live_study_evidence
            path = directory / "result.json"
            raw = json.loads(path.read_bytes())
            raw["usage"]["completeness"] = "complete"
            path.write_text(json.dumps(raw))
        with pytest.raises(RecordIntegrityError, match="limit evidence"):
            store.load()
    elif case in ("executed", "last_unexecuted"):
        saved = record()
        assert store.load()[1] == saved and saved.live_study_evidence
    else:
        with pytest.raises(RecordIntegrityError, match="limit evidence"):
            record()


def test_completed_receipt_still_requires_every_tool_result() -> None:
    events = [event for event in synthetic_cli_events() if event["type"] != "user"]
    decoder = harness.ClaudeStreamDecoder()
    for event in events:
        decoder.accept(event)
    with pytest.raises(RecordIntegrityError, match="missing completed tool result"):
        decoder.finish()
    assert decoder.integrity_fault == "trace_integrity"


def test_unobserved_cost_terminal_reason_still_fails_closed() -> None:
    events = synthetic_cli_events()
    events[-1].update(subtype="error_max_budget_usd", terminal_reason="invented_cost_reason", is_error=True)
    decoder = harness.ClaudeStreamDecoder()
    for event in events[:-1]:
        decoder.accept(event)
    with pytest.raises(RecordIntegrityError):
        decoder.accept(events[-1])
    assert decoder.integrity_fault == "receipt_integrity"


def test_missing_cache_category_remains_unknown() -> None:
    events = synthetic_cli_events()
    del events[-1]["usage"]["cache_read_input_tokens"]
    decoder = harness.ClaudeStreamDecoder()
    for event in events:
        decoder.accept(event)
    receipt = decoder.finish().receipt
    assert receipt.usage.cache_read_tokens is None and receipt.usage.estimated_usd == 0.01
    assert receipt.usage.completeness == "partial"


@pytest.mark.parametrize("actual,expected_reason", [(None, "model_identity_unavailable"), ("wrong-model", "model_mismatch"), ("requested-model", None)])
def test_live_decoder_checks_actual_model_before_grade_eligibility(actual: str | None, expected_reason: str | None) -> None:
    events = synthetic_cli_events()
    events[-1]["modelUsage"] = {actual: {}} if actual is not None else {}
    faults = []
    decoder = harness.ClaudeStreamDecoder(backend="claude_cli", requested_model="requested-model", on_fault=faults.append)
    for event in events:
        decoder.accept(event)
    receipt = decoder.finish().receipt
    if expected_reason:
        assert receipt.execution == ExecutionOutcome("infrastructure_error", expected_reason)
        assert faults == [expected_reason]
    else:
        assert receipt.execution.kind == "completed" and faults == []
    assert receipt.observed_model == actual


def local_test_captured_cli_events_decode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit local-only selection, no portable synthetic fallback.

Run with --override-ini python_functions=local_test_* and the genuine fixture
    root environment variable. These are actual CLI envelopes with synthetic
    endpoint values; successful decode does not prove real-provider usage.
    """
    source = Path(os.environ["MDTOOLS_U4_CAPTURED_ROOT"])
    for name, denied in (("bash-granted.events.json", False), ("bash-denied.events.json", True)):
        original = (source / name).read_bytes()
        events = json.loads(original)
        root = tmp_path / ("denied" if denied else "granted")
        root.mkdir()
        calls = []
        actual_grader = harness.grade_submission
        def spy(*args: object, **kwargs: object) -> Grade:
            calls.append(kwargs["final_text"])
            return actual_grader(*args, **kwargs)
        with monkeypatch.context() as context:
            context.setattr(harness, "grade_submission", spy)
            result = run_event_fixture(root, events)
        assert result.grade.kind == ("not_run" if denied else "pass")
        assert len(calls) == (0 if denied else 1)
        decoder = harness.ClaudeStreamDecoder()
        for event in events:
            decoder.accept(event)
        parsed = decoder.finish()
        # Decode the whole preserved stream independently of the subprocess.
        # An early denial stops the writer even if it has more bytes to send.
        assert parsed.usage.input_tokens == 2 and parsed.usage.output_tokens == 2
        assert parsed.usage.estimated_usd == events[-1]["total_cost_usd"]
        emitted = b"".join((json.dumps(event, ensure_ascii=False) + "\n").encode() for event in events)
        received = (root / "receipt/artifacts/stdout.bin").read_bytes()
        assert emitted.startswith(received)
        if received.rstrip(b"\n") == emitted.rstrip(b"\n"):
            assert result.usage.input_tokens == 2 and result.usage.output_tokens == 2
            assert result.usage.estimated_usd == events[-1]["total_cost_usd"]
        else:
            assert denied and result.permission_fault == "permission_denied"
            assert not result.evidence_complete
            assert result.usage.input_tokens is result.usage.output_tokens is result.usage.estimated_usd is None
        assert parsed.events[0].tool_use_id == parsed.events[1].tool_use_id == "toolu_local_permission_probe"
        assert parsed.receipt.final_text == events[-1]["result"]
        assert (source / name).read_bytes() == original
        if denied:
            denial_index = next(i for i, e in enumerate(events) if e.get("type") == "system" and e.get("subtype") == "permission_denied")
            truncated = events[:denial_index + 1]
            crash_root = tmp_path / "truncated-genuine-copy"
            crash_root.mkdir()
            truncated_result = run_event_fixture(crash_root, truncated)
            assert truncated_result.permission_fault == "permission_denied" and truncated_result.grade.kind == "not_run"
            assert not truncated_result.evidence_complete
            with pytest.raises(RecordIntegrityError, match="permission_denied"):
                harness.AttemptStore(crash_root / "receipt").assert_admission()
