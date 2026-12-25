"""The power diagnostics' records come from receipts, are read through the typed decoder, and name their own data by digest."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from bench import attempt_records as records
from bench.power_diagnostics import read_attempts
from bench.manifest import canonical_json, sha256_text
from bench.test_trial_records import result
from bench.trial_records import AttemptKey, ExecutionOutcome, Grade, RecordIntegrityError, Usage, record_dict

COMPLETE = Usage(1, 2, 3, 4, 0.25, 1.5, 5, "controller", "complete")


def write_receipt(directory: Path, task: str, repetition: int, role: str, *, usage: Usage = COMPLETE,
                  execution: ExecutionOutcome = ExecutionOutcome("completed"), grade: Grade | None = None) -> bytes:
    made = result(execution=execution, grade=grade, usage=usage)
    key = AttemptKey(sha256_text("experiment"), task, role, repetition, 0)
    made = type(made)(key, made.backend, made.execution, made.grade, made.usage, made.artifacts, made.evidence_complete,
                      made.artifact_manifest_sha256)
    path = directory / f"{task}-{repetition}-{role}" / "result.json"
    path.parent.mkdir(parents=True)
    data = (canonical_json(record_dict(made)) + "\n").encode()
    path.write_bytes(data)
    return data


@pytest.fixture
def roots(tmp_path: Path) -> dict[str, Path]:
    research = tmp_path / "20200101T000000Z"
    confirmation = tmp_path / "confirmation-20200102T000000Z"
    attempts = research / "iterations/0001/assessment/campaign/attempts"
    write_receipt(attempts, "T1", 0, "baseline")
    write_receipt(attempts, "T1", 0, "candidate", grade=Grade("fail", "synthetic_mismatch"))
    write_receipt(attempts, "T2", 1, "baseline", usage=Usage())  # cost unknown
    write_receipt(research / "iterations/0001/canary/campaign/attempts", "cli-canary", 0, "baseline")
    write_receipt(confirmation / "assessment/campaign/attempts", "T9", 0, "baseline")
    write_receipt(confirmation / "canary/campaign/attempts", "cli-canary", 0, "baseline")
    return {"research": research, "confirmation": confirmation}


def test_one_record_per_attempt_of_the_phase_in_root_order(roots: dict[str, Path]) -> None:
    found = records.build_records([roots["research"], roots["confirmation"]])
    assert [(row["run"], row["task"], row["role"]) for row in found] == [
        ("20200101T000000Z", "T1", "baseline"), ("20200101T000000Z", "T1", "candidate"), ("20200101T000000Z", "T2", "baseline"),
        ("confirmation-20200102T000000Z", "T9", "baseline")]
    swapped = records.build_records([roots["confirmation"], roots["research"]])
    assert [row["run"] for row in swapped][0].startswith("confirmation") and len(swapped) == 4
    assert {row["task"] for row in records.build_records([roots["research"], roots["confirmation"]], "canary")} == {"cli-canary"}


def test_cost_and_success_are_known_only_from_complete_usage_and_a_grade(roots: dict[str, Path]) -> None:
    first, second, third, _ = records.build_records([roots["research"], roots["confirmation"]])
    assert (first["cost"], first["success"]) == (0.25, True)
    assert (second["cost"], second["success"]) == (0.25, False)
    assert (third["cost"], third["success"], third["repetition"]) == (None, True, 1)  # unknown usage stays null; the grade is its own
    ungraded = roots["research"] / "iterations/0001/assessment/campaign/attempts"
    write_receipt(ungraded, "T3", 0, "baseline", execution=ExecutionOutcome("timed_out", "deadline"))
    row = next(row for row in records.build_records([roots["research"]]) if row["task"] == "T3")
    assert row["success"] is None and row["cost"] == 0.25


def test_each_record_names_its_receipt_by_digest(roots: dict[str, Path]) -> None:
    path = next((roots["research"] / "iterations/0001/assessment/campaign/attempts").glob("T1-0-baseline/result.json"))
    assert records.build_records([roots["research"]])[0]["receipt_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_records_feed_the_power_diagnostics_reader_and_unknowns_are_counted(roots: dict[str, Path]) -> None:
    attempts, unknown = read_attempts(records.build_records([roots["research"]]))
    assert [(a.task, a.success) for a in attempts] == [("T1", True), ("T1", False)] and unknown == 1


def test_the_command_line_writes_a_new_canonical_file_and_names_its_digest(roots: dict[str, Path], tmp_path: Path,
                                                                           capsys: pytest.CaptureFixture) -> None:
    output = tmp_path / "records.json"
    assert records.main([str(roots["research"]), str(roots["confirmation"]), "--output", str(output)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["records"] == 4 and summary["unknown_cost"] == 1 and summary["unknown_success"] == 0 and summary["runs"] == 2
    assert summary["records_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert output.read_text() == canonical_json(json.loads(output.read_text())) + "\n"
    with pytest.raises(FileExistsError):
        records.main([str(roots["research"]), "--output", str(output)])
    with pytest.raises(SystemExit, match="no attempt receipts"):
        records.main([str(tmp_path), "--output", str(tmp_path / "empty.json")])


def test_a_receipt_that_is_not_a_regular_file_or_not_a_result_is_refused(roots: dict[str, Path], tmp_path: Path) -> None:
    attempts = roots["research"] / "iterations/0001/assessment/campaign/attempts"
    broken = attempts / "T4-0-baseline"
    broken.mkdir()
    (broken / "result.json").write_text('{"record": "other"}')
    with pytest.raises(RecordIntegrityError):
        records.build_records([roots["research"]])
    (broken / "result.json").unlink()
    (broken / "result.json").symlink_to(attempts / "T1-0-baseline/result.json")
    with pytest.raises(RecordIntegrityError, match="regular file"):
        records.build_records([roots["research"]])
    with pytest.raises(ValueError, match="phase"):
        records.build_records([roots["research"]], "iterations")
