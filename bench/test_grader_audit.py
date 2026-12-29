"""Synthetic checks for the grader audit: tiny tasks, graders and fixtures in
temporary Git repositories. No test reads an expected output; one takes only task
ids, artifact kinds and policy flags from the real registry."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable

import pytest

from bench import grader_audit as audit_module
from bench import harness, neutral_scorer
from bench.grader_audit import (AuditError, Submission, _dumps, _file_probes, _hunk_alternatives, _json_probes, _spread,
    _summarize, _text_probes, audit, closed_reason, derive, flip_last_alnum, project, render, stage_and_grade, valid_label)
from bench.harness import BenchTask, StructuralDiffPolicy, run_agent
from bench.manifest import CORE_TASK_IDS, canonical_json
from bench.neutral_scorer import grade_submission
from bench.test_campaign_config import commit_synthetic_corpus
from bench.test_harness_run_artifacts import python_command, synthetic_task
from bench.test_neutral_scorer import policy as scorer_policy
from bench.trial_records import Grade

SENTINEL = 'sentinel "quoted" expected phrase back\\slash zebra'


@dataclass(frozen=True)
class Spec:
    id: str
    artifact: str
    inputs: dict[str, bytes]
    expected: bytes
    scorer: StructuralDiffPolicy
    support: dict[str, bytes] = field(default_factory=dict)
    expected_stdout: str | None = None
    expected_in_inputs: bool = False


NOTES_BEFORE = b"# Notes\n\nAlpha paragraph.\n\nBeta paragraph.\n\nGamma paragraph.\n"
NOTES_AFTER = b"# Notes\n\nAlpha paragraph.\n\nBeta paragraph, revised.\n\nGamma paragraph.\n"
FRONT_BEFORE = b'+++\ntitle = "Doc"\n[release]\nchannel = "beta"\n+++\n\nBody text here.\n\nMore body.\n'
FRONT_AFTER = b'+++\ntitle = "Doc"\n[release]\nchannel = "stable"\n+++\n\nBody text here.\n\nMore body.\n'
TABLE = b"Name\tState\nalpha\tdone\nbeta\tpending\n"
ITEMS = b'{"items":[{"name":"a","count":1},{"name":"b","count":2}],"total":3.5,"ok":true,"note":null}'
NOTE_LINE = b"Beta paragraph, revised."
BLANK_BEFORE = b"# T\n\nAlpha line.\n\n# Changelog\n"
BLANK_AFTER = b"# T\n\nAlpha line, edited.\n# Changelog\n"

SPECS = [
    Spec("S1", "file_contents", {"s1.md": NOTES_BEFORE}, NOTES_AFTER, scorer_policy(compare_block_text=True),
         support={"s1_support.md": b"# Support\n\nreference text\n"}),
    Spec("S2", "json_envelope", {"s2.md": b"# Input\n"}, ITEMS, scorer_policy("structural", json_canonical=True)),
    Spec("S3", "stdout_text", {"s3.md": b"| Name | State |\n"}, TABLE, scorer_policy("raw_bytes")),
    Spec("S4", "stdout_and_file", {"s4.md": NOTES_BEFORE}, NOTES_BEFORE, scorer_policy("raw_bytes"),
         expected_stdout="UNCLEAR", expected_in_inputs=True),
    Spec("S5", "file_contents", {"s5.md": FRONT_BEFORE}, FRONT_AFTER,
         scorer_policy("structural", compare_frontmatter_json=True)),
    Spec("S6", "json_envelope", {"s6.md": b"# Input\n"},
         b'[{"id":"x","line":3,"extra":"dropped"},{"id":"y","line":9,"extra":"dropped"}]',
         scorer_policy("structural", json_canonical=True, json_required_keys=["id", "line"])),
]
IDS = [item.id for item in SPECS]


def write_world(root: Path, specs: list[Spec]) -> Path:
    root = root.resolve()
    rows = []
    for item in specs:
        for name, content in {**item.inputs, **item.support}.items():
            (root / "bench/inputs").mkdir(parents=True, exist_ok=True)
            (root / "bench/inputs" / name).write_bytes(content)
        if item.expected_in_inputs:
            expected_ref = f"bench/inputs/{next(iter(item.inputs))}"
        else:
            expected_ref = f"bench/expected/{item.id}.out"
            (root / "bench/expected").mkdir(parents=True, exist_ok=True)
            (root / expected_ref).write_bytes(item.expected)
        row = {"id": item.id, "description": "synthetic", "provenance": "synthetic",
               "input_files": [f"bench/inputs/{name}" for name in item.inputs], "expected_output": expected_ref,
               "expected_artifact": item.artifact, "difficulty": "synthetic", "scorer": asdict(item.scorer)}
        if item.support:
            row["support_files"] = [f"bench/inputs/{name}" for name in item.support]
        if item.expected_stdout is not None:
            row["expected_stdout"] = item.expected_stdout
        rows.append(row)
    (root / "bench/tasks").mkdir(parents=True, exist_ok=True)
    (root / "bench/tasks/tasks.json").write_text(json.dumps(rows))
    return root


def committed_world(root: Path, specs: list[Spec] = SPECS, edit: Callable[[Path], None] | None = None) -> Path:
    """A synthetic corpus committed to a fresh repository; ``edit`` changes it first."""
    root = write_world(root, specs)
    if edit is not None:
        edit(root)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    commit_synthetic_corpus(root)
    return root


def with_registry(change: Callable[[list], object]) -> Callable[[Path], None]:
    """An edit that replaces the registry with what ``change`` makes of its rows."""
    def edit(root: Path) -> None:
        path = root / "bench/tasks/tasks.json"
        path.write_text(json.dumps(change(json.loads(path.read_text()))))
    return edit


def first_row(**changes: object) -> Callable[[list], list]:
    return lambda rows: [{**rows[0], **changes}, *rows[1:]]


@pytest.fixture
def world(tmp_path: Path) -> Path:
    return committed_world(tmp_path / "world")


@pytest.fixture(scope="module")
def clean_audit(tmp_path_factory: pytest.TempPathFactory) -> tuple[audit_module.Report, list[bytes]]:
    return audit(committed_world(tmp_path_factory.mktemp("clean") / "world"), IDS)


def run_audit(root: Path, ids: list[str], commit: str | None = None) -> audit_module.Report:
    return audit(root, ids, commit=commit)[0]


def verdicts(entry: audit_module.Entry) -> dict[str, str]:
    return {name: check["verdict"] for name, check in entry["checks"].items()}


def tree_digest(root: Path) -> dict[str, str]:
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file() and ".git" not in path.parts}


def accepts_everything(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    return Grade("pass", "file_match")


def rejects_everything(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    return Grade("fail", "file_mismatch")


def raises_always(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    raise RuntimeError("synthetic grader defect")


def raises_unexpectedly(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    raise KeyError(SENTINEL)


def line_count_only(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    """Judges only how many lines come back, so wrong values and stray edits pass."""
    payload = actual_file if actual_file is not None else final_text
    return Grade("pass" if len(payload.splitlines()) == len(expected.splitlines()) else "fail", "file_match")


def unchanged_passes(original: bytes):
    """Delegates to the real grader but also passes an untouched input."""
    def grader(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
        if actual_file == original:
            return Grade("pass", "file_match")
        return grade_submission(policy, artifact=artifact, final_text=final_text, actual_file=actual_file,
                                expected=expected, expected_stdout=expected_stdout)
    return grader


def target_line_only(marker: bytes):
    """Compares only the line the contract changes and ignores the rest of the file."""
    def grader(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
        def target(data: bytes) -> list[bytes]:
            return [line.rstrip(b"\r\n") for line in data.splitlines() if marker in line]
        return Grade("pass" if target(actual_file) == target(expected) else "fail", "file_match")
    return grader


def crashes_on_unrequested_key(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    """Cannot grade the one probe whose answer carries an extra key."""
    if b"unrequested" in final_text:
        raise RuntimeError("synthetic grader defect")
    return grade_submission(policy, artifact=artifact, final_text=final_text, actual_file=actual_file,
                            expected=expected, expected_stdout=expected_stdout)


def ignoring_blank_lines(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    """A byte-level grader that wrongly skips blank lines."""
    def kept(data: bytes) -> list[bytes]:
        return [line.rstrip() for line in data.splitlines() if line.strip()]
    return Grade("pass" if kept(actual_file) == kept(expected) else "fail", "file_match")


def echoing_grader(policy, *, artifact, final_text, actual_file, expected, expected_stdout=None):
    """A defective grader whose reason carries the expected text."""
    return Grade("fail", "mismatch " + expected.decode("utf-8", "replace") + " " + (expected_stdout or b"").decode())


def audited(root: Path, patch: pytest.MonkeyPatch, grader: Callable[..., Grade], task: str = "S1") -> audit_module.Entry:
    """The entry for one task of a fresh synthetic world, graded by ``grader``."""
    patch.setattr(harness, "grade_submission", grader)
    return run_audit(committed_world(root), [task])["tasks"][0]


def blank_layout_world(root: Path, task_id: str, policy: StructuralDiffPolicy | None = None) -> Path:
    return committed_world(root, [Spec(task_id, "file_contents", {"m.md": BLANK_BEFORE}, BLANK_AFTER,
                                       policy or scorer_policy(compare_block_text=True))])


def leaky_world(root: Path) -> Path:
    return committed_world(root, [
        Spec("L1", "file_contents", {"l1.md": b"# Title\n\nbefore\n"}, ("# Title\n\n%s\n" % SENTINEL).encode(), scorer_policy("raw_bytes")),
        Spec("L2", "json_envelope", {"l2.md": b"# Input\n"}, json.dumps({"phrase": SENTINEL, "count": 2}).encode(),
             scorer_policy("structural", json_canonical=True)),
        Spec("L3", "stdout_text", {"l3.md": b"# Input\n"}, (SENTINEL + "\n").encode(), scorer_policy("raw_bytes")),
        Spec("L4", "stdout_and_file", {"l4.md": b"# Input\n"}, b"# Input\n", scorer_policy("raw_bytes"),
             expected_stdout=SENTINEL, expected_in_inputs=True)])


def carries_sentinel(text: str) -> bool:
    """Whether the text holds the sentinel as written or as JSON escapes it."""
    return SENTINEL in text or json.dumps(SENTINEL)[1:-1] in text


def test_real_grader_rejects_every_wrong_artifact_on_synthetic_tasks(clean_audit) -> None:
    report, _ = clean_audit
    summary = report["summary"]
    assert summary["weaknesses"] == [] and summary["incomplete"] == [] and summary["not_observed"] == []
    assert summary["exit_code"] == 0 and summary["tasks"] == len(SPECS) and summary["clean"] == len(SPECS)
    for entry in report["tasks"]:
        assert set(verdicts(entry).values()) <= {"ok", "not_required"}, entry
        assert entry["checks"]["oracle"]["grades"] == {"pass": 1}
        for name in ("wrong", "no_submission", "outside_region"):
            assert entry["checks"][name]["probes"] >= 1
            assert set(entry["checks"][name]["grades"]) == {"fail"} or name == "outside_region"


def test_capture_limits_come_from_the_files_staged_but_not_read_back(clean_audit) -> None:
    report, _ = clean_audit
    limits = {(item["task"], item["limit"]) for item in report["summary"]["limits"]}
    # Answer-only kinds read no file back; a support file is never read back either.
    assert {("S1", "workspace_not_inspected"), ("S2", "workspace_not_inspected"), ("S3", "workspace_not_inspected"),
            ("S6", "workspace_not_inspected"), ("S6", "extra_keys_projected_out")} <= limits
    assert not any(task in ("S4", "S5") for task, _ in limits)
    entries = {entry["task"]: entry for entry in report["tasks"]}
    assert entries["S1"]["coverage"]["staged_files"] == 2 and entries["S1"]["coverage"]["captured_files"] == 1
    assert entries["S2"]["coverage"]["captured_files"] == 0
    assert entries["S1"]["checks"]["outside_region"]["limits"] == [
        {"probe": "staged_file:1", "limit": "workspace_not_inspected"}]


def test_a_task_whose_correct_outcome_leaves_the_input_unchanged_keeps_its_no_submission_check(clean_audit) -> None:
    entry = {entry["task"]: entry for entry in clean_audit[0]["tasks"]}["S4"]
    assert "oracle_leaves_input_unchanged" in entry["notes"]
    assert "no_submission_differs_by_response_only" in entry["notes"]
    assert entry["checks"]["no_submission"]["verdict"] == "ok"
    assert entry["checks"]["no_submission"]["grades"] == {"fail": 2}


def test_no_submission_is_not_required_when_nothing_is_the_correct_answer(tmp_path: Path) -> None:
    root = committed_world(tmp_path, [Spec("N1", "stdout_and_file", {"n1.md": NOTES_BEFORE}, NOTES_BEFORE,
        scorer_policy("raw_bytes"), expected_stdout="", expected_in_inputs=True)])
    entry = run_audit(root, ["N1"])["tasks"][0]
    assert entry["checks"]["no_submission"]["verdict"] == "not_required"
    assert entry["checks"]["wrong"]["verdict"] == "ok" and entry["checks"]["outside_region"]["verdict"] == "ok"


def test_an_empty_oracle_gives_nothing_to_corrupt_and_is_not_a_green_pass(tmp_path: Path) -> None:
    root = committed_world(tmp_path, [Spec("E1", "json_envelope", {"e1.md": b"# Input\n"}, b"[]",
        scorer_policy("structural", json_canonical=True))])
    report = run_audit(root, ["E1"])
    assert report["tasks"][0]["checks"]["wrong"]["verdict"] == "not_derivable"
    assert report["summary"]["incomplete"] == [{"task": "E1", "check": "wrong", "reason": "not_derivable"}]
    assert report["summary"]["exit_code"] == 2


def test_the_report_names_the_commit_and_the_identities_the_experiment_record_uses(clean_audit, tmp_path: Path) -> None:
    report, _ = clean_audit
    task, fixtures, expected = synthetic_task(tmp_path.resolve())
    recorded = harness.prepare_agent(task, fixture_root=fixtures, expected_root=expected, command=python_command("pass"),
                                     results_dir=tmp_path / "receipt").spec
    identity = report["identity"]
    assert (identity["harness_sha256"], identity["grader_sha256"], identity["dependency_lock_sha256"]) == (
        recorded.harness_sha256, recorded.grader_sha256, recorded.dependency_lock_sha256)
    assert identity["grader_version"] == recorded.grader_version and len(identity["commit"]) == 40


def test_the_projection_holds_verdicts_and_counts_but_no_probe_detail(clean_audit) -> None:
    report, golds = clean_audit
    view = project(report)
    assert view["exit_code"] == 0 and view["commit"] == report["identity"]["commit"]
    assert view["counts"] == {"tasks": 6, "clean": 6, "weak": 0, "not_observed": 0, "incomplete": 0}
    assert [row["task"] for row in view["tasks"]] == IDS
    assert view["tasks"][0] == {"task": "S1", "artifact": "file_contents", "oracle": "ok", "wrong": "ok",
                                "no_submission": "ok", "outside_region": "ok"}
    text = render(view, golds)
    assert not any(word in text for word in ("probe", "revert", "alter_line", "reasons", "coverage", "hunks"))


@pytest.mark.parametrize("task", IDS)
def test_a_grader_that_accepts_everything_fails_every_rejection_check(task: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = verdicts(audited(tmp_path, monkeypatch, accepts_everything, task))
    assert found["oracle"] == "ok"
    assert {found[name] for name in ("wrong", "no_submission", "outside_region")} == {"weak"}, found


def test_a_grader_that_rejects_the_oracle_is_a_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for number, (grader, problem) in enumerate(((rejects_everything, "rejected"), (raises_always, "ungraded"))):
        check = audited(tmp_path / str(number), monkeypatch, grader)["checks"]["oracle"]
        assert check["verdict"] == "weak" and check["problems"][0]["problem"] == problem


def test_a_grader_that_cannot_grade_a_wrong_artifact_is_not_a_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrong = audited(tmp_path, monkeypatch, raises_always)["checks"]["wrong"]
    assert wrong["verdict"] == "weak" and {item["problem"] for item in wrong["problems"]} == {"ungraded"}
    assert wrong["reasons"] == {"grader_unavailable": wrong["probes"]}


def test_a_grader_that_raises_something_unforeseen_is_reported_by_a_fixed_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = audited(tmp_path, monkeypatch, raises_unexpectedly)
    assert entry["checks"]["oracle"]["reasons"] == {"grader_raised": 1} and entry["checks"]["oracle"]["verdict"] == "weak"
    assert not carries_sentinel(canonical_json(entry))


def test_a_grader_that_compares_only_a_line_count_accepts_wrong_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = verdicts(audited(tmp_path, monkeypatch, line_count_only))
    # An untouched input has the same line count as the expected file, so it passes too.
    assert {found[name] for name in ("wrong", "no_submission", "outside_region")} == {"weak"}


def test_the_labels_of_a_missed_probe_name_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checks = audited(tmp_path / "a", monkeypatch, unchanged_passes(NOTES_BEFORE))["checks"]
    assert checks["no_submission"]["problems"] == [{"probe": "unchanged_input", "problem": "accepted"}]
    checks = audited(tmp_path / "b", monkeypatch, target_line_only(NOTE_LINE))["checks"]
    probes = {item["probe"] for item in checks["outside_region"]["problems"]}
    assert {"alter_line:document:1", "alter_line:document:3", "alter_line:document:7", "delete_line:3",
            "append_stray_line"} <= probes and "emptied_file" not in probes


def test_frontmatter_and_body_are_probed_as_separate_untouched_regions(world: Path) -> None:
    rows = json.loads((world / "bench/tasks/tasks.json").read_text())
    task = harness.tasks_from_registry(rows, ["S5"])["S5"]
    labels = [probe.label for probe in derive(task, {task.input_files[0]: FRONT_BEFORE}, FRONT_AFTER, None).outside_region]
    assert {"alter_line:frontmatter:2", "alter_line:frontmatter:3", "alter_line:body:7", "alter_line:body:9"} <= set(labels)
    assert not any(label.startswith("alter_line:document") for label in labels)


def test_a_probe_the_grader_cannot_grade_stays_a_problem_even_where_it_documents_a_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    check = audited(tmp_path, monkeypatch, crashes_on_unrequested_key, "S6")["checks"]["outside_region"]
    assert check["verdict"] == "weak" and check["problems"] == [{"probe": "extra_key", "problem": "ungraded"}]
    assert all(item["probe"] != "extra_key" for item in check.get("limits", []))


def test_blank_lines_beside_an_edit_are_judged_by_the_layout_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_module, "LAYOUT_DISPOSITIONS", {"L1": "required", "L2": "unconstrained"})
    found = {task: run_audit(blank_layout_world(tmp_path / task, task), [task]) for task in ("L1", "L2", "L3")}
    required, unconstrained, undisposed = (found[task]["tasks"][0]["checks"]["wrong"] for task in ("L1", "L2", "L3"))
    assert required["verdict"] == "weak" and [item["probe"] for item in required["problems"]] == ["restore_blank_layout:0"]
    assert found["L1"]["summary"]["exit_code"] == 1
    assert unconstrained["verdict"] == "ok" and unconstrained["limits"] == [
        {"probe": "restore_blank_layout:0", "limit": "blank_layout_unconstrained"}]
    assert found["L2"]["summary"]["exit_code"] == 0 and found["L2"]["summary"]["not_observed"] == []
    assert undisposed["verdict"] == "not_observed" and found["L3"]["summary"]["exit_code"] == 0
    assert found["L3"]["summary"]["not_observed"] == [{"task": "L3", "check": "wrong", "labels": ["restore_blank_layout:0"]}]
    assert found["L3"]["summary"]["clean"] == 0 and project(found["L3"])["counts"]["not_observed"] == 1
    assert found["L1"]["layout_dispositions"] == {"L1": "required", "L2": "unconstrained"}


def test_blank_lines_are_a_weakness_where_the_policy_compares_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = blank_layout_world(tmp_path, "M2", scorer_policy("raw_bytes"))
    assert run_audit(root, ["M2"])["summary"]["weaknesses"] == []
    monkeypatch.setattr(harness, "grade_submission", ignoring_blank_lines)
    wrong = run_audit(root, ["M2"])["tasks"][0]["checks"]["wrong"]
    assert wrong["verdict"] == "weak" and [item["probe"] for item in wrong["problems"]] == ["restore_blank_layout:0"]


def test_a_requirement_made_only_of_blank_lines_cannot_be_told_from_doing_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit_module, "LAYOUT_DISPOSITIONS", {"B1": "unconstrained"})
    root = committed_world(tmp_path, [Spec("B1", "file_contents", {"b1.md": b"# Notes\n\nAlpha paragraph.\n\n\nBeta paragraph.\n"},
        b"# Notes\n\nAlpha paragraph.\n\nBeta paragraph.\n", scorer_policy(compare_block_text=True))])
    report = run_audit(root, ["B1"])
    checks = report["tasks"][0]["checks"]
    assert checks["wrong"]["limits"] == [{"probe": "revert_hunk:0:blank_only", "limit": "blank_layout_unconstrained"}]
    assert checks["no_submission"]["verdict"] == "weak" and report["summary"]["exit_code"] == 1


def test_a_partly_kept_deletion_is_caught_only_where_the_grader_looks(tmp_path: Path) -> None:
    root = committed_world(tmp_path, [Spec("D1", "file_contents", {"d1.md": b"# Title\n\n## Notes\n\nnote text\n\n## Keep\n\nkeep text\n"},
        b"# Title\n\n## Keep\n\nkeep text\n", scorer_policy(compare_heading_tree=True))])
    wrong = run_audit(root, ["D1"])["tasks"][0]["checks"]["wrong"]
    assert wrong["verdict"] == "weak" and [item["probe"] for item in wrong["problems"]] == ["restore_last_line:0"]


def parsed_block_core_tasks() -> set[str]:
    """Ids of the real core tasks whose file grader ignores blank lines between blocks.
    Only ids, artifact kinds and policy flags are read from the registry."""
    rows = json.loads((Path(harness.__file__).resolve().parent / "tasks/tasks.json").read_bytes())
    projected = [(row["id"], row["expected_artifact"], row["scorer"]) for row in rows]
    return {task for task, artifact, policy in projected
            if task in CORE_TASK_IDS and artifact in harness.CAPTURED_ARTIFACTS and policy["kind"] != "raw_bytes"
            and any(policy[flag] for flag in ("compare_heading_tree", "compare_block_order", "compare_block_text",
                                              "compare_link_destinations"))}


def test_every_parsed_block_core_task_has_a_layout_disposition() -> None:
    table = audit_module.LAYOUT_DISPOSITIONS
    assert parsed_block_core_tasks() and parsed_block_core_tasks() <= set(table) <= set(CORE_TASK_IDS)
    assert set(table.values()) == {"required", "unconstrained"}


def corrupt_expected_utf8(root: Path) -> None:
    (root / "bench/expected/S1.out").write_bytes(b"\xff\xfe broken")


def corrupt_expected_json(root: Path) -> None:
    (root / "bench/expected/S2.out").write_bytes(b'{"items": [')


def corrupt_expected_frontmatter(root: Path) -> None:
    (root / "bench/expected/S5.out").write_bytes(b"no frontmatter here\n")


def remove_expected(root: Path) -> None:
    (root / "bench/expected/S3.out").unlink()


def remove_input(root: Path) -> None:
    (root / "bench/inputs/s1.md").unlink()


def symlink_expected(root: Path) -> None:
    target = root / "bench/expected/S3.out"
    target.rename(root / "bench/expected/S3.real")
    target.symlink_to(root / "bench/expected/S3.real")


@pytest.mark.parametrize("corrupt,task_id,reason", [
    (corrupt_expected_utf8, "S1", "expected_invalid"),
    (corrupt_expected_json, "S2", "expected_invalid"),
    (corrupt_expected_frontmatter, "S5", "expected_invalid"),
    (remove_expected, "S3", "fixture_unreadable"),
    (remove_input, "S1", "fixture_unreadable"),
    (symlink_expected, "S3", "fixture_unreadable"),
], ids=lambda value: getattr(value, "__name__", value))
def test_a_corrupted_fixture_is_red_and_does_not_hide_the_other_tasks(tmp_path: Path, corrupt, task_id: str, reason: str) -> None:
    report = run_audit(committed_world(tmp_path, edit=corrupt), IDS)
    entries = {entry["task"]: entry for entry in report["tasks"]}
    assert entries[task_id]["error"] == reason
    assert report["summary"]["incomplete"] == [{"task": task_id, "reason": reason}]
    assert report["summary"]["exit_code"] == 2
    assert all("error" not in entry for name, entry in entries.items() if name != task_id)


def test_a_registry_that_contradicts_the_artifact_kind_is_red(tmp_path: Path) -> None:
    report = run_audit(committed_world(tmp_path, edit=with_registry(first_row(expected_stdout="unexpected"))), ["S1"])
    assert report["tasks"][0]["error"] == "expected_invalid" and report["summary"]["exit_code"] == 2


@pytest.mark.parametrize("change,code", [
    pytest.param(lambda rows: {"not": "an array"}, "registry_not_an_array", id="not an array"),
    pytest.param(lambda rows: [*rows, 5], "invalid_task_identity", id="row without identity"),
    pytest.param(lambda rows: [*rows, dict(rows[0])], "duplicate_task", id="duplicate id"),
    pytest.param(lambda rows: [{key: value for key, value in rows[0].items() if key != "scorer"}, *rows[1:]],
                 "task_shape_invalid", id="missing field"),
    pytest.param(first_row(input_files="not a list"), "task_shape_invalid", id="invalid field"),
    pytest.param(lambda rows: first_row(scorer={**rows[0]["scorer"], "kind": "bogus"})(rows), "answer_policy_invalid",
                 id="invalid policy"),
    pytest.param(lambda rows: first_row(input_files=[rows[1]["expected_output"]])(rows),
                 "worker_reference_aliases_expected_answer", id="alias of an expected answer"),
])
def test_a_registry_that_breaks_the_task_contract_gives_a_specific_code(tmp_path: Path, change, code: str) -> None:
    with pytest.raises(AuditError) as caught:
        run_audit(committed_world(tmp_path, edit=with_registry(change)), IDS)
    assert caught.value.reason_code == code and isinstance(caught.value, ValueError)


def test_a_missing_task_or_unreadable_registry_refuses_the_audit(world: Path, tmp_path: Path) -> None:
    with pytest.raises(AuditError) as missing:
        run_audit(world, ["S1", "S9"])
    assert missing.value.reason_code == "task_missing_from_registry"
    malformed = committed_world(tmp_path / "malformed", edit=lambda root: (root / "bench/tasks/tasks.json").write_text("[not json"))
    with pytest.raises(AuditError) as caught:
        run_audit(malformed, ["S1"])
    assert caught.value.reason_code == "registry_malformed"
    unreadable = committed_world(tmp_path / "unreadable", edit=lambda root: (root / "bench/tasks/tasks.json").unlink())
    with pytest.raises(AuditError) as caught:
        run_audit(unreadable, ["S1"])
    assert caught.value.reason_code == "registry_unreadable"


def test_report_text_holds_no_expected_text_even_from_a_grader_that_echoes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = leaky_world(tmp_path)
    for grader in (grade_submission, echoing_grader):
        monkeypatch.setattr(harness, "grade_submission", grader)
        report, golds = audit(root, ["L1", "L2", "L3", "L4"])
        for text in (render(report, golds), render(project(report), golds)):
            assert not carries_sentinel(text)
    assert golds and any(SENTINEL.encode() in gold for gold in golds)
    assert "unrecognized_reason" in canonical_json(report)


def test_the_audit_leaves_the_source_tree_and_scratch_untouched(world: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = tree_digest(world)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    run_audit(world, IDS)
    assert tree_digest(world) == before and list(scratch.iterdir()) == []


def names_used(path: Path) -> set[str]:
    return {node.id for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Name)}


def calls(path: Path, name: str) -> list[ast.Call]:
    return [node for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name]


def function_node(path: Path, name: str) -> ast.FunctionDef:
    return next(node for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.FunctionDef) and node.name == name)


def reason_constants(node: ast.AST) -> set[str]:
    """The string literals a grade reason is built from, leaving out any comparison inside it."""
    if isinstance(node, ast.Compare):
        return set()
    found = {node.value} if isinstance(node, ast.Constant) and isinstance(node.value, str) else set()
    return found.union(*(reason_constants(child) for child in ast.iter_child_nodes(node)))


def raised_codes(path: Path, functions: list[str]) -> set[str]:
    return {node.exc.args[0].value for name in functions for node in ast.walk(function_node(path, name))
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and getattr(node.exc.func, "id", "") == "ValueError"
            and node.exc.args and isinstance(node.exc.args[0], ast.Constant)}


def test_the_harness_calls_the_grader_from_exactly_one_place() -> None:
    harness_source = Path(harness.__file__)
    sites = calls(harness_source, "grade_submission")
    capture = function_node(harness_source, "capture_and_grade")
    assert len(sites) == 1 and capture.lineno <= sites[0].lineno <= capture.end_lineno
    assert "grade_submission" not in names_used(Path(audit_module.__file__))
    assert not calls(Path(audit_module.__file__), "score_task")


def test_every_reason_a_grade_can_carry_is_in_the_audit_vocabulary() -> None:
    scorer_source = Path(neutral_scorer.__file__)
    fragments = {",", "_mismatch", "invalid_submission:", "stdout_and_file_mismatch:"}
    literals = set().union(*(reason_constants(call.args[1]) for call in calls(scorer_source, "Grade")))
    assert literals - fragments == audit_module.SCORER_REASONS
    functions = ["_decode_json", "parse_json_submission", "_semantic_answer", "_project_keys", "grade_json"]
    assert raised_codes(scorer_source, functions) == audit_module.SUBMISSION_CODES
    unavailable = [call.args[1].value for call in calls(Path(harness.__file__), "Grade")
                   if isinstance(call.args[0], ast.Constant) and call.args[0].value == "unavailable"]
    assert set(unavailable) == audit_module.HARNESS_REASONS


def test_every_error_code_the_audit_can_print_is_in_its_vocabulary() -> None:
    audit_source = Path(audit_module.__file__)
    literals = {call.args[0].value for call in calls(audit_source, "AuditError") if isinstance(call.args[0], ast.Constant)}
    literals |= {value.value for node in ast.walk(ast.parse(audit_source.read_text())) if isinstance(node, ast.Dict)
                 for key, value in zip(node.keys, node.values)
                 if isinstance(key, ast.Constant) and key.value == "error" and isinstance(value, ast.Constant)}
    registry = {call.args[0].value for call in calls(Path(harness.__file__), "RegistryError")}
    assert audit_module.ERROR_CODES == literals | registry


@pytest.mark.parametrize("reason,closed", [
    pytest.param("file_match", True, id="plain reason"),
    pytest.param("heading_tree,block_text_mismatch", True, id="joined comparisons"),
    pytest.param("invalid_submission:invalid_json", True, id="submission code"),
    pytest.param("stdout_and_file_mismatch:stdout_mismatch", True, id="text and file, text"),
    pytest.param("stdout_and_file_mismatch:block_order_mismatch", True, id="text and file, file"),
    pytest.param("grader_unavailable", True, id="harness reason"),
    pytest.param("grader_raised", True, id="audit reason"),
    pytest.param("invalid_submission:" + SENTINEL, False, id="submission text"),
    pytest.param("stdout_and_file_mismatch:" + SENTINEL, False, id="text and file text"),
    pytest.param("mismatch " + SENTINEL, False, id="free text"),
    pytest.param("heading_tree," + SENTINEL + "_mismatch", False, id="comparison text"),
    pytest.param("_mismatch", False, id="empty comparison"),
    pytest.param("stdout_and_file_mismatch:invalid_submission:invalid_json", False, id="nested code"),
    pytest.param(None, False, id="no reason"),
    pytest.param(7, False, id="number")])
def test_a_reason_outside_the_scorer_vocabulary_becomes_a_fixed_placeholder(reason: object, closed: bool) -> None:
    assert (closed_reason(reason) == reason) is closed
    assert closed or closed_reason(reason) == "unrecognized_reason"


def poisoned_documents(report: audit_module.Report) -> dict[str, dict]:
    """Copies of a report, each with one word outside the vocabulary."""
    def edited(change: Callable[[dict], None]) -> dict:
        copy = json.loads(canonical_json(report))
        change(copy["tasks"][0])
        return copy
    return {
        "label": edited(lambda task: task["checks"]["wrong"].update(limits=[{"probe": "poisoned label", "limit": "workspace_not_inspected"}])),
        "limit": edited(lambda task: task["checks"]["wrong"].update(limits=[{"probe": "staged_file:1", "limit": "poisoned"}])),
        "reason": edited(lambda task: task["checks"]["wrong"]["reasons"].update({"poisoned reason": 1})),
        "verdict": edited(lambda task: task["checks"]["wrong"].update(verdict="poisoned")),
        "artifact": edited(lambda task: task.update(artifact="poisoned")),
        "task": edited(lambda task: task.update(task="bad id")),
        "field": edited(lambda task: task.update(details=1)),
        "note": edited(lambda task: task.update(notes=["poisoned"]))}


def test_a_report_with_a_word_outside_the_vocabulary_is_withheld(clean_audit) -> None:
    report, golds = clean_audit
    assert render(report, golds)
    for name, copy in poisoned_documents(report).items():
        with pytest.raises(AuditError) as caught:
            render(copy, golds)
        assert caught.value.reason_code == "report_outside_vocabulary", name


def test_probe_labels_are_fixed_templates_with_integers() -> None:
    assert all(valid_label(label) for label in ("oracle", "revert_hunk:12:blank_only", "alter_line:body:7", "file.delete_line:3",
                                                "response.corrupt_text:last", "unchanged_input.empty_response", "staged_file:1"))
    assert not any(valid_label(label) for label in ("revert_hunk:x", "alter_line:cell:7", "delete_line:", SENTINEL, "oracle extra"))


def test_a_report_that_contains_expected_text_is_withheld() -> None:
    golds = [("line one\n%s\nline three\n" % SENTINEL).encode()]
    with pytest.raises(AuditError) as caught:
        audit_module._check_report_leak(canonical_json({"tasks": [{"reason": SENTINEL}]}), golds)
    assert caught.value.reason_code == "report_contains_expected_text"
    audit_module._check_report_leak(canonical_json({"tasks": [{"reason": "json_match"}]}), golds)


def entry(task: str, **verdict: str) -> audit_module.Entry:
    checks: dict[str, audit_module.Check] = {name: {"verdict": "ok"} for name in audit_module.CHECKS}
    for name, value in verdict.items():
        checks[name] = {"verdict": value, "problems": [{"probe": "p", "problem": "accepted"}]}
    return {"task": task, "artifact": "file_contents", "checks": checks}


@pytest.mark.parametrize("entries,code", [
    ([entry("A")], 0),
    ([entry("A", wrong="weak")], 1),
    ([entry("A", outside_region="weak"), {"task": "B", "error": "expected_invalid"}], 1),
    ([entry("A"), {"task": "B", "error": "expected_invalid"}], 2),
    ([entry("A", wrong="not_derivable")], 2),
    ([entry("A", no_submission="not_required")], 0),
    ([entry("A", wrong="not_observed")], 0),
])
def test_exit_status_orders_findings_before_an_unfinished_audit(entries: list, code: int) -> None:
    assert _summarize(entries)["exit_code"] == code


def run_cli(*args: str) -> tuple[int, dict[str, object]]:
    done = subprocess.run([sys.executable, "-I", "-B", str(Path(audit_module.__file__)), *args],
                          capture_output=True, text=True, timeout=300)
    return done.returncode, json.loads(done.stdout)


def test_command_line_prints_the_projection_and_saves_the_full_report(world: Path, tmp_path: Path) -> None:
    output = tmp_path / "out"
    code, printed = run_cli("--root", str(world), "--tasks", "S1,S2,S3", "--output-dir", str(output))
    saved = Path(printed.pop("report_file"))
    assert code == 0 and printed["exit_code"] == 0 and saved.parent == output
    assert [row["task"] for row in printed["tasks"]] == ["S1", "S2", "S3"]
    assert printed["commit"][:12] in saved.name and "probe" not in json.dumps(printed)
    full = json.loads(saved.read_text())
    assert full["summary"]["exit_code"] == 0 and full["tasks"][0]["checks"]["wrong"]["probes"] > 1
    assert saved.stat().st_mode & 0o777 == 0o600
    again, _ = run_cli("--root", str(world), "--tasks", "S1", "--output-dir", str(output))
    assert again == 0 and len(list(output.iterdir())) == 2


def test_command_line_exit_status_follows_the_findings_and_the_unfinished_tasks(tmp_path: Path) -> None:
    root = committed_world(tmp_path / "bad", edit=corrupt_expected_utf8)
    code, printed = run_cli("--root", str(root), "--tasks", "S1,S2", "--output-dir", str(tmp_path / "out"))
    assert code == 2 and printed["exit_code"] == 2 and printed["tasks"][0] == {"task": "S1", "artifact": "file_contents", "error": "expected_invalid"}
    assert printed["counts"] == {"tasks": 2, "clean": 1, "weak": 0, "not_observed": 0, "incomplete": 1}


def test_command_line_refuses_an_unreadable_root_an_unknown_task_and_an_unwritable_output(world: Path, tmp_path: Path) -> None:
    out = ("--output-dir", str(tmp_path / "out"))
    assert run_cli("--root", str(tmp_path / "absent"), *out) == (2, {
        "schema": audit_module.SCHEMA, "exit_code": 2, "state": "invalid", "error": "commit_unverified"})
    code, printed = run_cli("--root", str(world), "--tasks", "S1,Q9", *out)
    assert code == 2 and printed["error"] == "task_missing_from_registry"
    occupied = tmp_path / "occupied"
    occupied.write_text("a file, not a directory")
    code, printed = run_cli("--root", str(world), "--tasks", "S1", "--output-dir", str(occupied))
    assert code == 2 and printed["error"] == "report_unwritable"


def test_a_crash_inside_the_audit_prints_a_fixed_code_only(world: Path, monkeypatch: pytest.MonkeyPatch,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    def crashes(*args: object, **kwargs: object) -> None:
        raise ValueError("fixture text " + SENTINEL)
    monkeypatch.setattr(audit_module, "audit", crashes)
    assert audit_module.main(["--root", str(world)]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"error": "audit_crashed", "exit_code": 2, "schema": audit_module.SCHEMA, "state": "invalid"}
    assert SENTINEL not in captured.out + captured.err


def test_an_unexpected_exception_in_one_task_leaves_the_others_audited(world: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = audit_module.derive

    def crashes_on_s2(task, *args: object, **kwargs: object):
        if task.id == "S2":
            raise KeyError(SENTINEL)
        return original(task, *args, **kwargs)
    monkeypatch.setattr(audit_module, "derive", crashes_on_s2)
    report = run_audit(world, ["S1", "S2", "S3"])
    assert [item.get("error") for item in report["tasks"]] == [None, "audit_raised", None]
    assert not carries_sentinel(canonical_json(report)) and report["summary"]["exit_code"] == 2


@pytest.mark.parametrize("line,flipped", [
    (b"Beta item.\n", b"Beta iten.\n"), (b"Zebra\n", b"Zebrb\n"), (b"count 9\r\n", b"count 0\r\n"),
    (b"az\n", b"aa\n"), (b"---\n", None), (b"\n", None), (b"Ab\xc3\xa9\n", b"Ac\xc3\xa9\n")])
def test_flip_changes_the_last_letter_or_digit_and_keeps_the_syntax(line: bytes, flipped: bytes | None) -> None:
    assert flip_last_alnum(line) == flipped


def test_spread_is_exhaustive_under_the_cap_and_even_over_it() -> None:
    assert _spread(3, 40) == [0, 1, 2]
    picked = _spread(100, 40)
    assert len(picked) == 40 and picked[0] == 0 and picked[-1] < 100 and picked == sorted(set(picked))


def payloads(probes: list[audit_module.Probe]) -> dict[str, bytes]:
    assert all(valid_label(probe.label) for probe in probes)
    return {probe.label: probe.submission.file if probe.submission.file is not None else probe.submission.final_text
            for probe in probes}


def test_file_probes_undo_corrupt_and_touch_only_what_they_name() -> None:
    source = b"# T\n\nkeep one\n\nold line\n\nkeep two\n\nkeep three\n"
    expected = b"# T\n\nkeep one\n\nnew line\n\nkeep two\n\nkeep three\n"
    wrong, outside, coverage = _file_probes(source, expected, scorer_policy("raw_bytes"), "", lambda data: Submission(b"", data))
    found, edits = payloads(wrong), payloads(outside)
    assert found["revert_hunk:0"] == source
    assert found["corrupt_hunk:0"] == expected.replace(b"new line", b"new linf")
    assert "revert_line:0:0" not in found, "a probe equal to an earlier one is not repeated"
    assert edits["alter_line:document:1"] == expected.replace(b"# T", b"# U")
    assert edits["alter_line:document:9"] == expected.replace(b"keep three", b"keep thref")
    assert edits["delete_line:7"] == expected.replace(b"keep two\n", b"")
    assert edits["append_stray_line"] == expected + b"Stray line.\n"
    assert edits["emptied_file"] == b""
    assert all(data != expected for data in [*found.values(), *edits.values()])
    assert coverage == {"hunks": 1, "hunks_tested": 1, "untouched_lines": 4, "untouched_tested": 4}


def test_a_hunk_is_split_into_the_edits_a_grader_could_miss_separately() -> None:
    def split(index: int, tag: str, old: list[bytes], new: list[bytes]) -> dict[str, tuple[list[bytes], bool]]:
        return {label: (segment, layout) for label, segment, layout in _hunk_alternatives(index, tag, old, new)}
    assert split(3, "replace", [b"Alpha.\n", b"\n"], [b"Alpha edited.\n"]) == {
        "revert_hunk:3": ([b"Alpha.\n", b"\n"], False), "revert_line:3:0": ([b"Alpha.\n"], False),
        "restore_blank_layout:3": ([b"Alpha edited.\n", b"\n"], True)}
    removed = split(0, "delete", [b"## Notes\n", b"\n", b"body\n"], [])
    assert removed["restore_first_line:0"][0] == [b"## Notes\n"] and removed["restore_last_line:0"][0] == [b"body\n"]
    added = split(1, "insert", [], [b"## New\n", b"\n", b"text\n"])
    assert added["omit_first_line:1"][0] == [b"\n", b"text\n"] and added["omit_last_line:1"][0] == [b"## New\n", b"\n"]
    assert split(2, "replace", [b"\n"], [b"\n", b"\n"]) == {"revert_hunk:2:blank_only": ([b"\n"], True)}


def test_a_probe_that_changes_only_blank_lines_takes_the_layout_limit() -> None:
    wrong, _, _ = _file_probes(BLANK_BEFORE, BLANK_AFTER, scorer_policy("raw_bytes"), "some_limit", lambda data: Submission(b"", data))
    assert {probe.label: probe.limit for probe in wrong} == {
        "revert_hunk:0": "", "revert_line:0:0": "", "restore_blank_layout:0": "some_limit", "corrupt_hunk:0": ""}


def test_text_probes_cover_rows_columns_order_and_wrapping() -> None:
    wrong, outside = _text_probes(TABLE, Submission)
    found = payloads(wrong)
    assert found["drop_line:first"] == b"alpha\tdone\nbeta\tpending\n"
    assert found["drop_line:last"] == b"Name\tState\nalpha\tdone\n"
    assert found["swap_adjacent_lines"] == b"alpha\tdone\nName\tState\nbeta\tpending\n"
    assert found["drop_column"] == b"Name\nalpha\nbeta\n"
    assert found["corrupt_text:first"] == b"Name\tStatf\nalpha\tdone\nbeta\tpending\n"
    extra = payloads(outside)
    assert extra["extra_column"] == b"Name\tState\textra\nalpha\tdone\textra\nbeta\tpending\textra\n"
    assert extra["code_fence_wrap"] == b"```\n" + TABLE + b"```\n"
    assert extra["prose_prefix"].endswith(TABLE)


def test_json_probes_cover_values_items_order_and_extra_content() -> None:
    answer = json.loads(ITEMS, parse_float=Decimal)
    wrong, outside = _json_probes(answer, scorer_policy("structural", json_canonical=True), Submission)
    found = {label: json.loads(data, parse_float=Decimal) for label, data in payloads(wrong).items()}
    assert found["drop_item:first"]["items"] == [{"name": "b", "count": 2}]
    assert found["drop_item:last"]["items"] == [{"name": "a", "count": 1}]
    assert found["swap_adjacent"]["items"][0]["name"] == "b"
    assert found["corrupt_leaf:number"]["items"][0]["count"] == 2
    assert found["corrupt_leaf:bool"]["ok"] is False
    assert found["corrupt_leaf:null"]["note"] == "x"
    assert found["retype_leaf:number"]["items"][0]["count"] == "1" and found["retype_leaf:bool"]["ok"] == 1
    assert found["corrupt_leaf:string"]["items"][0]["name"] == "b"
    assert answer["items"][0]["name"] == "a", "probes leave the decoded answer untouched"
    extra = {probe.label: probe for probe in outside}
    assert json.loads(extra["extra_item"].submission.final_text)["items"][-1] == {"name": "b", "count": 2}
    assert json.loads(extra["extra_key"].submission.final_text)["unrequested"] is True and extra["extra_key"].limit == ""
    assert extra["trailing_prose"].submission.final_text == _dumps(answer).encode() + b"\nDone.\n"


def test_projected_result_objects_make_an_extra_key_a_documented_limit_not_a_probe_to_fail() -> None:
    _, outside = _json_probes([{"id": "x", "line": 3}], scorer_policy("structural", json_canonical=True, json_required_keys=["id", "line"]), Submission)
    assert next(probe for probe in outside if probe.label == "extra_key").limit == "extra_keys_projected_out"


def test_numbers_serialize_exactly() -> None:
    assert _dumps({"a": Decimal("1.50"), "b": [1, True, None, "é"], "c": Decimal("1E+2")}) == '{"a":1.50,"b":[1,true,null,"é"],"c":100}'


@dataclass(frozen=True)
class Scenario:
    artifact: str
    policy: StructuralDiffPolicy
    expected: bytes
    attempts: dict[str, tuple[Submission, dict[str, bytes], str]]
    inputs: tuple[str, ...] = ("input.md",)
    support: tuple[str, ...] = ()
    expected_stdout: str | None = None


SCENARIOS = {
    "file": Scenario("file_contents", scorer_policy("raw_bytes"), b"after\n", {
        "oracle with a chatty final text": (Submission(b"I edited the file.\n", b"after\n"), {}, "pass"),
        "wrong content": (Submission(b"", b"wrong\n"), {}, "fail"),
        "untouched": (Submission(), {}, "fail")}),
    "several files": Scenario("file_contents", scorer_policy("raw_bytes"), b"after\n", {
        "oracle and an edit to a second file": (Submission(b"", b"after\n"), {"one/second.md": b"edited\n"}, "pass"),
        "only the second file edited": (Submission(), {"one/second.md": b"edited\n"}, "fail"),
        "oracle and an edit to a support file": (Submission(b"", b"after\n"), {"support/value.txt": b"edited\n"}, "pass")},
        inputs=("input.md", "one/second.md"), support=("support/value.txt",)),
    "parsed blocks": Scenario("file_contents", scorer_policy(compare_block_text=True), b"# T\n\nbody\n", {
        "oracle with other line endings": (Submission(b"", b"# T\r\n\r\nbody  \r\n"), {}, "pass"),
        "wrong block": (Submission(b"", b"# T\n\nbody!\n"), {}, "fail"),
        "not text": (Submission(b"", b"\xff"), {}, "fail")}),
    "text": Scenario("stdout_text", scorer_policy("raw_bytes"), b"answer\n", {
        "oracle": (Submission(b"answer\n"), {}, "pass"), "wrong": (Submission(b"wrong\n"), {}, "fail"),
        "nothing": (Submission(), {}, "fail")}),
    "json": Scenario("json_envelope", scorer_policy("structural", json_canonical=True), b'{"n":1}', {
        "oracle": (Submission(b'{"n":1}'), {}, "pass"), "fenced oracle": (Submission(b'```json\n{"n":1}\n```'), {}, "pass"),
        "wrong value": (Submission(b'{"n":2}'), {}, "fail"), "not json": (Submission(b"nope"), {}, "fail")}),
    "text and file": Scenario("stdout_and_file", scorer_policy("raw_bytes"), b"after\n", {
        "oracle": (Submission(b"answer", b"after\n"), {}, "pass"),
        "wrong text": (Submission(b"wrong", b"after\n"), {}, "fail"),
        "wrong file": (Submission(b"answer", b"wrong\n"), {}, "fail"),
        "text not utf-8": (Submission(b"\xff", b"after\n"), {}, "fail")}, expected_stdout="answer"),
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_the_audit_grades_each_attempt_as_the_harness_does(name: str, tmp_path: Path) -> None:
    scenario = SCENARIOS[name]
    root = tmp_path.resolve()
    sources = {reference: f"source of {reference}\n".encode() for reference in (*scenario.inputs, *scenario.support)}
    fixtures, expected_root = root / "fixtures", root / "expected"
    for reference, content in sources.items():
        (fixtures / reference).parent.mkdir(parents=True, exist_ok=True)
        (fixtures / reference).write_bytes(content)
    expected_root.mkdir()
    (expected_root / "answer.md").write_bytes(scenario.expected)
    task = BenchTask("synthetic", "synthetic", list(scenario.inputs), "answer.md", scenario.artifact, "synthetic",
                     scenario.policy, expected_stdout=scenario.expected_stdout, support_files=list(scenario.support) or None)
    stdout = scenario.expected_stdout.encode() if scenario.expected_stdout is not None else None
    for number, (label, (submission, edits, kind)) in enumerate(scenario.attempts.items()):
        writes = {**edits, **({task.input_files[0]: submission.file} if submission.file is not None else {})}
        script = "import sys\nfrom pathlib import Path\n" + "".join(
            f"Path({reference!r}).parent.mkdir(parents=True, exist_ok=True)\nPath({reference!r}).write_bytes({content!r})\n"
            for reference, content in writes.items()) + f"sys.stdout.buffer.write({submission.final_text!r})\n"
        harnessed = run_agent(task, fixture_root=fixtures, expected_root=expected_root, command=python_command(script),
                              results_dir=root / f"receipt{number}")
        audited_grade = stage_and_grade(task, submission, sources={**sources, **edits}, workspace=root / f"work{number}",
                                        expected=scenario.expected, expected_stdout=stdout)
        assert harnessed.execution.kind == "completed", label
        assert audited_grade == harnessed.grade and audited_grade.kind == kind, (label, audited_grade, harnessed.grade)
        assert closed_reason(audited_grade.reason) == audited_grade.reason, label


def test_a_captured_file_that_cannot_be_persisted_is_never_graded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task, fixtures, expected = synthetic_task(tmp_path.resolve())
    graded = []
    original = harness._write_private

    def failing_capture(path: Path, content: bytes) -> None:
        if "final" in path.parts:
            raise OSError("synthetic capture failure")
        original(path, content)
    monkeypatch.setattr(harness, "_write_private", failing_capture)
    monkeypatch.setattr(harness, "grade_submission", lambda *args, **kwargs: graded.append(kwargs))
    with pytest.raises(OSError, match="capture failure"):
        run_agent(task, fixture_root=fixtures, expected_root=expected, results_dir=tmp_path / "receipt",
                  command=python_command("from pathlib import Path; Path('input.md').write_bytes(b'after\\n')"))
    assert graded == [] and harness.AttemptStore(tmp_path / "receipt").load()[1] is None


Predicate = Callable[[Path, pytest.MonkeyPatch], bool]


def red_oracle(root: Path, patch: pytest.MonkeyPatch) -> bool:
    return audited(root, patch, rejects_everything)["checks"]["oracle"]["verdict"] == "weak"


def red_wrong(root: Path, patch: pytest.MonkeyPatch) -> bool:
    return audited(root, patch, accepts_everything)["checks"]["wrong"]["verdict"] == "weak"


def red_no_submission(root: Path, patch: pytest.MonkeyPatch) -> bool:
    return audited(root, patch, unchanged_passes(NOTES_BEFORE))["checks"]["no_submission"]["verdict"] == "weak"


def red_outside_region(root: Path, patch: pytest.MonkeyPatch) -> bool:
    return audited(root, patch, target_line_only(NOTE_LINE))["checks"]["outside_region"]["verdict"] == "weak"


def red_ungraded_limit(root: Path, patch: pytest.MonkeyPatch) -> bool:
    return audited(root, patch, crashes_on_unrequested_key, "S6")["checks"]["outside_region"]["verdict"] == "weak"


def red_probe_differs(root: Path, patch: pytest.MonkeyPatch) -> bool:
    patch.setattr(audit_module, "flip_last_alnum", lambda line: line)
    return run_audit(committed_world(root), ["S1"])["tasks"][0].get("error") == "probe_equals_oracle"


def refused(code: str, run: Callable[[], object]) -> bool:
    try:
        run()
    except AuditError as error:
        return error.reason_code == code
    return False


def red_scratch(root: Path, patch: pytest.MonkeyPatch) -> bool:
    checkout = committed_world(root)
    patch.setattr(tempfile, "tempdir", str(checkout / "bench"))
    return refused("scratch_in_checkout", lambda: run_audit(checkout, ["S1"]))


def red_corpus_checked(root: Path, patch: pytest.MonkeyPatch) -> bool:
    checkout = committed_world(root)
    (checkout / "bench/inputs/s1.md").write_bytes(b"edited after the commit\n")
    return refused("corpus_differs_from_commit", lambda: run_audit(checkout, ["S1"]))


def red_read_pinned(root: Path, patch: pytest.MonkeyPatch) -> bool:
    patch.setattr(harness, "check_corpus_at_commit", lambda source, commit: None)
    checkout = committed_world(root)
    (checkout / "bench/inputs/s1.md").write_bytes(b"edited after the check\n")
    return run_audit(checkout, ["S1"])["tasks"][0].get("error") == "fixture_unreadable"


def red_commit_checked(root: Path, patch: pytest.MonkeyPatch) -> bool:
    return refused("commit_unverified", lambda: run_audit(committed_world(root), ["S1"], commit="0" * 40))


def red_root_unlinked(root: Path, patch: pytest.MonkeyPatch) -> bool:
    checkout = committed_world(root / "real")
    (root / "link").symlink_to(checkout, target_is_directory=True)
    return refused("root_unusable", lambda: run_audit(root / "link", ["S1"]))


def red_layout_required(root: Path, patch: pytest.MonkeyPatch) -> bool:
    patch.setattr(audit_module, "LAYOUT_DISPOSITIONS", {"L1": "required"})
    return run_audit(blank_layout_world(root, "L1"), ["L1"])["tasks"][0]["checks"]["wrong"]["verdict"] == "weak"


def red_layout_unconstrained(root: Path, patch: pytest.MonkeyPatch) -> bool:
    patch.setattr(audit_module, "LAYOUT_DISPOSITIONS", {"L1": "unconstrained"})
    return run_audit(blank_layout_world(root, "L1"), ["L1"])["tasks"][0]["checks"]["wrong"]["verdict"] == "ok"


def red_layout_undisposed(root: Path, patch: pytest.MonkeyPatch) -> bool:
    patch.setattr(audit_module, "LAYOUT_DISPOSITIONS", {})
    report = run_audit(blank_layout_world(root, "L1"), ["L1"])
    return report["tasks"][0]["checks"]["wrong"]["verdict"] == "not_observed" and report["summary"]["exit_code"] == 0


def red_reason_closed(root: Path, patch: pytest.MonkeyPatch) -> bool:
    patch.setattr(harness, "grade_submission", echoing_grader)
    report, _ = audit(leaky_world(root), ["L1"])
    return not carries_sentinel(canonical_json(report))


def red_vocabulary(root: Path, patch: pytest.MonkeyPatch) -> bool:
    document = {"schema": audit_module.SCHEMA, "tasks": [{"task": "S1", "checks": {"wrong": {
        "limits": [{"probe": "poisoned label", "limit": "workspace_not_inspected"}]}}}]}
    return refused("report_outside_vocabulary", lambda: render(document, []))


def red_leak_scan(root: Path, patch: pytest.MonkeyPatch) -> bool:
    patch.setattr(audit_module, "check_vocabulary", lambda node, field_name="": None)
    document = {"tasks": [{"checks": {"wrong": {"limits": [{"probe": SENTINEL}]}}}]}
    return refused("report_contains_expected_text", lambda: render(document, [("line\n%s\nline\n" % SENTINEL).encode()]))


def red_leak_scan_escaped(root: Path, patch: pytest.MonkeyPatch) -> bool:
    text = canonical_json({"reason": SENTINEL})
    return refused("report_contains_expected_text", lambda: audit_module._check_report_leak(text, [SENTINEL.encode()]))


def skip_misgraded(check: str) -> Callable[[pytest.MonkeyPatch], None]:
    original = audit_module._misgraded
    return lambda patch: patch.setattr(audit_module, "_misgraded",
                                       lambda name, outcomes: [] if name == check else original(name, outcomes))


def hide_limited_crashes(patch: pytest.MonkeyPatch) -> None:
    original = audit_module._ungraded
    patch.setattr(audit_module, "_ungraded", lambda outcomes: original([o for o in outcomes if o.blocking]))


def raw_leak_scan(text: str, golds: list[bytes]) -> None:
    if any(fragment in text for gold in golds for fragment in audit_module._fragments(gold)):
        raise AuditError("report_contains_expected_text")


PREDICATES: dict[str, Predicate] = {
    "oracle": red_oracle, "wrong": red_wrong, "no_submission": red_no_submission, "outside_region": red_outside_region,
    "ungraded_is_not_a_limit": red_ungraded_limit, "probe_differs_from_oracle": red_probe_differs,
    "scratch_outside_checkout": red_scratch, "corpus_checked_against_commit": red_corpus_checked,
    "reads_pinned_to_commit": red_read_pinned, "commit_verified": red_commit_checked, "root_is_not_a_link": red_root_unlinked,
    "layout_required": red_layout_required, "layout_unconstrained": red_layout_unconstrained,
    "layout_undisposed": red_layout_undisposed, "reason_closed": red_reason_closed, "vocabulary": red_vocabulary,
    "leak_scan": red_leak_scan, "leak_scan_escaped": red_leak_scan_escaped}

REMOVALS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "oracle": skip_misgraded("oracle"), "wrong": skip_misgraded("wrong"), "no_submission": skip_misgraded("no_submission"),
    "outside_region": skip_misgraded("outside_region"), "ungraded_is_not_a_limit": hide_limited_crashes,
    "probe_differs_from_oracle": lambda patch: patch.setattr(audit_module, "_check_probe_differs", lambda oracle, probe: None),
    "scratch_outside_checkout": lambda patch: patch.setattr(audit_module, "_refuse_scratch_in_checkout", lambda scratch, root: None),
    "corpus_checked_against_commit": lambda patch: patch.setattr(harness, "check_corpus_at_commit", lambda source, commit: None),
    "reads_pinned_to_commit": lambda patch: patch.setattr(harness, "read_pinned_source", lambda source, commit, reference: harness._read_source(source, reference)),
    "commit_verified": lambda patch: patch.setattr(harness, "check_pinned_commit", lambda source, commit: None),
    "root_is_not_a_link": lambda patch: patch.setattr(harness, "_root", lambda path: Path(path)),
    "layout_required": lambda patch: patch.setattr(audit_module, "_layout_limit", lambda task: "blank_layout_unconstrained"),
    "layout_unconstrained": lambda patch: patch.setattr(audit_module, "_layout_limit", lambda task: ""),
    "layout_undisposed": lambda patch: patch.setattr(audit_module, "_layout_limit", lambda task: "blank_layout_unconstrained"),
    "reason_closed": lambda patch: patch.setattr(audit_module, "closed_reason", lambda reason: reason),
    "vocabulary": lambda patch: patch.setattr(audit_module, "check_vocabulary", lambda node, field_name="": None),
    "leak_scan": lambda patch: patch.setattr(audit_module, "_check_report_leak", lambda text, golds: None),
    "leak_scan_escaped": lambda patch: patch.setattr(audit_module, "_check_report_leak", raw_leak_scan)}


def test_every_guard_has_a_planted_removal() -> None:
    assert set(PREDICATES) == set(REMOVALS)


@pytest.mark.parametrize("name", sorted(PREDICATES))
def test_each_guard_gives_the_red_it_exists_to_give(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert PREDICATES[name](tmp_path, monkeypatch)


@pytest.mark.parametrize("name", sorted(REMOVALS))
def test_removing_a_guard_loses_the_red_it_exists_to_give(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    REMOVALS[name](monkeypatch)
    assert not PREDICATES[name](tmp_path, monkeypatch)
