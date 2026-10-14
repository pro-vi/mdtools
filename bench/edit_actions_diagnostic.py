"""Scripted CLI interaction costs, not agent performance or provider usage.

Run as a module with explicit baseline and candidate executables. Only synthetic
documents are used. Both strategies are authored successful paths; model mistakes
and reasoning are deliberately not simulated.

The named executables run on the host through /bin/sh, outside the candidate sandbox, so
run this only on binaries you trust. The research controller never calls it;
bench/test_candidate_sandbox.py lists it as an explicit exemption.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
from typing import TypedDict


class TokenEstimate(TypedDict):
    tokens: int | None
    encoding: str | None
    implementation: str | None
    unavailable: str | None


class StreamMeasurement(TypedDict):
    bytes: int
    token_estimate: TokenEstimate


class InteractionSummary(TypedDict):
    scripted_calls: int
    failed_calls: int
    streams: dict[str, StreamMeasurement]
    measurement: str


class DiagnosticReport(TypedDict):
    scope: str
    complete: bool
    binaries: dict[str, str]
    script_sha256: str
    cases: dict[str, dict[str, InteractionSummary]]


@dataclass(frozen=True)
class Interaction:
    command: str
    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool = False


class Transcript:
    def __init__(self, executable: Path, root: Path) -> None:
        self.executable = executable.resolve(strict=True)
        self.root = root
        self.interactions: list[Interaction] = []

    def shell(self, command: str) -> subprocess.CompletedProcess[str]:
        # Normalize only the executable spelling, as in a harness-provided `md`.
        visible = command.replace(shlex.quote(str(self.executable)), "md")
        try:
            completed = subprocess.run(
                ["/bin/sh", "-c", command], cwd=self.root, text=True,
                capture_output=True, timeout=30,
                env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "TMPDIR": str(self.root)},
            )
        except subprocess.TimeoutExpired as error:
            def observed_text(stream: bytes | str | None) -> str:
                return stream.decode("utf-8", errors="replace") if isinstance(stream, bytes) else stream or ""
            self.interactions.append(Interaction(visible, observed_text(error.stdout), observed_text(error.stderr), None, True))
            raise
        else:
            self.interactions.append(Interaction(visible, completed.stdout, completed.stderr, completed.returncode))
        finally:
            (self.root / "transcript.json").write_text(json.dumps([asdict(item) for item in self.interactions], indent=2))
        return completed

    def md(self, *arguments: str) -> str:
        completed = self.shell(shlex.join([str(self.executable), *arguments]))
        completed.check_returncode()
        return completed.stdout

    def write(self, name: str, content: str) -> None:
        self.shell(f"printf %s {shlex.quote(content)} > {shlex.quote(name)}").check_returncode()

    def patch_schema(self) -> None:
        jq = shutil.which("jq")
        if jq is None:
            raise RuntimeError("the diagnostic requires jq for the baseline schema projection")
        # The intermediate is explicit so a failed producer cannot be hidden by jq.
        command = (f"{shlex.quote(str(self.executable))} schema > schema.json && "
                   f"{shlex.quote(jq)} -c .patch schema.json")
        self.shell(command).check_returncode()


def _target(snapshot: dict, field: str) -> dict:
    address = snapshot["address"]
    selected = {"revision": snapshot["revision"],
                "guard": {key: snapshot["guard"][key] for key in ("span", "etag")}}
    if field == "task":
        selected.update(block=address["block"], path=address["path"])
    else:
        selected["path"] = address["path"]
    return selected


def exercise(executable: Path, root: Path, case: str, candidate: bool) -> Transcript:
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    transcript = Transcript(executable, root)
    if case == "task_status":
        source, expected = "# Work\n\n- [ ] Ship\n", "# Work\n\n- [x] Ship\n"
    elif case == "sibling_section":
        source = "# Releases\n\n## Newer\n\nnewer text\n\n## Older\n\nolder text\n"
        expected = source.replace("## Older", "## Added\n\nnew entry\n\n## Older")
    else:
        raise ValueError("unknown synthetic exercise")
    (root / "doc.md").write_text(source)
    (root / "initial.md").write_text(source)
    if case == "task_status":
        selector = ["--query", '{"type":"task","contains":"Ship"}']
        action = "set-task-status"
    else:
        selector = ["--section", "Older" if candidate else "Releases"]
        action = "insert-section"
    transcript.md("patch", "--help")
    if candidate:
        transcript.md("patch", "doc.md", action, "--help")
        transcript.md("read", "doc.md", *selector, "--save-snapshot", "observed.json")
        if case == "task_status":
            transcript.md("patch", "doc.md", action, "--target", "observed.json", "--status", "done", "-i")
        else:
            transcript.write("section.md", "# Added\n\nnew entry")
            transcript.md("patch", "doc.md", action, "--before", "observed.json", "--from", "section.md", "-i")
    else:
        transcript.patch_schema()
        read = json.loads(transcript.md("read", "doc.md", *selector, "--json"))
        snapshot = read["snapshot"]
        if case == "task_status":
            operation = {"op": "set_task_status", "target": _target(snapshot, "task"), "status": "done"}
        else:
            # This pinned interface cannot insert a sibling section directly.
            # Replace the observed parent literally; count all supplied bytes.
            operation = {"op": "replace_section", "target": _target(snapshot, "section"),
                         "fragment": {"mode": "literal", "markdown": expected}}
        transcript.write("patch.json", json.dumps({"base_revision": snapshot["revision"], "operations": [operation]}, separators=(",", ":")))
        transcript.md("patch", "doc.md", "--from", "patch.json", "-i")
    actual = transcript.md("read", "doc.md")
    if actual != expected or (root / "doc.md").read_text() != expected:
        raise RuntimeError(f"{case}: final document differs from the independent expected bytes")
    return transcript


def estimate_tokens(executable: Path, root: Path, text: str) -> TokenEstimate:
    """Reuse the selected CLI's tokenizer through whole-content read measurement.

    These counting calls are not exercise interactions. They are kept in their
    own directory and never added to the measured command transcript.
    """
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    content, log = root / "stream.md", root / "usage.jsonl"
    content.write_text(text)
    unavailable: TokenEstimate = {"tokens": None, "encoding": None, "implementation": None, "unavailable": "measurement_not_verified"}
    try:
        completed = subprocess.run([str(executable.resolve()), "read", str(content)],
            capture_output=True, text=True, timeout=30,
            env={"PATH": "/usr/bin:/bin", "MD_USAGE_LOG": str(log)})
        if completed.returncode != 0 or completed.stdout != text or not log.is_file():
            return unavailable
        receipt = json.loads(log.read_text())
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return unavailable
    if (type(receipt) is not dict or receipt.get("schema") != "md-usage.v1" or
        receipt.get("surface") != "cli_streams" or type(receipt.get("exit")) is not int or
        receipt["exit"] != 0 or type(receipt.get("stdout")) is not dict):
        return unavailable
    stream = receipt["stdout"]
    count = stream.get("tokens")
    if (type(stream.get("bytes")) is not int or stream["bytes"] != len(text.encode()) or
        type(count) is not int or count < 0 or
        not all(type(receipt.get(key)) is str and receipt[key] for key in ("tokenizer", "tokenizer_implementation"))):
        return unavailable
    return {"tokens": count, "encoding": receipt["tokenizer"],
            "implementation": receipt["tokenizer_implementation"], "unavailable": None}


def summarize(transcript: Transcript, tokenizer: Path) -> InteractionSummary:
    streams = {
        "input": "\n".join(item.command for item in transcript.interactions),
        "stdout": "".join(item.stdout for item in transcript.interactions),
        "stderr": "".join(item.stderr for item in transcript.interactions),
    }
    return {
        "scripted_calls": len(transcript.interactions),
        "failed_calls": sum(item.exit_code != 0 for item in transcript.interactions),
        "streams": {name: {"bytes": len(text.encode()),
                           "token_estimate": estimate_tokens(tokenizer, transcript.root / "counting" / name, text)}
                    for name, text in streams.items()},
        "measurement": "concatenated streams; not provider receipt tokens or billing",
    }


def run_diagnostic(baseline: Path, candidate: Path, output: Path) -> DiagnosticReport:
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    report: DiagnosticReport = {"scope": "two scripted cold-help synthetic exercises, not agent trials; baseline sibling insertion replaces the observed parent", "complete": False,
              "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "binaries": {name: hashlib.sha256(binary.read_bytes()).hexdigest()
                           for name, binary in (("baseline", baseline), ("candidate", candidate))}, "cases": {}}
    try:
        for case in ("task_status", "sibling_section"):
            report["cases"][case] = {}
            for name, binary in (("baseline", baseline), ("candidate", candidate)):
                transcript = exercise(binary, output / case / name, case, candidate=name == "candidate")
                report["cases"][case][name] = summarize(transcript, candidate)
        report["complete"] = True
    finally:
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run_diagnostic(args.baseline.resolve(strict=True), args.candidate.resolve(strict=True), args.output.resolve()), indent=2))


if __name__ == "__main__":
    main()
