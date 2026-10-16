"""The launch controller against the research controller of this checkout, through ``control.BenchResearch``.

The product repository, toolchain doubles and spec and grant shapes are those of ``bench/test_research.py`` (the
``research_case`` fixture). Nothing starts Codex or a provider: the accounting replay and the quota read are doubles, the
sandbox qualification is a double and the advance step runs ``research.main`` in this process. A candidate that adds a file the
product build does not read leaves the producer unchanged, so research rejects it before any trial and the whole lifecycle
runs without one.
"""
from __future__ import annotations

import base64
import contextlib
from dataclasses import replace
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import control  # noqa: E402
import launch  # noqa: E402
import records  # noqa: E402
import usage  # noqa: E402
from bench import harness, research  # noqa: E402
from bench.manifest import CORPUS_PATHS, canonical_json, sha256_text  # noqa: E402
from bench.test_research import research_case  # noqa: E402,F401  (the fixture)
from bench.test_research_continuation import (  # noqa: E402
    THREAD, append_trace, event, execution_text, item)
from bench.trial_records import record_dict  # noqa: E402
from quota import QuotaBucket, QuotaObservation, QuotaWindow  # noqa: E402
from records import Outcome, Refusal, Scientific  # noqa: E402
from test_control import machine_ports  # noqa: E402

NOW = 1_800_000_000.0
CANDIDATE_FILE = "src/data.rs"
CANDIDATE_BYTES = b"pub fn data() {}\n"


def hexed(label: str) -> str:
    return sha256_text(label)


def candidate_files() -> dict[str, object]:
    return {"files": [{"path": CANDIDATE_FILE, "content_b64": base64.b64encode(CANDIDATE_BYTES).decode()}]}


def git(*arguments: str, cwd: Path) -> str:
    return subprocess.run(["git", *arguments], cwd=cwd, check=True, capture_output=True).stdout.decode().strip()


class Case:
    """One research definition over the synthetic product, with the controller's binding, request and ports around it."""

    def __init__(self, case: dict[str, object], tmp_path: Path) -> None:
        self.root = Path(os.path.realpath(tmp_path))
        self.source: Path = case["source"]
        for name in ("CHANGELOG.md", "LICENSE"):  # the product allowlist names them, and git archive needs each to exist
            (self.source / name).write_text("synthetic\n")
        git("add", "CHANGELOG.md", "LICENSE", cwd=self.source)
        self.commit = case["commit"]
        self.incumbent = self.commit()
        objects = {path: git("rev-parse", f"{self.incumbent}:{path}", cwd=self.source) for path in CORPUS_PATHS}
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.output = self.runs / "run"
        config = replace(case["spec"].config, output_root=str(self.output), pin_root=str(self.output / "pins"),
                         producer_commits={"baseline": self.incumbent, "candidate": self.incumbent})
        consent = replace(case["spec"].preparation_consent, source_commit=self.incumbent, corpus_objects=objects,
                          output_roots=(str(self.output),))
        self.spec = research.ResearchSpec.create(config, consent, self.source, self.incumbent, Path(case["spec"].cargo),
                                                 controller_source_commit=self.incumbent, route="resource")
        self.grant = research.ResearchGrant(self.spec.identity, "Synthetic test grant; not live authority.", 1, 50, 2)
        probe = self.root / "probe.txt"
        probe.write_text("probe\n")
        codex = self.root / "codex"
        codex.write_text("#!/bin/sh\necho synthetic\n")
        codex.chmod(0o755)
        home = self.root / "codex-home"
        home.mkdir()
        (home / "config.toml").write_text('model = "model-x"\n')
        self.watcher = self.root / "watcher.py"
        self.watcher.write_text("watcher\n")
        self.binding = control.Binding(
            repository=self.source, state_root=self.root / "state", work_root=self.root / "work", runs_root=self.runs, study_id="study-a",
            envelope_id="env-a", policy_sha256=research.POLICY_SHA256, slots=control.STUDY_SLOTS, vocabulary_sha256=control.VOCABULARY_SHA256,
            minimum_remaining_usd=Decimal("1"), per_run_max_usd=Decimal("2"), accepted_settlements_sha256=None,
            pinned_files={"watcher": control.PinnedFile(str(self.watcher), records.bytes_digest(self.watcher.read_bytes()))},
            role=control.RoleBinding("run", "model-x", "xhigh"), route_identity="route-a", account_id="account-1", window_minutes=10080,
            codex_home=home, codex=str(codex), runtime_roots=(), protected_paths=(), qualification_probe=probe,
            agent_environment={"CARGO_BUILD_JOBS": "1", "PATH": "/usr/bin:/bin"}, envelope_command=("true",), interpreter=sys.executable)
        self.ledger = control.EnvelopeLedger("env-a", "accounted", True, True, (), Decimal("80"), Decimal("2"), Decimal(0), frozenset(),
                                             None, hexed("ledger"), NOW)
        window = QuotaWindow(40.0, 10080, int(NOW) + 86_400)
        bucket = QuotaBucket("codex", (window,), None)
        self.observation = QuotaObservation("account-1", "route-a", NOW - 30, NOW - 29, True, "codex", (bucket,))
        self.advanced: list[dict[str, object]] = []
        machine = launch.Machine.rooted(self.root / "machine")
        self.ports = control.Ports(
            research=control.BenchResearch(), envelope=lambda: self.ledger, quota=lambda route: self.observation,
            **machine_ports(self.binding, machine), qualify=lambda *a, **k: {"export_writable": True},
            popen=self.advance_in_process, clock=lambda: NOW)

    def advance_in_process(self, argv, *, cwd, env, stdout, stderr):
        """The advance child: the argv is the real port's, and the research controller it names runs here, on the synthetic product."""
        assert argv[:3] == [sys.executable, "-I", research.__file__] and argv[3] == "advance" and argv[-2:] == ["--stop-after", "1"]
        assert argv[4] == str(self.output) and Path(argv[argv.index("--grant") + 1]).name == "grant.json"
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            code = research.main(argv[3:])
        stdout.write(shown.getvalue().encode())
        stdout.flush()
        self.advanced.append(json.loads(shown.getvalue().strip().splitlines()[-1]))
        return subprocess.Popen([sys.executable, "-I", "-c", f"raise SystemExit({code})"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def brief(self) -> control.Brief:
        return control.Brief(
            "output_shape", "cli_output", "decrease", "Add a data file the product build does not read.", "resource",
            control.Forecast("cost_difference", "percent", -30, -5), control.Falsifier("success_difference", "points", "lt", -5),
            (CANDIDATE_FILE,), ("cli_data",), (), (), None)

    def request(self) -> control.AdmissionRequest:
        brief = self.brief()
        return control.AdmissionRequest(
            "study-a", 1, "resource", brief.identity, self.binding.policy_sha256,
            control.StartAuthority("explicit", "start the synthetic run", "study-a", "env-a", None), self.incumbent, self.binding.role,
            json.loads(canonical_json(record_dict(self.spec))), json.loads(canonical_json(record_dict(self.grant))))

    def admit(self, ports=None):
        return control.admit(self.request(), self.brief(), binding=self.binding, ports=ports or self.ports)

    def store(self) -> records.Store:
        return records.Store(self.binding.state_root)

    def reading(self, run: records.Run) -> dict[str, object]:
        objective = (run.dir / "objective.txt").read_text()
        return {"goal": {"threadId": THREAD, "createdAt": 1, "updatedAt": 2, "status": "active", "objective": objective,
                         "tokensUsed": 0, "timeUsedSeconds": 0}, "remainingTokens": None, "completionBudgetReport": None}

    def goal_continuation(self, run: records.Run) -> dict[str, object]:
        """The automatic turn Codex starts for an active Goal (as in ``bench/test_research_continuation.py``), for this objective."""
        text = ('<codex_internal_context source="goal">\nContinue working toward the active thread goal.\n<objective>'
                + (run.dir / "objective.txt").read_text() + "</objective>\n</codex_internal_context>")
        return item("message", role="user", content=[{"type": "input_text", "text": text}],
                    internal_chat_message_metadata_passthrough={"content_item_kinds": ["goal.internal_context"],
                                                                "turn_id": "automatic-turn", "create_time": 3})

    def preflight(self, run: records.Run) -> Path:
        trace = self.root / "native.jsonl"
        append_trace(trace, [{"type": "session_meta", "payload": {"id": THREAD}}, event("task_started", turn_id="first-turn")])
        started = control.preflight_start(run.id, goal_reading=self.reading(run), trace=trace, binding=self.binding, ports=self.ports)
        assert started.accepted and started.outcome is Outcome.AWAITING_PREFLIGHT, started
        append_trace(trace, [event("task_complete", turn_id="first-turn"), event("task_started", turn_id="automatic-turn"),
                             self.goal_continuation(run)])
        finished = control.preflight_finish(run.id, goal_reading=self.reading(run), binding=self.binding, ports=self.ports)
        assert finished.accepted and finished.outcome is Outcome.ACTIVE, finished
        return trace

    def send(self, run: records.Run, sequence: int, verb: str, payload: dict[str, object]) -> records.Response:
        return control.handle_request({"run_id": run.id, "sequence": sequence, "verb": verb, "payload": payload},
                                      binding=self.binding, ports=self.ports)

    def printed(self, run: records.Run, sequence: int, verb: str, payload: dict[str, object]) -> str:
        """What the run agent's execution call prints for a request: the controller's own command line, its own output."""
        binding = self.root / "binding.json"
        if not binding.exists():
            records.write_once(binding, records.json_bytes(self.binding))
        request = self.root / f"request-{sequence}.json"
        request.write_bytes(records.json_bytes({"run_id": run.id, "sequence": sequence, "verb": verb, "payload": payload}))
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            code = control.main(["request", "--binding", str(binding), "--from", str(request)], ports_factory=lambda _: self.ports)
        assert code == 0, shown.getvalue()
        return shown.getvalue()


@pytest.fixture
def case(research_case: dict[str, object], tmp_path: Path) -> Case:
    return Case(research_case, tmp_path)


def test_the_lifecycle_runs_through_the_research_controller_of_this_checkout(case: Case) -> None:
    admitted = case.admit()
    assert admitted.outcome is Outcome.AWAITING_GOAL, admitted
    run = case.store().run(case.store().claim_for_run(admitted.run_id))
    # The real port decoded the real spec and grant, froze the research root and bound the identities it computed itself.
    assert run.claim.research_id == case.spec.identity and run.claim.grant_id == case.grant.identity
    assert (case.output / "research.json").is_file() and (case.output / "authorization-evidence.json").is_file()
    frozen = json.loads((run.dir / "identities.json").read_text())
    bound = {name: frozen["research." + name] for name in ("harness", "controller", "policy", "runtime")}
    assert bound == research.frozen_identities(case.spec)
    assert frozen["research.controller"] == research.current_identities(case.spec)["controller"]

    trace = case.preflight(run)
    assert json.loads((case.output / "preflight.json").read_text())["preflight_passed"] is True
    assert json.loads((run.dir / "preflight-start.json").read_text())["context"]["trace_path"] == str(trace)
    assert records.make(usage.SessionBinding, json.loads((run.dir / "session-binding.json").read_text()), "binding",
                        role=usage.Role).session_id == THREAD

    submitted = case.send(run, 1, "submit", candidate_files())
    assert submitted.accepted, submitted
    candidate = submitted.detail["candidate"]
    assert git("diff", "--name-only", case.incumbent, candidate, cwd=case.source) == CANDIDATE_FILE
    assert git("rev-parse", "HEAD", cwd=case.source) == case.incumbent

    printed = case.printed(run, 2, "advance", {"goal_reading": case.reading(run)})
    advanced = json.loads(printed)
    assert advanced["accepted"] and advanced["detail"]["finished"] is True and advanced["detail"]["started_attempts"] == 0, advanced
    assert case.advanced[0]["state"] == "finished" and case.advanced[0]["hold"] is None
    report = research.report_research(case.output)
    assert report["state"] == "finished" and report["decisions"][0]["verdict"] == "rejected"
    assert report["decisions"][0]["reason"] == "unchanged_producer" and report["decisions"][0]["candidate"] == candidate
    assert "measurements" not in report and "assessment" not in report  # rejected before any trial, so nothing was measured
    assert (case.output / "iterations/0001/iteration.json").is_file()
    iteration = research._iterations(case.output, case.spec)[0]

    # What the run agent was shown is the controller's own output. It carries research's registration receipt and the compact
    # terminal receipt, each verbatim, and shows nothing of the label or the measurements.
    assert advanced["detail"]["registration"] == research.registration_receipt(iteration, True)
    assert advanced["detail"]["terminal"] == research.terminal_receipt(report)
    assert len(printed) < 1024
    assert report["decisions"][0]["verdict"] not in printed and "unchanged_producer" not in printed and "per_task" not in printed

    case.ledger = replace(case.ledger, research_ids=frozenset({run.claim.research_id}))
    # Closing needs the native proof of the one-hypothesis lifecycle. The rollout shows no execution output yet, so the
    # close is held and nothing is written.
    base = trace.read_bytes()
    held = control.close_run(run.id, binding=case.binding, ports=case.ports)
    assert not held.accepted and held.reason is Refusal.CLOSE_INCOMPLETE and "replay" in held.detail["detail"], held
    assert run.current().outcome is Outcome.ACTIVE and not run.exists("close.json")

    # Each way the shown output can be wrong leaves the close held. The output is the controller's printed text, changed.
    def held_with(text: str, *, first_turn: bool = False) -> None:
        rows = [(canonical_json(row) + "\n").encode() for row in (
            item("custom_tool_call", name="exec", call_id="advance", input="request advance"), execution_text(text, "advance"))]
        lines = base.splitlines(keepends=True)
        # The first turn is the one the boundary was drawn in; the Goal's automatic turn starts after it completes.
        at = next(index for index, line in enumerate(lines) if b'"task_complete"' in line) if first_turn else len(lines)
        trace.write_bytes(b"".join([*lines[:at], *rows, *lines[at:]]))
        refused = control.close_run(run.id, binding=case.binding, ports=case.ports)
        assert not refused.accepted and refused.reason is Refusal.CLOSE_INCOMPLETE and not run.exists("close.json"), refused

    shown = json.loads(printed)
    replayed = case.printed(run, 2, "advance", {"goal_reading": case.reading(run)})  # the same request answered again
    assert json.loads(replayed)["replayed"] is True and "registration" not in json.loads(replayed)["detail"]
    held_with(replayed)
    held_with(printed, first_turn=True)  # the right text, shown in the turn that was already running when the boundary was drawn
    for field, change in (("registration", lambda r: {**r, "created": False}), ("registration", lambda r: {**r, "number": 2}),
                          ("terminal", lambda r: {**r, "report_sha256": "0" * 64}), ("terminal", lambda r: {**r, "research_id": "0" * 64}),
                          ("registration", None), ("terminal", None)):
        detail = {key: value for key, value in shown["detail"].items() if key != field or change is not None}
        if change is not None:
            detail[field] = change(shown["detail"][field])
        held_with(canonical_json({**shown, "detail": detail}) + "\n")
    held_with(canonical_json({**shown, "accepted": False}) + "\n")
    held_with(canonical_json({"registration": shown["detail"]["registration"], "terminal": shown["detail"]["terminal"]}) + "\n")

    # The rollout then shows, in the automatic Goal turn, the exact text the controller printed.
    trace.write_bytes(base)
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="advance", input="request advance"),
                         execution_text(printed, "advance")])
    closed = control.close_run(run.id, binding=case.binding, ports=case.ports)
    assert closed.accepted and closed.outcome is Outcome.CLOSED and closed.detail["terminal"] == "completed", closed
    final = run.current()
    # The verdict is research's own; no measurement was reported, so the forecast and the falsifier are unknown and not guessed.
    assert final.scientific == Scientific("rejected", "unknown", "unknown", "resource")
    record = json.loads((run.dir / "close.json").read_text())
    assert record["scope"]["paths"] == [CANDIDATE_FILE] and record["scan"]["flagged"] is False and record["review_hold"] is False
    assert (run.dir / "archive/rollout.jsonl").read_bytes() == trace.read_bytes()
    assert [item.operational.phase.value for item in run.outcomes().records] == [
        "preparation", "goal", "preflight", "implementation", "evaluation", "closure"]
    control.verify_run(run)
    assert git("rev-parse", "HEAD", cwd=case.source) == case.incumbent and git("status", "--porcelain", cwd=case.source) == ""
    # The controller commit is pinned, and the route is one of the identities the run froze.
    assert git("rev-parse", "refs/mdtools-research/study-a/slot-01-controller", cwd=case.source) == case.incumbent
    assert frozen["route"] == case.spec.route == "resource"


def test_the_real_port_refuses_a_changed_research_identity_at_admission_and_at_the_next_step(case: Case, monkeypatch) -> None:
    request, brief = case.request(), case.brief()
    monkeypatch.setattr(harness, "harness_source_identity", lambda: "0" * 64)
    refused = control.admit(request, brief, binding=case.binding, ports=case.ports)
    assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason == "identity_changed" and "research.harness" in refused.detail
    monkeypatch.undo()
    monkeypatch.setattr(research, "runtime_identity", lambda config: "1" * 64)
    refused = control.admit(request, brief, binding=case.binding, ports=case.ports)
    assert refused.reason == "identity_changed" and "research.runtime" in refused.detail
    assert not case.output.exists() and case.store().claims() == []
    monkeypatch.undo()

    admitted = case.admit()
    run = case.store().run(case.store().claim_for_run(admitted.run_id))
    case.preflight(run)
    submitted = case.send(run, 1, "submit", candidate_files())
    assert submitted.accepted
    assert case.send(run, 2, "advance", {"goal_reading": case.reading(run)}).accepted and len(case.advanced) == 1
    monkeypatch.setattr(research, "runtime_identity", lambda config: "2" * 64)
    response = case.send(run, 3, "advance", {"goal_reading": case.reading(run)})
    assert response.reason is Refusal.IDENTITY_CHANGED and "research.runtime" in response.detail["detail"]
    assert len(case.advanced) == 1  # the second advance never reached a spawn
    assert run.current().outcome is Outcome.STOPPED and run.current().operational.reason == "identity_changed"


def test_the_real_port_refuses_records_it_does_not_decode(case: Case) -> None:
    spec, grant = case.request().spec, case.request().grant
    for changed_spec, changed_grant in (({**spec, "unexpected": 1}, grant), (spec, {**grant, "max_usd": 99}),
                                        (spec, {**grant, "research_id": hexed("another research")})):
        request = replace(case.request(), spec=changed_spec, grant=changed_grant)
        refused = control.admit(request, case.brief(), binding=case.binding, ports=case.ports)
        assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason == "request_invalid", refused
    assert not case.output.exists() and case.store().claims() == []


def test_the_real_port_measurements_are_empty_for_a_run_that_measured_nothing(case: Case) -> None:
    case.admit()
    port = control.BenchResearch()
    report = research.report_research(case.output)
    assert port.measurements(report) == {}
    brief = case.brief()
    assert control.evaluate_forecast(brief, port.measurements(report)) == ("unknown", "unknown")


def test_the_real_port_refuses_a_controller_commit_that_does_not_hold_the_running_sources_before_the_claim(case: Case) -> None:
    spec = replace(case.spec, controller_source_commit="1" * 40)  # a commit the product repository does not have
    grant = replace(case.grant, research_id=spec.identity)
    request = replace(case.request(), spec=json.loads(canonical_json(record_dict(spec))),
                      grant=json.loads(canonical_json(record_dict(grant))))
    refused = control.admit(request, case.brief(), binding=case.binding, ports=case.ports)
    assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason == "controller_source_mismatch", refused
    assert refused.detail == ("controller_source_commit_unavailable",)
    assert case.store().claims() == [] and not case.output.exists()  # no slot was spent and nothing was written
    # A commit that is there but holds other sources is the same refusal, with its own fixed reason.
    (case.source / "bench" / "research.py").write_text((case.source / "bench" / "research.py").read_text() + "\n# altered\n")
    git("add", "bench/research.py", cwd=case.source)
    other = case.commit()
    git("reset", "-q", "--hard", case.incumbent, cwd=case.source)  # the checkout stays at the incumbent; only the commit is another
    spec = replace(case.spec, controller_source_commit=other)
    request = replace(request, spec=json.loads(canonical_json(record_dict(spec))),
                      grant=json.loads(canonical_json(record_dict(replace(case.grant, research_id=spec.identity)))))
    refused = control.admit(request, case.brief(), binding=case.binding, ports=case.ports)
    assert refused.reason == "controller_source_mismatch" and refused.detail == ("controller_source_files_differ",), refused
    assert case.store().claims() == [] and not case.output.exists()
