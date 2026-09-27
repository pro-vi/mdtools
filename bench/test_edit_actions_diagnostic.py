"""The free diagnostic records work; it does not predict a model's behavior."""
from pathlib import Path
import json

from bench.edit_actions_diagnostic import Transcript, summarize


def test_diagnostic_includes_setup_help_and_failed_calls(tmp_path: Path, monkeypatch) -> None:
    transcript = Transcript(Path("/bin/echo"), tmp_path)
    transcript.write("payload.md", "# Payload\n")
    transcript.shell("printf help")
    transcript.shell("printf error >&2; exit 3")
    monkeypatch.setattr("bench.edit_actions_diagnostic.estimate_tokens", lambda *args: None)
    report = summarize(transcript, Path("/bin/echo"))
    assert report["scripted_calls"] == 3
    assert report["failed_calls"] == 1
    assert report["streams"]["stdout"]["bytes"] == 4
    assert report["streams"]["stderr"]["bytes"] == 5
    assert report["streams"]["input"]["bytes"] > len("# Payload")
    assert report["streams"]["input"]["estimated_tokens"] is None
    saved = json.loads((tmp_path / "transcript.json").read_text())
    assert saved[-1]["exit_code"] == 3
    assert saved[0]["command"].startswith("printf")
