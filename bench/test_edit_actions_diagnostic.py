"""The free diagnostic records work; it does not predict a model's behavior."""
from pathlib import Path
import json
import subprocess

import pytest

from bench.edit_actions_diagnostic import Transcript, estimate_tokens, summarize


def test_diagnostic_includes_setup_help_and_failed_calls(tmp_path: Path, monkeypatch) -> None:
    transcript = Transcript(Path("/bin/echo"), tmp_path)
    transcript.write("payload.md", "# Payload\n")
    transcript.shell("printf help")
    transcript.shell("printf error >&2; exit 3")
    monkeypatch.setattr("bench.edit_actions_diagnostic.estimate_tokens", lambda *args: {
        "tokens": None, "encoding": None, "implementation": None, "unavailable": "synthetic unavailable"})
    report = summarize(transcript, Path("/bin/echo"))
    assert report["scripted_calls"] == 3
    assert report["failed_calls"] == 1
    assert report["streams"]["stdout"]["bytes"] == 4
    assert report["streams"]["stderr"]["bytes"] == 5
    assert report["streams"]["input"]["bytes"] > len("# Payload")
    assert report["streams"]["input"]["token_estimate"]["tokens"] is None
    saved = json.loads((tmp_path / "transcript.json").read_text())
    assert saved[-1]["exit_code"] == 3
    assert saved[0]["command"].startswith("printf")


def test_diagnostic_retains_timeout_and_observed_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = Transcript(Path("/bin/echo"), tmp_path)
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("probe", 30, output=b"partial", stderr=b"warning")
    monkeypatch.setattr("bench.edit_actions_diagnostic.subprocess.run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        transcript.shell("probe")
    assert len(transcript.interactions) == 1
    saved = json.loads((tmp_path / "transcript.json").read_text())
    assert len(saved) == 1
    assert saved[0]["timed_out"] and saved[0]["exit_code"] is None
    assert saved[0]["stdout"] == "partial" and saved[0]["stderr"] == "warning"


def test_estimator_uses_receipt_tokenizer_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def measure(command, **kwargs):
        Path(kwargs["env"]["MD_USAGE_LOG"]).write_text(json.dumps({
            "schema": "md-usage.v1", "surface": "cli_streams", "exit": 0,
            "stdout": {"bytes": 3, "tokens": 2}, "tokenizer": "test-encoding",
            "tokenizer_implementation": "test-implementation/1"}))
        return subprocess.CompletedProcess(command, 0, stdout="abc", stderr="")
    monkeypatch.setattr("bench.edit_actions_diagnostic.subprocess.run", measure)
    estimate = estimate_tokens(Path("/bin/echo"), tmp_path / "counting", "abc")
    assert estimate == {"tokens": 2, "encoding": "test-encoding", "implementation": "test-implementation/1", "unavailable": None}
