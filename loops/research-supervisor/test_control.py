"""Controller lifecycle checks with doubles for every outside system.

Nothing here starts Codex, creates a Goal or grant, or reads live state. The product repository, the task corpus, the gold text
and every receipt are synthetic. The accounting replay, the quota read and the research controller are doubles; the
configuration inventory reads a synthetic Codex home with the real reader. Processes are real only where the check is about
a process: ownership by identity, a stop while an advance runs. The records and the stop path have their own checks in
``test_records.py`` and the research controller of this checkout is exercised in ``test_control_research.py``.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Callable

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import containment  # noqa: E402
import control  # noqa: E402
import launch  # noqa: E402
import records  # noqa: E402
import usage  # noqa: E402
from bench import research  # noqa: E402
from bench.candidate_sandbox import Reason, SandboxRefused  # noqa: E402
from bench.claude_shell import ContainmentError, ProcessIdentity, process_state  # noqa: E402
from bench.manifest import canonical_json, sha256_file, sha256_text  # noqa: E402
from bench.trial_records import RecordIntegrityError  # noqa: E402
from inventory import InventoryReason, InventoryRefused  # noqa: E402
import quota_reader  # noqa: E402
from quota import CLOCK_SKEW_SECONDS, QUOTA_MAX_AGE_SECONDS, QuotaBucket, QuotaObservation, QuotaReason, QuotaWindow  # noqa: E402
from quota_reader import PassiveQuotaReader, QuotaRead, QuotaReadOutcome  # noqa: E402
from records import Outcome, Refusal, Scientific  # noqa: E402
from test_records import dead  # noqa: E402

NOW = 1_800_000_000.0
GOLD = "The quarterly rollout plan ships on Tuesday afternoon"
FIXTURE_LINE = "Fixture paragraph that is deliberately distinctive wording"
SETTLEMENT = sha256_text("accepted settlement")
GIT_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid"}
needs_codex = pytest.mark.skipif(shutil.which("codex") is None, reason="codex is not installed")
GUIDE = 'pub const GUIDE: &str = "Use md read to fetch a section.";\n'
ANCHOR = "Use md read to fetch a section."
REPLACEMENT = "Use md read --section HEADING to fetch one section."
ACCEPTED = records.Outcome.AWAITING_GOAL.value
# Texts Codex 0.162.0 reads as the mention of a host skill, and texts with a dollar sign that mention nothing: what the objective and the
# first message of the run, and every path they carry, may and may not hold.
SKILL_MENTIONS = ["$user-skill", "$a", "$_x", "$9", "$a:b", "[$user-skill](skill:///x/SKILL.md)"]
NOT_MENTIONS = ["$", "$(x)", "$/x", "$.", "a$", "$$"]
# What admission asks of the research port, in order: the read-only checks and the dependency fetch come before the claim,
# the write after it.
ADMISSION = ["check", "prefetch", "initialize"]


def hexed(label: str) -> str:
    return sha256_text(label)


def digest_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(*arguments: str, cwd: Path) -> str:
    return subprocess.run(["git", *arguments], cwd=cwd, env={**GIT_ENV, "HOME": str(cwd)}, check=True,
                          capture_output=True).stdout.decode()


class Crash(BaseException):
    """Stands for the controller process dying: nothing below catches it."""


def die() -> None:
    raise Crash


class FakeResearch:
    """The research controller as a double: records calls and returns what a test sets."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.calls: list[str] = []
        self.fingerprints = {name: hexed(name) for name in ("harness", "controller", "runtime", "policy")}
        self.start = None
        self.receipt = None
        self.scope_fault_value = None
        self.report_value = None
        self.proof_value = None
        self.source_fault: str | None = None
        self.prefetch_fault = False
        self.registered = False
        self.shown: set[tuple[str, str]] = set()
        self.hooks: dict[str, Callable[[], object]] = {}

    def hook(self, name: str) -> None:
        if name in self.hooks:
            self.hooks[name]()

    def decode(self, spec, grant):
        if (set(spec) != {"research_id", "output_root", "baseline", "fingerprints", "route", "controller_source_commit"} or
                set(grant) != {"grant_id", "max_usd", "max_attempts"}):
            raise RecordIntegrityError("invalid records")
        return control.RunRecords(
            research_id=spec["research_id"], grant_id=grant["grant_id"], route=spec["route"], output_root=Path(spec["output_root"]),
            product_root=self.repo, baseline=spec["baseline"], controller_source_commit=spec["controller_source_commit"],
            corpus_commit=spec["baseline"], max_usd=Decimal(grant["max_usd"]), max_attempts=grant["max_attempts"],
            expected=dict(spec["fingerprints"]), live=False, spec=spec, grant=grant)

    def current(self, records_):
        return dict(self.fingerprints)

    def check(self, records_):
        self.calls.append("check")
        self.hook("check")
        if self.source_fault is not None:
            raise records.Refused(Refusal.CONTROLLER_SOURCE_MISMATCH, [self.source_fault])

    def prefetch(self, records_):
        self.calls.append("prefetch")
        self.hook("prefetch")
        if self.prefetch_fault:
            raise RecordIntegrityError("dependency cache preflight failed before admission")

    def initialize(self, records_):
        self.calls.append("initialize")
        self.hook("initialize")
        records_.output_root.mkdir(parents=True)

    def preflight_start_record(self, records_):
        return self.start

    def preflight_record(self, records_):
        return self.receipt

    def begin_preflight(self, records_, *, trace, goal_reading):
        self.calls.append("begin_preflight")
        with trace.open("rb") as source:
            prefix = source.readline()
        self.start = {"context": {"trace_path": str(trace), "prefix_bytes": len(prefix),
                                  "prefix_sha256": digest_of(prefix)}, "provider_calls": 0}
        self.hook("begin_preflight")
        return self.start

    def complete_preflight(self, records_, *, goal_reading):
        self.calls.append("complete_preflight")
        self.receipt = {"preflight_passed": True, "provider_calls": 0}
        self.hook("complete_preflight")
        return self.receipt

    def register(self, records_, proposal, *, goal_reading):
        self.calls.append("register")
        self.hook("register")
        created, self.registered = not self.registered, True
        return {"iteration_id": hexed("iteration"), "number": 1, "created": created, "provider_calls": 0,
                "next_action": "advance with the same supplied grant"}

    def show(self, name, receipt) -> None:
        """The rollout now shows ``receipt`` under ``name`` in the output of an ``exec`` call, as the proof reads it."""
        self.shown.add((name, canonical_json(receipt)))

    def receipt_shown(self, records_, start, name, receipt):
        self.hook("receipt_shown")
        return (name, canonical_json(receipt)) in self.shown

    def qualification_collected(self, records_, start, receipt, client):
        """The rollout shows the qualification answer collected through ``exec`` from the client it first showed still running;
        ``show`` stands for all of that here, and the real parser's rules are exercised against real traces in ``test_relay.py``."""
        return self.receipt_shown(records_, start, "qualification", receipt)

    def terminal_receipt(self, records_):
        """Research's receipt for the report as it stands; a test that has set none gets the receipt of a bare finished report."""
        return research.terminal_receipt(self.report_value or {"research_id": records_.research_id, "state": "finished"})

    def scope_fault(self, records_, candidate):
        return self.scope_fault_value

    def advance_argv(self, records_, *, interpreter, grant, goal_reading):
        self.hook("advance_argv")
        return ["advance", str(grant), str(goal_reading), "--stop-after", "1"]

    def report(self, records_):
        if self.report_value is None:
            raise RecordIntegrityError("no report")
        return self.report_value

    def verify_continuation(self, records_, evidence):
        if self.proof_value is None:
            raise RecordIntegrityError("no proof")
        return self.proof_value

    def measurements(self, report):
        return control.BenchResearch().measurements(report)


class Spawner:
    """The advance child as a real, harmless python process; ``script`` is what it prints or waits for."""

    PRINT = "import json; print(json.dumps({{'state': {state!r}, 'hold': {hold!r}, 'started_attempts': 1, 'completed_attempts': 1}}))"

    def __init__(self) -> None:
        self.processes: list[subprocess.Popen] = []
        self.argvs: list[list[str]] = []
        self.environments: list[dict[str, str]] = []
        self.script = self.PRINT.format(state="held", hold="operator_stop")

    def prints(self, state: str, hold=None) -> None:
        self.script = self.PRINT.format(state=state, hold=hold)

    def blocks(self) -> None:
        self.script = "import time; time.sleep(120)"

    def __call__(self, argv, *, cwd, env, stdout, stderr):
        self.argvs.append(list(argv))
        self.environments.append(dict(env))
        process = subprocess.Popen([sys.executable, "-I", "-c", self.script], stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=stderr, start_new_session=True, preexec_fn=control.default_interrupt)
        self.processes.append(process)
        return process

    def reap(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=30)


@dataclass
class World:
    root: Path
    repo: Path
    state: Path
    work: Path
    runs: Path
    watcher: Path
    codex_home: Path
    incumbent: str
    binding: control.Binding
    research: FakeResearch
    spawner: Spawner
    ledger: control.EnvelopeLedger
    observation: QuotaObservation | None
    now: float = NOW
    qualified: list[tuple[Path, Path, str]] = field(default_factory=list)
    probed: list[dict] = field(default_factory=list)
    ended: list[ProcessIdentity] = field(default_factory=list)
    ports: control.Ports = None
    machine: launch.Machine = None

    def store(self) -> records.Store:
        return records.Store(self.state)

    def tick(self, seconds: float = 10.0) -> None:
        self.now += seconds


def machine_ports(binding: control.Binding, machine: launch.Machine) -> dict[str, object]:
    """The ports that read the configuration layers of a machine, over the synthetic ``machine`` and not over this one."""
    launcher = launch.Launcher(machine)
    return {"inventory": control.session_inventory(binding, launcher), "prepare_launch": control.session_launch(binding, launcher)}


def make_ledger(*research_ids: str, **changes) -> control.EnvelopeLedger:
    base = dict(envelope_id="env-a", state="accounted", budget_accounted=True, usage_known=False, faults=(),
                remaining_usd=Decimal("80"), next_run_max_usd=Decimal("10"), unresolved_reservation_usd=Decimal(0),
                research_ids=frozenset(research_ids), settlements_sha256=SETTLEMENT, ledger_sha256=hexed("ledger"), observed_at=NOW)
    base.update(changes)
    return control.EnvelopeLedger(**base)


def observe(*, at: float = NOW - 30, account: str | None = "account-1", route: str = "route-a", allowed: bool | None = True,
            minutes: int = 10080, reached: str | None = None) -> QuotaObservation:
    """One passive read of the ordinary bucket, as ``quota.parse_rate_limits_response`` would give it."""
    bucket = QuotaBucket("codex", (QuotaWindow(40.0, minutes, int(NOW) + 86_400),), reached)
    return QuotaObservation(account, route, at, at + 1, allowed, "codex", (bucket,))


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = Path(os.path.realpath(tmp_path))
    repo = root / "repo"
    files = {name: "x\n" for name in containment.PRODUCT_ALLOWLIST if "." in Path(name).name}
    files.update({
        "LICENSE": "x\n", "src/lib.rs": "pub fn f() {}\n", "src/protocol.rs": GUIDE, "src/cli/read.rs": "pub fn read() {}\n",
        "src/data.rs": "pub fn data() {}\n", "tests/cli.rs": "#[test] fn t() {}\n", "tests/smoke.rs": "#[test] fn t() {}\n",
        "benches/core.rs": "fn main() {}\n", "notes.txt": "unrelated\n",
        "bench/tasks/tasks.json": json.dumps([
            {"id": "T1", "description": "synthetic", "input_files": ["bench/inputs/t1_input.md"],
             "expected_output": "bench/expected/t1_out.md"},
            {"id": "T2", "description": "synthetic", "input_files": ["bench/inputs/t2_input.md"],
             "expected_output": "bench/expected/t2_out.md"}]),
        "bench/inputs/t1_input.md": FIXTURE_LINE + "\n## Heading\nfn main() {\n", "bench/inputs/t2_input.md": "Second fixture short\n",
        "bench/expected/t1_out.md": GOLD + "\n## Heading\n- item\n" + "=" * 30 + "\n", "bench/expected/t2_out.md": "short\n"})
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git("init", "-q", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "synthetic", cwd=repo)
    incumbent = git("rev-parse", "HEAD", cwd=repo).strip()
    watcher = root / "watcher.py"
    watcher.write_text("watcher\n")
    probe = root / "secret" / "probe.txt"
    probe.parent.mkdir()
    probe.write_text("probe\n")
    codex = root / "bin" / "codex"
    codex.parent.mkdir()
    codex.write_text("#!/bin/sh\necho synthetic\n")
    codex.chmod(0o755)
    codex_home = root / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "model-x"\napproval_policy = "never"\n')
    (codex_home / "AGENTS.md").write_text("Use the brief.\n")
    state, work, runs = root / "state", root / "work", root / "runs"
    runs.mkdir()
    binding = control.Binding(
        repository=repo, state_root=state, work_root=work, runs_root=runs, study_id="study-a", envelope_id="env-a",
        policy_sha256=hexed("policy"), slots=control.STUDY_SLOTS, vocabulary_sha256=control.VOCABULARY_SHA256,
        minimum_remaining_usd=Decimal("1.5"), per_run_max_usd=Decimal("10"), accepted_settlements_sha256=SETTLEMENT,
        pinned_files={"watcher": control.PinnedFile(str(watcher), sha256_file(watcher))},
        role=control.RoleBinding("run", "model-x", "xhigh"), route_identity="route-a", account_id="account-1", window_minutes=10080,
        codex_home=codex_home, codex=str(codex), runtime_roots=(), protected_paths=(), qualification_probe=probe,
        agent_environment={"CARGO_BUILD_JOBS": "1", "PATH": "/usr/bin:/bin"}, envelope_command=("true",), interpreter=sys.executable)
    built = World(root, repo, state, work, runs, watcher, codex_home, incumbent, binding, FakeResearch(repo), Spawner(),
                  make_ledger(), observe())

    def qualify(config, *, export, scratch, protected_probe, codex, home=None, overrides=()):
        built.qualified.append((export, scratch, codex))
        built.probed.append({"home": home, "overrides": list(overrides)})
        return {"export_writable": True}

    def end_owned(identity):
        built.ended.append(identity)
        return "interrupted"

    machine = built.machine = launch.Machine.rooted(root / "machine")
    built.ports = control.Ports(
        research=built.research, envelope=lambda: built.ledger, quota=lambda route: built.observation, **machine_ports(binding, machine),
        qualify=qualify, end_owned=end_owned, popen=built.spawner, clock=lambda: built.now)
    yield built
    built.spawner.reap()


def make_brief(world: World, **overrides) -> control.Brief:
    original = (world.repo / "src/protocol.rs").read_bytes()
    body = dict(
        mechanism_class="guidance_text", product_surface="agent_reference", direction="decrease",
        mechanism="Name the section flag in the read example.", route="resource",
        forecast=control.Forecast("cost_difference", "percent", -30, -5),
        falsifier=control.Falsifier("success_difference", "points", "lt", -5),
        allowed_files=("src/protocol.rs",), acceptance_tests=("cli_guidance",), prior_results=(), repeat_of=(),
        text_only=(control.TextEdit("src/protocol.rs", digest_of(original), ANCHOR, REPLACEMENT, digest_of(REPLACEMENT.encode())),))
    body.update(overrides)
    return control.Brief(**body)


def open_brief(world: World, **overrides) -> control.Brief:
    """A brief that is not text-only: two files, free-form candidate."""
    return make_brief(world, **{"allowed_files": ("src/cli/read.rs", "src/protocol.rs"), "text_only": None, **overrides})


def second_brief(world: World, **overrides) -> control.Brief:
    """A brief that is a different mechanism from ``make_brief``'s, so it needs no repeat label."""
    return make_brief(world, **{"mechanism_class": "output_shape", "text_only": None, "allowed_files": ("src/cli/read.rs",), **overrides})


def fake_spec(world: World, research_id: str, output_root: Path, *, route: str = "resource") -> dict:
    """The research definition the fake port decodes: the incumbent is both the product baseline and the controller commit."""
    return {"research_id": research_id, "output_root": str(output_root), "baseline": world.incumbent, "route": route,
            "controller_source_commit": world.incumbent, "fingerprints": dict(world.research.fingerprints)}


def make_request(world: World, brief: control.Brief, *, slot: int = 1, label: str = "a", authority=None,
                 **overrides) -> control.AdmissionRequest:
    spec = fake_spec(world, hexed(label + " research"), world.runs / f"run-{label}", route=brief.route)
    grant = {"grant_id": hexed(label + " grant"), "max_usd": "10", "max_attempts": 100}
    body = dict(study_id="study-a", slot=slot, route=brief.route, brief_sha256=brief.identity, policy_sha256=world.binding.policy_sha256,
                authority=authority or control.StartAuthority("explicit", f"start {label}", "study-a", "env-a", None),
                incumbent=world.incumbent, role=world.binding.role, spec=spec, grant=grant)
    body.update(overrides)
    return control.AdmissionRequest(**body)


def admit(world: World, brief=None, *, slot: int = 1, label: str = "a", ports=None, **overrides):
    brief = brief or make_brief(world)
    request = make_request(world, brief, slot=slot, label=label, **overrides)
    return control.admit(request, brief, binding=world.binding, ports=ports or world.ports), request, brief


def admitted(world: World, brief=None, **kwargs) -> records.Run:
    result, _, _ = admit(world, brief, **kwargs)
    assert result.outcome == ACCEPTED, result
    return world.store().run(world.store().claim_for_run(result.run_id))


def reading(run: records.Run, **goal: object) -> dict[str, object]:
    return {"goal": {"status": "active", "objective": (run.dir / "objective.txt").read_text(), "threadId": "thread-1", "createdAt": 1,
                     **goal}}


def trace_file(world: World, lines: int = 4) -> Path:
    path = world.root / "rollout.jsonl"
    path.write_text("".join(json.dumps({"line": index}) + "\n" for index in range(lines)))
    return path


def preflight(world: World, run: records.Run) -> records.Run:
    started = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert started.accepted and started.outcome is Outcome.AWAITING_PREFLIGHT, started
    finished = control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports)
    assert finished.accepted and finished.outcome is Outcome.ACTIVE, finished
    return run


def send(world: World, run: records.Run, sequence: int, verb: str, payload: dict[str, object], **extra: object) -> records.Response:
    return control.handle_request({"run_id": run.id, "sequence": sequence, "verb": verb, "payload": payload, **extra},
                                  binding=world.binding, ports=world.ports)


def stop(world: World, run: records.Run, *, sequence: int = 1, reason: str = "agent_stop", ports=None) -> records.Response:
    return records.request_stop(run, reason=reason, sequence=sequence, ending=ports or world.ports)


def candidate_refs(world: World) -> list[str]:
    """The references that hold an imported candidate. Admission pins the controller commit under the same prefix; that
    reference is not a candidate."""
    listed = git("for-each-ref", "--format=%(refname)", "refs/mdtools-research", cwd=world.repo).split()
    return [name for name in listed if not name.endswith("-controller")]


def files_payload(files: dict[str, bytes]) -> dict[str, object]:
    return {"files": [{"path": path, "content_b64": base64.b64encode(content).decode()} for path, content in files.items()]}


def exact_text(world: World) -> bytes:
    return (world.repo / "src/protocol.rs").read_text().replace(ANCHOR, REPLACEMENT, 1).encode()


def submit_exact(world: World, run: records.Run, sequence: int = 1) -> records.Response:
    return send(world, run, sequence, "submit", files_payload({"src/protocol.rs": exact_text(world)}))


def advance(world: World, run: records.Run, sequence: int) -> records.Response:
    return send(world, run, sequence, "advance", {"goal_reading": reading(run)})


def continuation_proof(run: records.Run) -> dict:
    start = control.preflight_start_of(run)
    context = start["context"]
    through = Path(context["trace_path"]).read_bytes()[:40]
    prefix = context["prefix_bytes"]
    assert 0 < prefix < len(through)
    return {"continuation_verified": True, "research_id": run.claim.research_id,
            "trace_verified_bytes": len(through), "start_sha256": control.digest(start),
            "trace_prefix_sha256": digest_of(through[:prefix]), "trace_suffix_sha256": digest_of(through[prefix:])}


def finish_report(run: records.Run, candidate: str, world: World, *, verdict: str = "inconclusive", **measurements) -> None:
    world.research.report_value = {
        "research_id": run.claim.research_id, "state": "finished", "hold": None, "started_attempts": 12, "completed_attempts": 12,
        "reserved_api_equivalent_usd": "0", "spent_api_equivalent_usd": "3.2", "usage_known": True,
        "decisions": [{"iteration_id": hexed("iteration"), "baseline": world.incumbent, "candidate": candidate, "verdict": verdict}],
        "measurements": measurements or {"cost_difference:percent": "-12.5", "success_difference:points": "-1.0"}}
    world.research.proof_value = continuation_proof(run)
    world.ledger = make_ledger(run.claim.research_id)


def ready_to_close(world: World, brief=None, **kwargs) -> tuple[records.Run, str | None]:
    run = admitted(world, brief, **kwargs)
    preflight(world, run)
    if brief is None or brief.text_only:
        assert submit_exact(world, run).accepted
    candidate = run.submission().candidate if run.exists("submission.json") else None
    if candidate:
        finish_report(run, candidate, world)
    return run, candidate


def close(world: World, run: records.Run) -> records.Response:
    return control.close_run(run.id, binding=world.binding, ports=world.ports)


def closed_first(world: World, *, label: str = "a", slot: int = 1) -> records.Run:
    """A first run, stopped and closed, with the ledger updated to include it: the next admission may start."""
    run = admitted(world, label=label, slot=slot)
    stop(world, run)
    assert close(world, run).accepted
    world.ledger = make_ledger(run.claim.research_id)
    return run


def refused(world: World, request, brief, reason: Refusal, *, detail: str = None, ports=None, binding=None):
    claims = len(world.store().claims())
    result = control.admit(request, brief, binding=binding or world.binding, ports=ports or world.ports)
    assert result.outcome is Outcome.REFUSED_BEFORE_START and result.reason == reason.value, result
    if detail is not None:
        assert detail in result.detail, result.detail
    assert len(world.store().claims()) == claims
    assert not control.work_directory(world.binding, request.identity).exists()
    assert result.run_id is None and result.evidence_sha256 is not None and result.agent is None and result.objective is None
    return result


def live_child() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                            preexec_fn=control.default_interrupt)


def identity_of(process: subprocess.Popen) -> ProcessIdentity:
    return process_state(process.pid).identity


def record_owned(run: records.Run, label: str, identity: ProcessIdentity) -> None:
    run.publish(f"owned/{label}.json", records.OwnedRecord(label, identity))


def unreadable(pid: int):
    raise ContainmentError("cannot establish process identity")  # what proc_pidinfo does for another user's process


def plant_registry(world: World, identity: ProcessIdentity, name: str = "old") -> None:
    registry = world.runs / name / "iterations/1/canary/campaign/attempts/a/workspace/control/registry"
    registry.mkdir(parents=True)
    (registry / "closed").write_text(json.dumps({"owner": {"pid": identity.pid, "seconds": identity.seconds,
                                                           "microseconds": identity.microseconds}}))


def loaded(run: records.Run, name: str) -> dict[str, object]:
    return json.loads((run.dir / name).read_text())


def test_the_registry_vocabulary_is_the_four_classes_and_surfaces_the_earlier_runs_used() -> None:
    assert control.MECHANISM_CLASSES == ("guidance_text", "flag_surface", "error_recovery", "output_shape")
    assert control.PRODUCT_SURFACES == ("agent_reference", "cli_flags", "cli_errors", "cli_output")


def test_every_class_and_surface_of_the_vocabulary_makes_a_brief(world: World) -> None:
    for mechanism_class in control.MECHANISM_CLASSES:
        assert make_brief(world, mechanism_class=mechanism_class, text_only=None).mechanism_class == mechanism_class
    for surface in control.PRODUCT_SURFACES:
        assert make_brief(world, product_surface=surface, text_only=None).product_surface == surface


def test_the_registry_key_is_a_coarse_repeat_trigger_and_not_the_identity_of_a_mechanism(world: World) -> None:
    one = open_brief(world, mechanism="Name the section flag in the read example.")
    other = open_brief(world, mechanism="Describe a completely different recipe for reading a section.")
    assert one.registry_key == other.registry_key and one.identity != other.identity  # different ideas can collide
    with_a_test = open_brief(world, mechanism=one.mechanism, allowed_files=("src/cli/read.rs", "src/protocol.rs", "tests/cli.rs"))
    assert with_a_test.registry_key != one.registry_key  # and the same recipe escapes it by naming one more file


def test_registry_key_is_deterministic_in_frozen_words_and_sorted_files() -> None:
    key = control.registry_key("guidance_text", "cli_output", "decrease", ["src/b.rs", "src/a.rs"])
    assert key == control.registry_key("guidance_text", "cli_output", "decrease", ["src/a.rs", "src/b.rs"])
    assert key != control.registry_key("guidance_text", "cli_output", "increase", ["src/a.rs", "src/b.rs"])
    assert key != control.registry_key("output_shape", "cli_output", "decrease", ["src/a.rs", "src/b.rs"])
    assert key != control.registry_key("guidance_text", "cli_errors", "decrease", ["src/a.rs", "src/b.rs"])
    assert key != control.registry_key("guidance_text", "cli_output", "decrease", ["src/a.rs"])


@pytest.mark.parametrize("change", [
    {"mechanism_class": "new_synonym"}, {"product_surface": "somewhere"}, {"direction": "sideways"}, {"route": "either"},
    # The classes and surfaces no earlier run used are not in the vocabulary until a distinct hypothesis needs them.
    {"mechanism_class": "default_behavior"}, {"mechanism_class": "validation_message"}, {"product_surface": "data_projection"},
    {"product_surface": "protocol_schema"},
    {"mechanism": ""}, {"mechanism": "x" * 2001}, {"allowed_files": (), "text_only": None},
    {"allowed_files": ("src/protocol.rs", "src/cli/read.rs"), "text_only": None},
    {"allowed_files": ("src/protocol.rs", "src/protocol.rs"), "text_only": None},
    {"allowed_files": ("bench/expected/t1_out.md",), "text_only": None},
    {"allowed_files": ("bench/inputs/t5_progress.md",), "text_only": None},
    {"allowed_files": (".git/config",), "text_only": None}, {"allowed_files": ("../src/lib.rs",), "text_only": None},
    {"allowed_files": ("docs/plan.md",), "text_only": None}, {"acceptance_tests": ()}, {"acceptance_tests": ("not a name!",)},
    {"prior_results": (control.PriorResult(2, Scientific()), control.PriorResult(1, Scientific()))}, {"repeat_of": (3,)},
    # Named by the product allowlist but not by research's scope: the slot would be spent on a submission research refuses.
    {"allowed_files": ("Cargo.toml",), "text_only": None}, {"allowed_files": ("src/lib.rs",), "text_only": None},
    {"allowed_files": ("LICENSE",), "text_only": None}, {"allowed_files": ("CHANGELOG.md",), "text_only": None},
    {"allowed_files": ("tests/smoke.rs",), "text_only": None}, {"allowed_files": ("src/cli",), "text_only": None},
    {"allowed_files": ("benches/core.rs",), "text_only": None}])
def test_brief_outside_the_frozen_shape_is_refused(world: World, change: dict[str, object]) -> None:
    with pytest.raises(RecordIntegrityError):
        make_brief(world, **change)


@pytest.mark.parametrize("path", ["src/protocol.rs", "src/data.rs", "src/cli/read.rs", "src/cli/deep/other.rs", "tests/cli.rs",
                                  "tests/cli_output.rs"])
def test_a_brief_may_name_exactly_the_files_research_lets_a_candidate_change(world: World, path: str) -> None:
    assert research.path_in_scope(path)
    assert make_brief(world, allowed_files=(path,), text_only=None).allowed_files == (path,)


def test_a_brief_the_scope_accepts_is_a_submission_research_accepts(world: World) -> None:
    """The brief's rule and ``research.scope_fault`` are one rule: no file one accepts is refused by the other."""
    brief = open_brief(world, allowed_files=("src/cli/read.rs", "src/data.rs", "src/protocol.rs", "tests/cli.rs"))
    files = {path: (world.repo / path).read_bytes() + b"// edit\n" for path in brief.allowed_files}
    commit = control.import_candidate(world.repo, world.incumbent, files, when=1, reference="refs/mdtools-research/x/slot-01",
                                      check=lambda candidate: None)
    spec = SimpleNamespace(product_root=str(world.repo), initial_baseline=world.incumbent)  # all that scope_fault reads
    assert research.scope_fault(spec, commit) is None


def test_forecast_falsifier_and_text_edit_are_checked(world: World) -> None:
    for bad in (lambda: control.Forecast("cost_difference", "percent", 5, -5), lambda: control.Forecast("cost_difference", "points", -5, 5),
                lambda: control.Forecast("cost_difference", "percent", float("nan"), 5),
                lambda: control.Forecast("cost_difference", "percent", float("inf"), float("inf")),
                lambda: control.Forecast("made_up", "percent", 0, 1), lambda: control.Forecast("cost_difference", "percent", True, 5),
                lambda: control.Falsifier("success_difference", "points", "matches", 1),
                lambda: control.Falsifier("success_difference", "percent", "lt", 1),
                lambda: control.TextEdit("src/protocol.rs", hexed("f"), ANCHOR, REPLACEMENT, hexed("other")),
                lambda: control.TextEdit("docs/plan.md", hexed("f"), "a", "b", digest_of(b"b")),
                lambda: control.TextEdit("bench/inputs/t5_progress.md", hexed("f"), "a", "b", digest_of(b"b")),
                lambda: make_brief(world, text_only=(control.TextEdit("src/lib.rs", hexed("f"), "a", "b", digest_of(b"b")),))):
        with pytest.raises(RecordIntegrityError):
            bad()


def test_the_measurement_vocabulary_has_one_owner(world: World) -> None:
    for key in research.MEASUREMENT_KEYS:
        metric, units = key.split(":")
        assert control.Forecast(metric, units, 0, 1).metric == metric and control.Falsifier(metric, units, "lt", 0).units == units
    assert {key.split(":")[0] for key in research.MEASUREMENT_KEYS} == {
        "success_difference", "cost_difference", "token_difference", "bash_call_difference"}
    with pytest.raises(RecordIntegrityError):  # the old name counted every tool call; it counted only Bash calls, and is gone
        control.Forecast("tool_call_difference", "count", 0, 1)
    # The frozen vocabulary a binding names covers the measurement names, so renaming one is a different vocabulary.
    assert control.VOCABULARY_SHA256 == sha256_text(canonical_json({
        "classes": control.MECHANISM_CLASSES, "surfaces": control.PRODUCT_SURFACES, "directions": control.DIRECTIONS,
        "routes": research.stats.ROUTES, "measurements": list(research.MEASUREMENT_KEYS), "operators": sorted(control.FALSIFIER_OPERATORS)}))
    assert "bash_call_difference:count" in research.MEASUREMENT_KEYS and control.stats.ROUTES == research.stats.ROUTES


def test_brief_round_trips_with_a_stable_identity(world: World) -> None:
    prior = (control.PriorResult(1, Scientific("inconclusive", "inside", "false", "resource")),)
    for brief in (make_brief(world), open_brief(world), open_brief(world, prior_results=prior, repeat_of=(1,))):
        again = control.Brief.from_dict(json.loads(canonical_json(records.jsonable(brief))))
        assert again == brief and again.identity == brief.identity
    with pytest.raises(RecordIntegrityError):
        control.Brief.from_dict({**records.jsonable(make_brief(world)), "argv": ["sh"]})
    with pytest.raises(RecordIntegrityError):
        control.Brief.from_dict({**records.jsonable(make_brief(world)), "forecast": {"metric": "cost_difference"}})


@pytest.mark.parametrize("measured,low,high,expected", [
    ("-12", -30, -5, "inside"), ("-5", -30, -5, "inside"), ("-30", -30, -5, "inside"), ("-4.9", -30, -5, "outside"),
    ("-31", -30, -5, "outside"), (None, -30, -5, "unknown")])
def test_forecast_outcome_from_receipts(world: World, measured, low, high, expected) -> None:
    brief = make_brief(world, forecast=control.Forecast("cost_difference", "percent", low, high))
    value = None if measured is None else Decimal(measured)
    assert control.evaluate_forecast(brief, {"cost_difference:percent": value})[0] == expected


@pytest.mark.parametrize("measured,expected", [("-6", "true"), ("-5", "false"), ("2", "false"), (None, "unknown")])
def test_falsifier_predicate_is_evaluated_not_read(world: World, measured, expected) -> None:
    value = None if measured is None else Decimal(measured)
    assert control.evaluate_forecast(make_brief(world), {"success_difference:points": value})[1] == expected
    assert control.evaluate_forecast(make_brief(world), {})[1] == "unknown"


@pytest.mark.parametrize("op,measured,threshold,expected", [
    ("lt", "1", 2, "true"), ("lt", "2", 2, "false"), ("le", "2", 2, "true"), ("gt", "3", 2, "true"), ("gt", "2", 2, "false"),
    ("ge", "2", 2, "true"), ("ge", "1", 2, "false")])
def test_every_falsifier_operator_means_what_its_name_says(world: World, op, measured, threshold, expected) -> None:
    brief = make_brief(world, falsifier=control.Falsifier("success_difference", "points", op, threshold))
    assert control.evaluate_forecast(brief, {"success_difference:points": Decimal(measured)})[1] == expected


def test_the_binding_names_the_slot_count_and_vocabulary_this_code_enforces(world: World) -> None:
    assert world.binding.slots == control.STUDY_SLOTS == 10
    for change in ({"slots": 11}, {"slots": 9}, {"vocabulary_sha256": hexed("another vocabulary")}):
        with pytest.raises(RecordIntegrityError):
            replace(world.binding, **change)


def test_the_quota_route_and_executable_are_part_of_the_binding(world: World) -> None:
    for change in ({"account_id": "account-2"}, {"window_minutes": 300}, {"route_identity": "route-b"}, {"codex": "/usr/bin/true"},
                   {"codex_home": world.root}):
        assert replace(world.binding, **change).identity != world.binding.identity
    for change in ({"window_minutes": 0}, {"window_minutes": -5}, {"account_id": ""}, {"route_identity": ""}, {"codex": "codex"},
                   {"codex_home": Path("relative")}):
        with pytest.raises(RecordIntegrityError):
            replace(world.binding, **change)


def test_a_binding_file_loads_and_rejects_relative_or_unsafe_values(world: World, tmp_path: Path) -> None:
    body = records.jsonable(world.binding)
    path = tmp_path / "binding.json"
    path.write_text(canonical_json(body))
    assert control.load_binding(path) == world.binding and control.load_binding(path).identity == world.binding.identity
    for change in ({"repository": "relative/repo"}, {"study_id": "has space"}, {"interpreter": "python"}, {"unexpected": 1},
                   {"envelope_command": []}, {"runtime_roots": ["relative"]}, {"agent_environment": {"CARGO_BUILD_JOBS": 1}},
                   {"per_run_max_usd": "0"}, {"minimum_remaining_usd": "-1"}, {"policy_sha256": "short"}, {"slots": 11},
                   {"per_run_max_usd": "not a number"},
                   {"vocabulary_sha256": hexed("x")}, {"codex": "codex"}, {"window_minutes": 0},
                   {"role": {**body["role"], "role": "theory"}},
                   {"role": {**body["role"], "role": "nobody"}}, {"per_run_max_usd": 10}):
        path.write_text(canonical_json({**body, **change}))
        with pytest.raises(RecordIntegrityError):
            control.load_binding(path)
    del body["account_id"]
    path.write_text(canonical_json(body))
    with pytest.raises(RecordIntegrityError):
        control.load_binding(path)


def test_the_role_is_checked_against_the_usage_vocabulary() -> None:
    assert control.RoleBinding("run", "m", "e").role is usage.Role.RUN
    for role in ("theory", "nobody", "", "Run"):
        with pytest.raises(RecordIntegrityError):
            control.RoleBinding(role, "m", "e")


def test_valid_start_through_close(world: World) -> None:
    brief = make_brief(world)
    result, request, _ = admit(world, brief)
    assert result.outcome is Outcome.AWAITING_GOAL and not result.replayed and result.slot == 1
    run = world.store().run(world.store().claim_for_run(result.run_id))
    assert world.store().claim_path(1).is_file() and run.claim.request_sha256 == request.identity
    assert result.objective == (run.dir / "objective.txt").read_text()
    assert run.claim.research_id in result.objective and run.id in result.objective and brief.identity in result.objective
    assert not any(character in result.objective for character in "&<>")
    assert world.research.calls == ADMISSION and len(world.qualified) == 1 and world.qualified[0][2] == world.binding.codex
    export = control.work_directory(world.binding, request.identity) / "export"
    assert containment.verify_export(export) and not (export / ".git").exists()
    assert (export.parent / "config.toml").is_file() and (export.parent / "view/brief.json").is_file()
    assert result.agent == control.agent_paths(export.parent) and Path(result.agent.export) == export
    assert str(export) in Path(result.agent.config).read_text()
    assert control.admit(request, brief, binding=world.binding, ports=world.ports).agent == result.agent

    wrong = {"goal": {"status": "active", "objective": "other", "threadId": "t", "createdAt": 1}}
    rejected = control.preflight_start(run.id, goal_reading=wrong, trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert not rejected.accepted
    assert run.current().outcome is Outcome.AWAITING_GOAL
    world.tick()
    preflight(world, run)
    assert world.research.calls == [*ADMISSION, "begin_preflight", "complete_preflight"]
    binding = loaded(run, "session-binding.json")
    assert binding == {"run": run.id, "role": "run", "model": "model-x", "effort": "xhigh", "session_id": "thread-1",
                       "brief": brief.identity}

    head, status = git("rev-parse", "HEAD", cwd=world.repo), git("status", "--porcelain", cwd=world.repo)
    world.tick()
    submitted = submit_exact(world, run)
    assert submitted.accepted, submitted
    candidate = submitted.detail["candidate"]
    assert git("rev-parse", "HEAD", cwd=world.repo) == head and git("status", "--porcelain", cwd=world.repo) == status
    assert git("rev-parse", candidate + "^", cwd=world.repo).strip() == world.incumbent
    assert git("diff", "--name-only", world.incumbent, candidate, cwd=world.repo).split() == ["src/protocol.rs"]

    world.tick(30)
    first = advance(world, run, 2)
    assert first.accepted and len(world.spawner.argvs) == 1
    # The advance that registered the proposal shows research's registration receipt, verbatim; a run still going has no terminal one.
    assert first.detail["registration"] == {"iteration_id": hexed("iteration"), "number": 1, "created": True, "provider_calls": 0,
                                            "next_action": "advance with the same supplied grant"}
    assert "terminal" not in first.detail and first.detail["finished"] is False
    world.spawner.prints("finished")
    finish_report(run, candidate, world, verdict="inconclusive")
    world.tick(30)
    last = advance(world, run, 3)
    assert last.accepted
    # The finishing advance shows only the compact terminal receipt: the digest of the replayed report, not the report.
    assert last.detail["terminal"] == research.terminal_receipt(world.research.report_value) and "registration" not in last.detail
    assert set(last.detail["terminal"]) == {"schema", "record", "research_id", "report_sha256"}
    assert "inconclusive" not in canonical_json(records.jsonable(last)) and "measurements" not in canonical_json(records.jsonable(last))
    assert len(canonical_json(records.jsonable(last))) < 1024
    world.tick(5)
    closed = close(world, run)
    assert closed.accepted and closed.outcome is Outcome.CLOSED and closed.detail["terminal"] == "completed"
    record = loaded(run, "close.json")
    assert record["scientific"] == {"label": "inconclusive", "forecast": "inside", "falsifier": "false", "route": "resource"}
    assert record["scan"]["flagged"] is False and record["review_hold"] is False
    assert record["scope"] == {"candidate": candidate, "paths": ["src/protocol.rs"], "within_allowed": True, "text_exact": True}
    diff = (run.dir / "archive/diff.patch").read_bytes()
    assert diff == git("diff", "--no-renames", "--binary", "--no-color", world.incumbent, candidate, cwd=world.repo).encode()
    assert record["diff"]["sha256"] == digest_of(diff)
    rollout = (run.dir / "archive/rollout.jsonl").read_bytes()
    assert rollout == (world.root / "rollout.jsonl").read_bytes()[:40] and record["rollout"]["range"] == [0, 40]
    chain = run.outcomes()
    final = chain.last
    assert final.outcome is Outcome.CLOSED and final.evidence_sha256 == digest_of((run.dir / "close.json").read_bytes())
    assert final.scientific == Scientific("inconclusive", "inside", "false", "resource") and final.accounting.usage_known is False
    assert [item.outcome.value for item in chain.records] == ["awaiting_goal", "awaiting_preflight", "active", "active", "active",
                                                              "active", "active", "closed"]
    assert [item.operational.phase.value for item in chain.records] == [
        "preparation", "goal", "preflight", "implementation", "evaluation", "implementation", "evaluation", "closure"]
    intervals = records.phase_intervals(run, chain)
    assert intervals[0].start == float(run.claim.admitted_at) and intervals[-1].end == world.now
    assert all(earlier.end == later.start for earlier, later in zip(intervals, intervals[1:]))  # nothing unattributed, nothing doubled
    control.verify_run(run)
    assert git("rev-parse", "HEAD", cwd=world.repo) == head and git("status", "--porcelain", cwd=world.repo) == status


def test_admission_keeps_what_it_observed_as_evidence(world: World) -> None:
    run = admitted(world)
    evidence = json.loads(world.store().evidence_path(run.claim.evidence_sha256).read_text())
    projection = world.observation.projection(now=NOW)
    assert evidence["quota"] == projection and projection["account"] == world.observation.account_digest
    assert "account-1" not in json.dumps(evidence)  # the account id itself never leaves the observation
    assert evidence["quota_decision"]["verdict"] == "allowed" and evidence["quota_decision"]["reason"] == "ordinary_usage_allowed"
    frozen = loaded(run, "identities.json")
    assert evidence["inventory_sha256"] == frozen["inventory"] == loaded(run, "inventory.json")["digest"]
    assert {entry["label"] for entry in loaded(run, "inventory.json")["entries"]} >= {"codex-executable", "codex-config", "agents-md"}
    assert evidence["identities_sha256"] == run.claim.identities_sha256 == records.digest(frozen)
    assert frozen["incumbent_tree"] == run.claim.incumbent_tree == git("rev-parse", "HEAD^{tree}", cwd=world.repo).strip()
    assert records.digest(evidence) == run.claim.evidence_sha256
    for name in ("checked", "identities_checked"):
        assert name not in evidence
    assert "binding_sha256" not in json.dumps(records.jsonable(run.claim))


def test_a_refusal_keeps_the_evidence_gathered_before_it(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.observation = observe(allowed=False)
    result = refused(world, request, brief, Refusal.QUOTA_UNAVAILABLE, detail="ordinary_usage_denied")
    saved = json.loads((world.store().root / "refusals/0001.json").read_text())
    assert saved["evidence_sha256"] == result.evidence_sha256 and saved["operational"]["phase"] == "preparation"
    assert saved["operational"]["reason"] == "quota_unavailable" and saved["outcome"] == "refused_before_start"
    expected = records.digest({"request_sha256": request.identity, "reason": "quota_unavailable", "detail": ["ordinary_usage_denied"],
                               "quota": world.observation.projection(now=NOW)})
    assert result.evidence_sha256 == expected


@pytest.mark.parametrize("outcome, code", [(QuotaReadOutcome.TIMEOUT, None), (QuotaReadOutcome.REJECTED, -32600),
                                            (QuotaReadOutcome.START_FAILED, None), (QuotaReadOutcome.HOME_MISMATCH, None)])
def test_a_passive_read_that_observed_nothing_refuses_with_the_evidence_of_any_source_that_returned_nothing(world: World, monkeypatch, outcome,
                                                                                                            code) -> None:
    """Why a read saw nothing is not kept in the refusal's evidence: a refusal keeps only the digest of it, so the reason would be
    unreadable there. ``qualify.admit_command`` shows it on the error stream, where it can be read."""
    brief = make_brief(world)
    request = make_request(world, brief)
    monkeypatch.setattr(quota_reader, "read_quota", lambda *args, **kwargs: QuotaRead(outcome, error_code=code))
    reader = PassiveQuotaReader.for_binding(world.binding)
    result = refused(world, request, brief, Refusal.QUOTA_UNAVAILABLE, detail="no_observation", ports=replace(world.ports, quota=reader))
    expected = records.digest({"request_sha256": request.identity, "reason": "quota_unavailable", "detail": ["no_observation"]})
    assert result.evidence_sha256 == expected and reader.last.outcome is outcome


def test_a_good_read_adds_only_its_observation_and_the_controller_names_no_reader_class(world: World, monkeypatch) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    plain = refused(world, request, brief, Refusal.QUOTA_UNAVAILABLE, detail="no_observation",
                    ports=replace(world.ports, quota=lambda route: None))  # a double that returns nothing says nothing more
    assert plain.evidence_sha256 == records.digest({"request_sha256": request.identity, "reason": "quota_unavailable",
                                                    "detail": ["no_observation"]})
    monkeypatch.setattr(quota_reader, "read_quota", lambda *args, **kwargs: QuotaRead(QuotaReadOutcome.OBSERVED, world.observation))
    run = admitted(world, ports=replace(world.ports, quota=PassiveQuotaReader.for_binding(world.binding)))
    assert "quota_read" not in json.loads(world.store().evidence_path(run.claim.evidence_sha256).read_text())
    code = Path(control.__file__).read_text()
    assert "PassiveQuotaReader" not in code and "import quota_reader" not in code and "from quota_reader" not in code
    assert "ReadReporting" not in code and "read_report" not in code  # the controller keeps nothing of how a source reports its read


def test_the_schedule_size_and_the_latest_advance_each_have_one_definition(world: World) -> None:
    import qualify
    import relay
    run = admitted(world)
    assert control.SCHEDULED_STARTS == 578
    assert not hasattr(relay, "SCHEDULED_STARTS") and not hasattr(qualify, "SCHEDULE_ATTEMPTS")  # no other module names it again
    here = Path(control.__file__).resolve().parent
    for name in ("relay.py", "qualify.py"):
        code = (here / name).read_text()
        assert "len(research.TASKS) *" not in code and "def _last_advance" not in code, name  # the schedule is computed in control only
    assert control.last_advance(run) is None
    preflight(world, run)
    assert submit_exact(world, run).accepted and advance(world, run, 2).accepted
    assert control.last_advance(run) == run.load("advance/0002-result.json")


def test_a_repeat_of_a_request_shows_no_receipt_of_any_kind() -> None:
    assert control.RECEIPT_NAMES == (research.REGISTRATION, research.TERMINAL, "qualification")
    shown = {**{name: {"number": 1} for name in control.RECEIPT_NAMES}, "finished": True}
    response = records.Response(True, "r", 1, "advance", None, None, False, shown)
    repeat = control.without_receipts(response)
    assert repeat.replayed is True and repeat.detail == {"finished": True} and response.detail["qualification"] == {"number": 1}


def test_the_records_of_a_run_that_other_modules_read_are_read_through_the_controller(world: World) -> None:
    run = admitted(world)
    assert not control.registered(run) and not control.preflighted(run) and not control.preflight_started(run)
    assert control.session_binding_of(run) is None and control.advance_steps(run) == (set(), set())
    assert control.admission_evidence(world.store(), run.claim) == json.loads(world.store().evidence_path(run.claim.evidence_sha256).read_text())
    preflight(world, run)
    assert control.preflight_started(run) and control.preflighted(run) and not control.registered(run)
    assert control.preflight_start_of(run) == run.load("preflight-start.json")
    assert control.session_binding_of(run) == records.make(usage.SessionBinding, run.load("session-binding.json"), "binding", role=usage.Role)
    assert submit_exact(world, run).accepted and advance(world, run, 2).accepted
    assert control.registered(run) and control.advance_steps(run) == ({"0002"}, {"0002"})
    records.write_once(run.dir / "advance" / "0003-started.json", records.json_bytes({"sequence": 3}))  # a step that began and left no result
    assert control.advance_steps(run) == ({"0002", "0003"}, {"0002"})
    assert (run.dir / control.REGISTERED_FILE).is_file() and (run.dir / control.PREFLIGHT_FILE).is_file()


def test_admission_refuses_an_altered_identity_and_consumes_no_slot(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.watcher.write_text("changed\n")
    refused(world, request, brief, Refusal.IDENTITY_CHANGED, detail="watcher")
    world.watcher.write_text("watcher\n")
    world.research.fingerprints["harness"] = hexed("edited harness")
    refused(world, request, brief, Refusal.IDENTITY_CHANGED, detail="research.harness")
    world.research.fingerprints["harness"] = hexed("harness")
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL
    assert world.research.calls.count("initialize") == 1


def test_admission_refuses_a_definition_that_froze_another_policy_than_the_binding_approves(world: World) -> None:
    # The definition and the research code agree on a policy, so every identity check holds; the binding approved another.
    brief = make_brief(world)
    world.research.fingerprints["policy"] = hexed("other policy")
    refused(world, make_request(world, brief), brief, Refusal.BINDING_MISMATCH, detail="spec_policy")
    world.research.fingerprints["policy"] = world.binding.policy_sha256
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL  # the approved policy admits


def test_admission_refuses_changed_policy_study_role_and_unbounded_build_jobs(world: World) -> None:
    brief = make_brief(world)
    refused(world, make_request(world, brief, policy_sha256=hexed("other policy")), brief, Refusal.BINDING_MISMATCH)
    refused(world, make_request(world, brief, study_id="study-b"), brief, Refusal.BINDING_MISMATCH)
    refused(world, make_request(world, brief, role=control.RoleBinding("run", "model-y", "xhigh")), brief, Refusal.BINDING_MISMATCH)
    refused(world, make_request(world, brief, route="correctness"), brief, Refusal.BINDING_MISMATCH)
    request = make_request(world, brief)
    loose = replace(world.binding, agent_environment={"CARGO_BUILD_JOBS": "4"})
    refused(world, request, brief, Refusal.BUILD_JOBS_UNBOUNDED, binding=loose)
    assert world.store().claims() == []
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL
    assert world.store().study_path().is_file()
    study = json.loads(world.store().study_path().read_text())
    assert study["slots"] == 10 and study["vocabulary_sha256"] == control.VOCABULARY_SHA256
    other = second_brief(world)
    refused(world, make_request(world, other, slot=2, label="b"), other, Refusal.STUDY_MISMATCH,
            binding=replace(world.binding, envelope_id="env-b"))


def test_stale_or_unresolved_budget_refuses(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.ledger = make_ledger(observed_at=NOW - control.LEDGER_MAX_AGE_SECONDS - 1)
    refused(world, request, brief, Refusal.ACCOUNTING_STALE, detail="age")
    world.ledger = make_ledger(observed_at=NOW + CLOCK_SKEW_SECONDS + 1)
    refused(world, request, brief, Refusal.ACCOUNTING_STALE, detail="age")
    for change in ({"state": "held"}, {"budget_accounted": False}, {"faults": ("research_held",)},
                   {"unresolved_reservation_usd": Decimal("0.1")}, {"envelope_id": "other"}):
        world.ledger = make_ledger(**change)
        refused(world, request, brief, Refusal.ACCOUNTING_UNRESOLVED)
    world.ledger = make_ledger(remaining_usd=Decimal("1"), next_run_max_usd=Decimal("1"))
    refused(world, request, brief, Refusal.ALLOCATION_MISMATCH, detail="remaining")
    world.ledger = make_ledger(next_run_max_usd=Decimal("9"))
    refused(world, request, brief, Refusal.ALLOCATION_MISMATCH, detail="allocation")
    world.ledger = make_ledger(remaining_usd=Decimal("6"), next_run_max_usd=Decimal("6"))
    refused(world, request, brief, Refusal.ALLOCATION_MISMATCH, detail="allocation")
    world.ledger = make_ledger()
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL


def test_the_ledger_is_judged_at_the_time_it_was_read_not_when_admission_began(world: World) -> None:
    """A replay that takes a while reports a time after the admission began; the check uses the clock after the read."""
    brief = make_brief(world)

    def slow_replay():
        world.now += 40
        return make_ledger(observed_at=world.now)

    result = control.admit(make_request(world, brief), brief, binding=world.binding, ports=replace(world.ports, envelope=slow_replay))
    assert result.outcome is Outcome.AWAITING_GOAL


def test_a_ledger_that_misses_an_earlier_run_is_stale(world: World) -> None:
    first = admitted(world, label="a")
    stop(world, first)
    assert close(world, first).accepted
    second = second_brief(world)
    request = make_request(world, second, slot=2, label="b")
    refused(world, request, second, Refusal.ACCOUNTING_STALE, detail="prior_run_missing")
    world.ledger = make_ledger(first.claim.research_id)
    assert admit(world, second, slot=2, label="b")[0].outcome is Outcome.AWAITING_GOAL


def test_a_bad_settlement_refuses_but_accepted_unknown_usage_does_not(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    for settlements in (None, hexed("another settlement")):
        world.ledger = make_ledger(settlements_sha256=settlements)
        refused(world, request, brief, Refusal.SETTLEMENT_UNACCEPTED)
    world.ledger = make_ledger(usage_known=True, settlements_sha256=None)
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL


def test_wrong_source_refuses_and_unrelated_edits_do_not(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    (world.repo / "notes.txt").write_text("edited by someone else\n")
    (world.repo / "scratch.txt").write_text("untracked and unrelated\n")
    (world.repo / "src/lib.rs").write_text("pub fn f() { /* foreign */ }\n")
    refused(world, request, brief, Refusal.SOURCE_MISMATCH, detail="tracked_changes")
    git("checkout", "--", "src/lib.rs", cwd=world.repo)
    (world.repo / "src/extra.rs").write_text("// untracked product file\n")
    refused(world, request, brief, Refusal.SOURCE_MISMATCH, detail="untracked_files")
    (world.repo / "src/extra.rs").unlink()
    (world.repo / "bench/inputs/t1_input.md").write_text("changed fixture\n")
    refused(world, request, brief, Refusal.SOURCE_MISMATCH, detail="tracked_changes")
    git("checkout", "--", "bench/inputs/t1_input.md", cwd=world.repo)
    git("commit", "-q", "--allow-empty", "-m", "moved", cwd=world.repo)
    refused(world, request, brief, Refusal.SOURCE_MISMATCH, detail="head")
    git("reset", "-q", "--hard", world.incumbent, cwd=world.repo)
    (world.repo / "notes.txt").write_text("edited by someone else\n")
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL
    assert (world.repo / "notes.txt").read_text() == "edited by someone else\n"
    assert (world.repo / "scratch.txt").read_text() == "untracked and unrelated\n"


def test_a_spec_for_another_source_is_refused(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    other = replace(request, spec={**request.spec, "baseline": hexed("x")[:40]}, incumbent=hexed("x")[:40])
    refused(world, other, brief, Refusal.SOURCE_MISMATCH, detail="head")
    elsewhere = replace(request, spec={**request.spec, "baseline": hexed("x")[:40]})
    refused(world, elsewhere, brief, Refusal.SOURCE_MISMATCH, detail="spec_source")
    refused(world, replace(request, spec={"unexpected": 1}), brief, Refusal.REQUEST_INVALID)
    (world.runs / "run-a").mkdir()
    refused(world, request, brief, Refusal.ROOT_NOT_FRESH)


def test_a_research_id_or_grant_id_that_a_run_already_holds_is_not_fresh(world: World) -> None:
    closed_first(world)
    brief = second_brief(world)

    def request(research: str, grant: str) -> control.AdmissionRequest:
        return make_request(world, brief, slot=2, label="b",
                            spec=fake_spec(world, hexed(research), world.runs / "run-b"),
                            grant={"grant_id": hexed(grant), "max_usd": "10", "max_attempts": 100})

    refused(world, request("a research", "b grant"), brief, Refusal.ROOT_NOT_FRESH)
    refused(world, request("b research", "a grant"), brief, Refusal.ROOT_NOT_FRESH)
    admitted_second = control.admit(request("b research", "b grant"), brief, binding=world.binding, ports=world.ports)
    assert admitted_second.outcome is Outcome.AWAITING_GOAL


def test_a_research_root_must_sit_where_the_scans_of_later_admissions_look(world: World, tmp_path: Path) -> None:
    brief = make_brief(world)
    for elsewhere in (world.root / "elsewhere" / "run-a", world.runs / "nested" / "run-a", world.root / "run-a"):
        request = make_request(world, brief, spec=fake_spec(world, hexed("a research"), elsewhere))
        refused(world, request, brief, Refusal.ROOT_OUTSIDE_RUNS)
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL
    assert (world.runs / "run-a").is_dir()  # a root under the runs root is found by the lock and survivor scans


def test_the_lock_scan_and_the_survivor_scan_see_the_same_roots_and_skip_symlinks(world: World) -> None:
    child = live_child()
    try:
        elsewhere = world.root / "elsewhere"
        plant_registry(world, identity_of(child), name="../elsewhere")  # a root outside the runs root
        (elsewhere / ".research.lock").write_text("")
        (world.runs / "alias").symlink_to(elsewhere, target_is_directory=True)
        assert [root.name for root in control._research_roots(world.binding)] == []
        descriptor = os.open(elsewhere / ".research.lock", os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Neither the held lock nor the live process behind the symlink is looked at: a symlink is never followed.
            assert admit(world)[0].outcome is Outcome.AWAITING_GOAL
        finally:
            os.close(descriptor)
        (world.runs / "alias").unlink()
        (world.runs / "real").mkdir()
        assert [root.name for root in control._research_roots(world.binding)] == ["real", "run-a"]
    finally:
        child.kill()
        child.wait()


def test_duplicate_admission_replays_one_claim(world: World) -> None:
    first, request, brief = admit(world)
    second = control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert second.replayed and second.run_id == first.run_id and second.outcome is Outcome.AWAITING_GOAL
    assert second.objective == first.objective
    assert len(world.store().claims()) == 1 and world.research.calls == ADMISSION and len(world.qualified) == 1
    other = make_request(world, brief, label="b")
    assert control.admit(other, brief, binding=world.binding, ports=world.ports).reason == "slot_consumed"
    assert len(world.store().claims()) == 1


def test_a_concurrent_or_unclosed_earlier_run_blocks_a_new_start(world: World) -> None:
    first = admitted(world, label="a")
    brief = second_brief(world)
    request = make_request(world, brief, slot=2, label="b")
    world.ledger = make_ledger(first.claim.research_id)
    refused(world, request, brief, Refusal.CONCURRENT_RUN, detail="slot:1")
    preflight(world, first)
    refused(world, request, brief, Refusal.CONCURRENT_RUN, detail="slot:1")
    stop(world, first)
    refused(world, request, brief, Refusal.PRIOR_NOT_CLOSED, detail="slot:1")
    close(world, first)
    assert admit(world, brief, slot=2, label="b")[0].outcome is Outcome.AWAITING_GOAL


def test_two_admissions_cannot_run_at_once(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    with world.store().lock():
        result = control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert result.reason == "admission_busy" and world.store().claims() == []
    assert world.research.calls == []


def test_another_research_controller_holding_its_root_blocks_a_start(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    held = world.runs / "someone-elses"
    held.mkdir()
    descriptor = os.open(held / ".research.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused(world, request, brief, Refusal.CONCURRENT_RUN, detail="research_lock")
    finally:
        os.close(descriptor)
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL


def test_a_live_recorded_process_blocks_a_start_and_is_never_signalled(world: World) -> None:
    child = live_child()
    try:
        brief = make_brief(world)
        request = make_request(world, brief)
        plant_registry(world, identity_of(child))
        refused(world, request, brief, Refusal.LIVE_SURVIVOR)
        assert world.ended == [] and child.poll() is None
        # The same PID with another start time is a different process: not a survivor, not signalled.
        shutil.rmtree(world.runs / "old")
        real = identity_of(child)
        plant_registry(world, ProcessIdentity(real.pid, real.seconds + 1, real.microseconds))
        assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL
        assert world.ended == [] and child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_a_live_process_recorded_by_a_closed_run_blocks_a_start(world: World) -> None:
    child = live_child()
    try:
        first = closed_first(world)
        record_owned(first, "stray", identity_of(child))
        other = second_brief(world)
        refused(world, make_request(world, other, slot=2, label="b"), other, Refusal.LIVE_SURVIVOR)
        child.kill()
        child.wait()
        assert admit(world, other, slot=2, label="b")[0].outcome is Outcome.AWAITING_GOAL
    finally:
        child.kill()
        child.wait()


def test_an_unexpected_check_failure_refuses_instead_of_crashing(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)

    def broken_reader():
        raise OSError("the accounting command could not run")

    def broken_subprocess():
        raise subprocess.SubprocessError("a child could not be reaped")

    for reader in (broken_reader, broken_subprocess):
        refused(world, request, brief, Refusal.CHECK_UNAVAILABLE, ports=replace(world.ports, envelope=reader))
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL


def test_an_exited_process_is_not_a_survivor_even_while_unreaped(world: World) -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(1)"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        identity = identity_of(child)
        assert dead(child.pid)
        assert process_state(child.pid) is None and child.returncode is None  # exited, not yet reaped
        plant_registry(world, identity)
        assert admit(world)[0].outcome is Outcome.AWAITING_GOAL
    finally:
        child.wait()


def test_a_spent_slot_is_never_reused_by_another_brief(world: World) -> None:
    first = closed_first(world)
    other = second_brief(world)
    refused(world, make_request(world, other, slot=1, label="b"), other, Refusal.SLOT_CONSUMED, detail="slot:1")
    assert world.store().claim_for_run(first.id).slot == 1 and len(world.store().claims()) == 1
    assert admit(world, other, slot=2, label="b")[0].outcome is Outcome.AWAITING_GOAL


def test_ambiguous_ownership_metadata_holds_without_a_signal(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    recorded = ProcessIdentity(4242, 1, 1)
    plant_registry(world, recorded)
    for holder in (lambda pid: recorded, unreadable):  # the recorded process itself, or a holder that cannot be read either
        refused(world, request, brief, Refusal.OWNERSHIP_AMBIGUOUS, detail="pid:4242",
                ports=replace(world.ports, process_state=unreadable, process_holder=holder))
    assert world.ended == []
    (world.runs / "old/iterations/1/canary/campaign/attempts/a/workspace/control/registry/closed").write_text("{not json")
    refused(world, request, brief, Refusal.OWNERSHIP_AMBIGUOUS)


@pytest.mark.parametrize("holder", [ProcessIdentity(4242, 2, 1), None], ids=["started_later", "no_holder"])
def test_a_pid_held_by_a_process_the_controller_cannot_read_is_not_a_survivor_when_its_holder_differs(world: World, holder) -> None:
    plant_registry(world, ProcessIdentity(4242, 1, 1))
    result, _, _ = admit(world, ports=replace(world.ports, process_state=unreadable, process_holder=lambda pid: holder))
    assert result.outcome == ACCEPTED, result
    assert world.ended == []


def test_an_owned_record_that_cannot_be_read_does_not_stop_a_stop_and_is_never_read_as_empty(world: World) -> None:
    first = admitted(world)
    (first.dir / "owned").mkdir()
    (first.dir / "owned/advance-0001.json").write_text('{"label": "x", "identity": {"pid": 1, "seconds": 0, "microseconds": 0}}')
    assert stop(world, first).detail["ownership"] == "fault"  # the stop is recorded; what it could not end is a fault
    with pytest.raises(records.Refused) as error:
        control.recorded_identities(world.store(), world.binding)  # what admission reads: refused, not read as no survivors
    assert error.value.reason is Refusal.OWNERSHIP_AMBIGUOUS
    assert close(world, first).reason is Refusal.OWNERSHIP_AMBIGUOUS  # and so is the close
    (first.dir / "owned/advance-0001.json").unlink()
    assert close(world, first).accepted


def test_the_quota_read_must_admit_this_route_and_account_now(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    for observation, reason in (
            (observe(allowed=False), QuotaReason.ORDINARY_USAGE_DENIED), (observe(allowed=None), QuotaReason.PERMISSION_UNAVAILABLE),
            (None, QuotaReason.NO_OBSERVATION), (observe(at=NOW - QUOTA_MAX_AGE_SECONDS - 1), QuotaReason.STALE_OBSERVATION),
            (observe(at=NOW + CLOCK_SKEW_SECONDS + 1), QuotaReason.OBSERVED_IN_FUTURE),
            (observe(route="route-b"), QuotaReason.ROUTE_CHANGED), (observe(account="account-2"), QuotaReason.ACCOUNT_MISMATCH),
            (observe(account=None), QuotaReason.ACCOUNT_UNPROVED), (observe(minutes=300), QuotaReason.WINDOW_NOT_OBSERVED),
            (observe(reached="primary"), QuotaReason.CONTRADICTORY_OBSERVATION)):
        world.observation = observation
        refused(world, request, brief, Refusal.QUOTA_UNAVAILABLE, detail=reason.value)
    refused(world, request, brief, Refusal.QUOTA_UNAVAILABLE, detail="no_observation", ports=replace(world.ports, quota=None))
    world.observation = observe()
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL


def test_the_quota_rules_have_one_owner(world: World) -> None:
    for name in ("QUOTA_MAX_AGE_SECONDS", "QuotaVerdict", "check_quota_freshness", "InventoryDigest"):
        assert not hasattr(control, name), name
    assert control.CLOCK_SKEW_SECONDS == CLOCK_SKEW_SECONDS and control.LEDGER_MAX_AGE_SECONDS == QUOTA_MAX_AGE_SECONDS


def test_the_inventory_must_be_readable_and_a_refusal_names_why(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)

    def credential_store():
        raise InventoryRefused(InventoryReason.CREDENTIAL_PATH, "codex-config: the path names a credential store")

    refused(world, request, brief, Refusal.INVENTORY_UNAVAILABLE, detail="inventory_credential_path",
            ports=replace(world.ports, inventory=credential_store))
    refused(world, request, brief, Refusal.INVENTORY_UNAVAILABLE, ports=replace(world.ports, inventory=None))
    (world.codex_home / "config.toml").write_text("not [valid")
    refused(world, request, brief, Refusal.INVENTORY_UNAVAILABLE, detail="inventory_unparseable")
    (world.codex_home / "config.toml").write_text('model = "model-x"\n')
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL


def test_start_authority_is_single_use_finite_and_names_this_study(world: World) -> None:
    quote = control.StartAuthority("explicit", "go", "study-a", "env-a", None)
    closed_first_run = admitted(world, label="a", authority=quote)
    stop(world, closed_first_run)
    close(world, closed_first_run)
    world.ledger = make_ledger(closed_first_run.claim.research_id)
    again = second_brief(world)
    refused(world, make_request(world, again, slot=2, label="b", authority=quote), again, Refusal.AUTHORITY_USED)
    expired = control.StartAuthority("recurring", "go every time", "study-a", "env-a", int(NOW) - 1)
    refused(world, make_request(world, again, slot=2, label="b", authority=expired), again, Refusal.AUTHORITY_EXPIRED)
    foreign = control.StartAuthority("recurring", "go", "other-study", "env-a", int(NOW) + 10)
    refused(world, make_request(world, again, slot=2, label="b", authority=foreign), again, Refusal.AUTHORITY_INVALID)
    recurring = control.StartAuthority("recurring", "go until tomorrow", "study-a", "env-a", int(NOW) + 10)
    assert admit(world, again, slot=2, label="b", authority=recurring)[0].outcome is Outcome.AWAITING_GOAL
    for bad in (("explicit", "go", "study-a", "env-a", 5), ("recurring", "go", "study-a", "env-a", None),
                ("perpetual", "go", "study-a", "env-a", None), ("perpetual", "go", "study-a", "env-a", 5)):
        with pytest.raises(RecordIntegrityError):
            control.StartAuthority(*bad)


def test_the_slot_is_a_whole_number_from_one_to_ten(world: World) -> None:
    assert control.STUDY_SLOTS == 10
    assert make_request(world, make_brief(world), slot=10).slot == 10
    for slot in (0, 11, -1, True, 1.5, "1", None):
        with pytest.raises(RecordIntegrityError):
            make_request(world, make_brief(world), slot=slot)
        with pytest.raises(RecordIntegrityError):
            control.PriorResult(slot, Scientific())


def test_request_decoding_is_closed(world: World) -> None:
    request = make_request(world, make_brief(world))
    body = json.loads(canonical_json(records.jsonable(request)))
    assert control.AdmissionRequest.from_dict(body) == request
    for change in ({"screen": "Working"}, {"state": "finished"}, {"argv": ["sh"]}, {"slot": 11}, {"slot": 0},
                   {"role": {**body["role"], "role": "theory"}}, {"incumbent": "main"}, {"incumbent": "A" * 40},
                   {"incumbent": body["incumbent"][:39]}, {"spec": "a spec"}, {"grant": ["a grant"]}, {"spec": None}):
        with pytest.raises(RecordIntegrityError):
            control.AdmissionRequest.from_dict({**body, **change})
    del body["policy_sha256"]
    with pytest.raises(RecordIntegrityError):
        control.AdmissionRequest.from_dict(body)


def test_rewording_a_brief_keeps_its_registry_key_and_an_unlabelled_repeat_is_refused(world: World) -> None:
    first = closed_first(world)
    # Same registry key: reworded prose, another route and other forecast numbers do not change it.
    reworded = open_brief(world, mechanism="Entirely different wording of the same idea.", route="correctness",
                          forecast=control.Forecast("success_difference", "points", 1, 4), allowed_files=("src/protocol.rs",))
    assert reworded.registry_key == first.claim.registry_key
    refused(world, make_request(world, reworded, slot=2, label="b"), reworded, Refusal.REPEAT_UNLABELLED, detail="slot:1")
    same = Scientific(None, "unknown", "unknown", "resource")
    wrong = replace(reworded, prior_results=(control.PriorResult(1, Scientific("rejected", "inside", "false", "resource")),), repeat_of=(1,))
    refused(world, make_request(world, wrong, slot=2, label="b"), wrong, Refusal.PRIOR_RESULTS_MISMATCH)
    labelled = replace(reworded, prior_results=(control.PriorResult(1, same),), repeat_of=(1,))
    assert labelled.registry_key == reworded.registry_key
    result, _, _ = admit(world, labelled, slot=2, label="b")
    assert result.outcome is Outcome.AWAITING_GOAL
    assert world.store().claim_for_run(result.run_id).repeat_of == (1,)  # the admitted repeat is recorded as one


def test_a_repeat_label_without_a_match_and_a_wrong_prior_result_are_refused(world: World) -> None:
    unknown = Scientific(None, "unknown", "unknown", "resource")
    novel = make_brief(world, prior_results=(control.PriorResult(1, unknown),), repeat_of=(1,))
    refused(world, make_request(world, novel), novel, Refusal.REPEAT_LABEL_UNMATCHED, detail="slot:1")
    listed = make_brief(world, prior_results=(control.PriorResult(3, unknown),))
    refused(world, make_request(world, listed), listed, Refusal.PRIOR_RESULTS_MISMATCH, detail="slot:3")


def test_a_prior_result_must_be_what_the_earlier_close_recorded(world: World) -> None:
    run, candidate = ready_to_close(world)
    assert close(world, run).accepted
    recorded = Scientific("inconclusive", "inside", "false", "resource")
    assert run.current().scientific == recorded
    world.ledger = make_ledger(run.claim.research_id)
    base = dict(mechanism_class="guidance_text", text_only=None, allowed_files=("src/protocol.rs",), repeat_of=(1,))
    for wrong in (Scientific("rejected", "inside", "false", "resource"), Scientific("inconclusive", "outside", "false", "resource"),
                  Scientific("inconclusive", "inside", "true", "resource"), Scientific(None, "inside", "false", "resource"),
                  Scientific(), Scientific("inconclusive", "unknown", "unknown", "resource"),
                  Scientific("inconclusive", "inside", "false", "correctness"), Scientific("inconclusive", "inside", "false")):
        brief = make_brief(world, prior_results=(control.PriorResult(1, wrong),), **base)
        refused(world, make_request(world, brief, slot=2, label="b"), brief, Refusal.PRIOR_RESULTS_MISMATCH, detail="slot:1")
    brief = make_brief(world, prior_results=(control.PriorResult(1, recorded),), **base)
    assert admit(world, brief, slot=2, label="b")[0].outcome is Outcome.AWAITING_GOAL


def test_a_prior_result_must_name_a_run_that_is_closed(world: World) -> None:
    stopped = admitted(world)
    stop(world, stopped)  # stopped, not closed: its scientific block is the empty one a stated prior result could copy
    repeat = replace(make_brief(world), prior_results=(control.PriorResult(1, Scientific()),), repeat_of=(1,))
    refused(world, make_request(world, repeat, slot=2, label="b"), repeat, Refusal.PRIOR_RESULTS_MISMATCH, detail="slot:1")


def test_text_only_targets_are_checked_against_the_incumbent(world: World) -> None:
    brief = make_brief(world)
    edit = brief.text_only[0]
    drifted = replace(brief, text_only=(replace(edit, file_sha256=hexed("a different file")),))
    refused(world, make_request(world, drifted), drifted, Refusal.TEXT_TARGET_MISMATCH, detail="src/protocol.rs")
    missing = replace(brief, text_only=(replace(edit, anchor="text that is not there"),))
    refused(world, make_request(world, missing), missing, Refusal.TEXT_TARGET_MISMATCH)
    twice = replace(brief, text_only=(replace(edit, anchor="e", replacement="E", replacement_sha256=digest_of(b"E")),))
    assert (world.repo / "src/protocol.rs").read_text().count("e") > 1
    refused(world, make_request(world, twice), twice, Refusal.TEXT_TARGET_MISMATCH)  # an anchor must occur exactly once
    assert (world.repo / "src/protocol.rs").read_text().count(ANCHOR) == 1


def test_admission_qualifies_the_sandbox_against_the_bound_home_with_the_override_vector_the_session_will_use(world: World) -> None:
    run = admitted(world)
    plan = launch.load_plan(control.work_directory(world.binding, run.claim.request_sha256))
    assert world.probed == [{"home": world.codex_home, "overrides": [f"{key}={text}" for key, text in plan.overrides]}]
    evidence = json.loads(world.store().evidence_path(run.claim.evidence_sha256).read_text())
    assert evidence["qualification"] == {"scope": "bound_home", "launch_sha256": plan.digest, "passed": True}
    assert evidence["launch_sha256"] == plan.digest


def test_a_sandbox_that_cannot_be_qualified_refuses_and_leaves_nothing(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)

    def failing(config, *, export, scratch, protected_probe, codex, home=None, overrides=()):
        raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "profile failed")

    refused(world, request, brief, Refusal.SANDBOX_UNQUALIFIED, detail="codex_profile_unqualified",
            ports=replace(world.ports, qualify=failing))
    refused(world, request, brief, Refusal.SANDBOX_UNQUALIFIED, detail="network_not_reachable",
            ports=replace(world.ports, qualify=lambda *a, **k: {"network_not_reachable": False}))
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL


def test_an_unsafe_objective_refuses_before_the_slot_is_spent(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    result = control.admit(request, brief, binding=replace(world.binding, work_root=world.root / "work&space"), ports=world.ports)
    assert result.outcome is Outcome.REFUSED_BEFORE_START and result.reason == "objective_unsafe"
    assert world.store().claims() == []


@pytest.mark.parametrize("character", ["&", "<", ">", "\n"])
def test_objective_text_never_carries_a_forbidden_character(character: str) -> None:
    ids = dict(run_id=hexed("run"), research_id=hexed("r"), slot=1, brief_sha256=hexed("b"))
    good = control.objective_for(**ids, brief_view=Path("/view/brief.json"), export=Path("/work/export"))
    assert ids["run_id"] in good and ids["research_id"] in good and ids["brief_sha256"] in good
    with pytest.raises(records.Refused) as error:
        control.objective_for(**ids, brief_view=Path("/view/brief.json"), export=Path(f"/work{character}export"))
    assert error.value.reason is Refusal.OBJECTIVE_UNSAFE


@pytest.mark.parametrize("token", SKILL_MENTIONS)
def test_an_objective_that_names_a_skill_through_a_path_is_refused_and_never_rewritten(token: str, world: World) -> None:
    """Codex 0.162.0 loads an enabled host skill that a message mentions as ``$name`` whatever the catalog switches say, and a
    path in the objective can hold such a token."""
    ids = dict(run_id=hexed("run"), research_id=hexed("r"), slot=1, brief_sha256=hexed("b"))
    with pytest.raises(records.Refused) as error:
        control.objective_for(**ids, brief_view=Path("/view/brief.json"), export=Path(f"/work/{token}/export"))
    assert error.value.reason is Refusal.OBJECTIVE_UNSAFE
    brief = make_brief(world)
    request = make_request(world, brief)
    result = control.admit(request, brief, binding=replace(world.binding, work_root=world.root / f"work{token}"), ports=world.ports)
    assert result.outcome is Outcome.REFUSED_BEFORE_START and result.reason == "objective_unsafe" and world.store().claims() == []


@pytest.mark.parametrize("text", NOT_MENTIONS)
def test_an_objective_path_with_a_dollar_that_names_nothing_is_not_refused(text: str) -> None:
    ids = dict(run_id=hexed("run"), research_id=hexed("r"), slot=1, brief_sha256=hexed("b"))
    assert text in control.objective_for(**ids, brief_view=Path("/view/brief.json"), export=Path(f"/work/{text}/export"))


def test_an_objective_longer_than_codex_allows_is_refused() -> None:
    ids = dict(run_id=hexed("run"), research_id=hexed("r"), slot=1, brief_sha256=hexed("b"), brief_view=Path("/view/brief.json"))
    assert control.MAX_OBJECTIVE_CHARACTERS == 4000
    with pytest.raises(records.Refused):
        control.objective_for(**ids, export=Path("/" + "x" * 4000))


def test_a_crash_after_the_claim_never_duplicates_a_start(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.research.hooks["initialize"] = die
    with pytest.raises(Crash):
        control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert len(world.store().claims()) == 1 and world.store().run(world.store().claims()[0]).current() is None
    world.research.hooks.clear()
    again = control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert again.replayed and again.outcome is Outcome.STOPPED and again.reason == "preparation_interrupted"
    assert world.research.calls.count("initialize") == 1 and len(world.store().claims()) == 1 and len(world.qualified) == 1
    third = control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert third.run_id == again.run_id and world.research.calls.count("initialize") == 1


def test_an_aborted_preparation_consumes_the_slot_and_changed_text_cannot_reclaim_it(world: World) -> None:
    brief = make_brief(world)

    def fail():
        raise RecordIntegrityError("precheck failed")

    world.research.hooks["initialize"] = fail
    result, request, _ = admit(world, brief)
    assert result.outcome is Outcome.STOPPED and result.reason == "preparation_failed"
    world.research.hooks.clear()
    claim = world.store().claim_for_run(result.run_id)
    assert claim.slot == 1 and world.store().run(claim).current().outcome is Outcome.STOPPED
    changed = make_brief(world, mechanism="Same slot, edited text.", text_only=(
        control.TextEdit("src/protocol.rs", digest_of(GUIDE.encode()), ANCHOR, "Use md read -S HEADING.",
                         digest_of(b"Use md read -S HEADING.")),))
    retry = control.admit(make_request(world, changed, slot=1, label="b"), changed, binding=world.binding, ports=world.ports)
    assert retry.outcome is Outcome.REFUSED_BEFORE_START and retry.reason in ("slot_consumed", "prior_not_closed")
    assert len(world.store().claims()) == 1


@pytest.mark.parametrize("missing", ["request.json", "brief.json", "identities.json", "inventory.json", "spec.json",
                                      "grant.json", "export-manifest.json", "objective.txt"])
def test_interrupted_input_publication_cannot_leave_an_unclosable_claim(world: World, monkeypatch, missing: str) -> None:
    publish = records.Run.publish

    def interrupt(run, name, value):
        if name == missing:
            die()
        return publish(run, name, value)

    with monkeypatch.context() as change:
        change.setattr(records.Run, "publish", interrupt)
        with pytest.raises(Crash):
            admit(world)
    assert world.store().claims() == []
    run = admitted(world)
    assert len(world.store().claims()) == 1 and run.exists("objective.txt")
    assert stop(world, run).accepted and close(world, run).accepted


@pytest.mark.parametrize("recover", ["replay", "reconcile"])
def test_interruption_immediately_after_claim_publication_preserves_every_close_input(world: World, monkeypatch, recover: str) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    write = control.write_once

    def interrupt(path, data, **kw):
        result = write(path, data, **kw)
        if path == world.store().claim_path(1):
            die()
        return result

    with monkeypatch.context() as change:
        change.setattr(control, "write_once", interrupt)
        with pytest.raises(Crash):
            control.admit(request, brief, binding=world.binding, ports=world.ports)
    (claim,) = world.store().claims()
    run = world.store().run(claim)
    assert run.exists("objective.txt")
    if recover == "replay":
        assert control.admit(request, brief, binding=world.binding, ports=world.ports).outcome is Outcome.STOPPED
    else:
        control.reconcile(binding=world.binding, ports=world.ports)
    assert run.current().outcome is Outcome.STOPPED
    assert close(world, run).accepted
    assert close(world, run).replayed
    control.check_prior_runs(world.store())
    assert "initialize" not in world.research.calls


def test_visible_claim_is_never_reported_as_an_unspent_refusal_on_a_flush_error(world: World, monkeypatch) -> None:
    write = control.write_once

    def interrupt(path, data, **kw):
        result = write(path, data, **kw)
        if path == world.store().claim_path(1):
            raise OSError("lost confirmation after link")
        return result

    monkeypatch.setattr(control, "write_once", interrupt)
    result, request, _ = admit(world)
    assert result.outcome is Outcome.STOPPED and result.slot == 1
    assert control.work_directory(world.binding, request.identity).exists()
    assert close(world, world.store().run(world.store().claims()[0])).accepted


@pytest.mark.parametrize("by_request", [False, True])
def test_a_stop_cannot_be_acknowledged_between_the_last_check_and_close_publication(world: World, monkeypatch, by_request) -> None:
    run, _ = ready_to_close(world)
    link, flock = os.link, fcntl.flock
    ready = threading.Event()
    replies = []

    def cancel():
        try:
            if by_request:
                replies.append(records.request_stop_before_admission(run.store, run.claim.request_sha256, sequence=9,
                                                                     reason="agent_stop", ending=world.ports))
            else:
                replies.append(stop(world, run, sequence=9))
        finally:
            ready.set()

    worker = threading.Thread(target=cancel)

    def observe_lock(fd, operation):
        if threading.current_thread() is worker and operation == fcntl.LOCK_EX:
            try:
                flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                ready.set()  # the stop reached the lock while the close is still being made durable
        return flock(fd, operation)

    def before_commit(source, target, *args, **kw):
        if Path(target).parent == run.dir / "outcomes":
            worker.start()
            assert ready.wait(10)
        return link(source, target, *args, **kw)

    monkeypatch.setattr(fcntl, "flock", observe_lock)
    monkeypatch.setattr(os, "link", before_commit)
    assert close(world, run).accepted
    worker.join(10)
    assert not worker.is_alive()
    assert len(replies) == 1 and replies[0].accepted and replies[0].detail == {"already_closed": True}
    assert not run.stop_requested()
    control.verify_run(run)


@pytest.mark.parametrize("published", [False, True])
def test_a_close_without_an_outcome_cannot_supply_its_own_verdict(world: World, published: bool) -> None:
    run, _ = ready_to_close(world)
    chain = run.outcomes()
    record = control._close_record(run, chain, world.binding, world.ports)
    name = "close.json" if published else control._prepared_close(chain.tail)
    run.publish(name, replace(record, scientific=replace(record.scientific, label="nominated")))
    response = close(world, run)
    assert not response.accepted and response.reason is Refusal.RECORDS_ALTERED
    assert run.current().outcome is Outcome.ACTIVE and run.current().scientific.label is None


def test_recovery_checks_ownership_again_before_committing_a_close(world: World) -> None:
    run, _ = ready_to_close(world)
    chain = run.outcomes()
    run.publish(control._prepared_close(chain.tail), control._close_record(run, chain, world.binding, world.ports))
    child = live_child()
    try:
        record_owned(run, "advance", identity_of(child))
        result = close(world, run)
        assert result.reason is Refusal.CLOSE_INCOMPLETE and "survivors" in result.detail["detail"]
        assert run.current().outcome is Outcome.ACTIVE
    finally:
        child.kill()
        child.wait()
    assert close(world, run).accepted


@pytest.mark.parametrize("after_draft", [False, True])
def test_a_growing_stopped_trace_does_not_block_recovery_after_archiving(world: World, monkeypatch, after_draft) -> None:
    run, _ = ready_to_close(world)
    assert stop(world, run).accepted
    publish = records.Run.publish

    def cut(self, name, value):
        if name.startswith("closing/"):
            if after_draft:
                publish(self, name, value)
            die()
        return publish(self, name, value)

    with monkeypatch.context() as change:
        change.setattr(records.Run, "publish", cut)
        with pytest.raises(Crash):
            close(world, run)
    trace = world.root / "rollout.jsonl"
    with trace.open("ab") as source:
        source.write(b'{"type":"event"}\n')
    assert close(world, run).accepted
    assert run.load("close.json")["terminal"] == "stopped" and run.current().scientific.label is None
    archive = run.load("close.json")["rollout"]
    assert (run.dir / "archive" / archive["name"]).read_bytes() == trace.read_bytes()[:archive["bytes"]]
    control.verify_run(run)


def test_the_first_acknowledged_request_stop_survives_a_different_run_stop(world: World) -> None:
    run = admitted(world)
    first = records.StopReceipt("0" * 64, run.claim.request_sha256, 7, "agent_stop")
    records.write_latch(run.request_latch, first)
    with pytest.raises(records.Refused) as conflict:
        stop(world, run, sequence=8, reason="scope_insufficient")
    assert conflict.value.reason is Refusal.STOP_CONFLICT
    control.reconcile(binding=world.binding, ports=world.ports)
    assert records.standing(run) == replace(first, run_id=run.id)
    assert stop(world, run, sequence=7).replayed


def test_a_stop_flush_failure_after_claim_preserves_work_and_slot(world: World, monkeypatch) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.research.hooks["initialize"] = lambda: records.request_stop_before_admission(
        world.store(), request.identity, reason="agent_stop", sequence=3, ending=world.ports)
    write = records.write_once
    flushed = []

    def cut(path, data, **kw):
        result = write(path, data, **kw)
        if path.parent.name == "outcomes" and path.name == "0002.json" and not flushed:
            flushed.append(path)
            raise OSError("lost acknowledgement of the stopped outcome")
        return result

    monkeypatch.setattr(records, "write_once", cut)
    answer = control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert flushed and answer.outcome is Outcome.STOPPED and answer.slot == 1
    assert control.work_directory(world.binding, request.identity).exists()
    assert close(world, world.store().run(world.store().claims()[0])).accepted


@pytest.mark.parametrize("first_outcome", [False, True])
def test_replay_of_a_busy_cancelled_claim_exposes_no_start(world: World, first_outcome: bool) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    if first_outcome:
        assert control.admit(request, brief, binding=world.binding, ports=world.ports).outcome is Outcome.AWAITING_GOAL
    else:
        world.research.hooks["initialize"] = die
        with pytest.raises(Crash):
            control.admit(request, brief, binding=world.binding, ports=world.ports)
    run = world.store().run(world.store().claims()[0])
    with run.lock():
        assert stop(world, run).accepted
        replay = control.admit(request, brief, binding=world.binding, ports=world.ports)
        assert replay.replayed and replay.run_id == run.id and replay.slot == 1
        assert replay.objective is None and replay.agent is None and not control._succeeded(replay)
        assert replay.outcome is not Outcome.REFUSED_BEFORE_START
    control.reconcile(binding=world.binding, ports=world.ports)
    assert run.current().outcome is Outcome.STOPPED


@pytest.mark.parametrize("stage", ["begin_preflight", "complete_preflight"])
def test_an_acknowledged_stop_during_preflight_can_close_immediately(world: World, stage: str) -> None:
    run = admitted(world)
    world.research.hooks[stage] = lambda: stop(world, run)
    result = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    if stage == "complete_preflight":
        assert result.accepted
        result = control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports)
    assert result.reason is Refusal.RUN_STOPPED and result.outcome is Outcome.STOPPED
    assert close(world, run).accepted and not world.spawner.argvs


@pytest.mark.parametrize("stage", ["preflight", "advance"])
def test_the_goal_file_cannot_redefine_a_claimed_objective(world: World, stage: str) -> None:
    run = admitted(world)
    if stage == "advance":
        preflight(world, run)
        assert submit_exact(world, run).accepted
    with (run.dir / "objective.txt").open("a") as file:
        file.write(" Another instruction.")
    if stage == "preflight":
        response = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    else:
        response = advance(world, run, 2)
    assert response.reason is Refusal.GOAL_READING_INVALID and not world.spawner.argvs
    assert "register" not in world.research.calls


def test_a_different_ledger_replay_time_can_still_close_after_interruption(world: World, monkeypatch) -> None:
    run, _ = ready_to_close(world)
    with monkeypatch.context() as change:
        change.setattr(records.Run, "append", lambda *args, **kwargs: die())
        with pytest.raises(Crash):
            close(world, run)
    world.tick(5)
    world.ledger = replace(world.ledger, ledger_sha256=hexed("later replay"), observed_at=world.now)
    assert close(world, run).accepted
    assert run.current().accounting.snapshot_sha256 == world.ledger.ledger_sha256
    control.verify_run(run)


@pytest.mark.parametrize("fault", ["envelope", "other_binding", "reservation", "settlement", "stale"])
def test_a_retried_close_still_needs_the_admitted_accounting_envelope(world: World, monkeypatch, fault: str) -> None:
    run, _ = ready_to_close(world)
    with monkeypatch.context() as change:
        change.setattr(records.Run, "append", lambda *args, **kwargs: die())
        with pytest.raises(Crash):
            close(world, run)
    original = world.ledger
    changed = {"envelope_id": "other"} if fault in ("envelope", "other_binding") else {
        "reservation": {"unresolved_reservation_usd": Decimal("0.1")},
        "settlement": {"settlements_sha256": hexed("different settlement")},
        "stale": {"observed_at": world.now - control.LEDGER_MAX_AGE_SECONDS - 1},
    }[fault]
    binding = replace(world.binding, envelope_id="other") if fault == "other_binding" else world.binding
    world.ledger = replace(original, ledger_sha256=hexed("unrelated replay"), **changed)
    response = control.close_run(run.id, binding=binding, ports=world.ports)
    assert response.reason is Refusal.CLOSE_INCOMPLETE and "accounting" in response.detail["detail"]
    assert run.current().outcome is Outcome.ACTIVE and not run.exists("close.json")
    world.ledger = replace(original, ledger_sha256=hexed("fresh replay"), observed_at=world.now)
    assert close(world, run).accepted
    assert run.current().accounting.snapshot_sha256 == world.ledger.ledger_sha256


def test_closing_the_last_comparison_needs_no_budget_for_a_new_run(world: World) -> None:
    run, _ = ready_to_close(world)
    world.ledger = replace(world.ledger, remaining_usd=Decimal(0), next_run_max_usd=None)
    assert close(world, run).accepted


def test_a_stopped_close_can_record_drift_after_an_interrupted_draft(world: World, monkeypatch) -> None:
    run, _ = ready_to_close(world)
    assert stop(world, run).accepted
    with monkeypatch.context() as change:
        change.setattr(records.Run, "append", lambda *args, **kwargs: die())
        with pytest.raises(Crash):
            close(world, run)
    (world.codex_home / "config.toml").write_text('model = "edited-model"\n')
    assert close(world, run).accepted
    record = run.load("close.json")
    assert record["terminal"] == "stopped" and record["scientific"]["label"] is None
    assert record["review_hold"] and not record["inventory"]["ok"]
    control.verify_run(run)


def test_a_stop_acknowledged_during_a_failed_accounting_replay_reaches_the_chain(world: World) -> None:
    run, _ = ready_to_close(world)

    def unavailable():
        assert stop(world, run, sequence=8).accepted
        raise OSError("replay unavailable")

    world.ports = replace(world.ports, envelope=unavailable)
    result = close(world, run)
    assert run.current().outcome in (Outcome.STOPPED, Outcome.CLOSED)
    assert records.standing(run).sequence == 8
    assert run.current().scientific.label is None
    if not result.accepted:
        assert close(world, run).accepted
    assert run.load("close.json")["terminal"] == "stopped"


@pytest.mark.parametrize("change", ["missing", "prefix", "suffix"])
def test_only_the_verified_trace_bytes_can_be_archived_at_a_completed_close(world: World, change: str) -> None:
    run, _ = ready_to_close(world)
    trace = world.root / "rollout.jsonl"
    body = trace.read_bytes()
    boundary = control.preflight_start_of(run)["context"]["prefix_bytes"]
    assert world.research.proof_value["trace_suffix_sha256"] == digest_of(body[boundary:40])

    def after_proof():
        if change == "missing":
            trace.unlink()
        else:
            i = 0 if change == "prefix" else boundary
            trace.write_bytes(body[:i] + b"x" + body[i+1:])
        return world.ledger

    world.ports = replace(world.ports, envelope=after_proof)
    result = close(world, run)
    assert not result.accepted and not run.exists("close.json")
    assert run.current().outcome is Outcome.ACTIVE and run.current().scientific.label is None
    trace.write_bytes(body)
    world.ports = replace(world.ports, envelope=lambda: world.ledger)
    assert close(world, run).accepted
    assert (run.dir / "archive/rollout.jsonl").read_bytes() == body[:40]


def test_a_refused_unclaimed_stop_cannot_be_followed_by_a_spent_slot(world: World, monkeypatch) -> None:
    request = make_request(world, make_brief(world))
    write = control.write_once
    acknowledgements = []

    def cancel_during_preparation(path, data, **kw):
        if "evidence" in path.parts and not acknowledgements:
            acknowledgements.append(records.request_stop_before_admission(world.store(), request.identity,
                reason="agent_stop", sequence=7, ending=world.ports))
        return write(path, data, **kw)

    monkeypatch.setattr(control, "write_once", cancel_during_preparation)
    answer = control.admit(request, make_brief(world), binding=world.binding, ports=world.ports)
    assert len(acknowledgements) == 1 and acknowledgements[0].outcome is Outcome.REFUSED_BEFORE_START
    assert answer.outcome is Outcome.REFUSED_BEFORE_START
    assert not world.store().claims() and "initialize" not in world.research.calls


def test_a_stop_cannot_be_acknowledged_as_unspent_while_the_claim_is_being_linked(world: World, monkeypatch) -> None:
    request = make_request(world, make_brief(world))
    link, flock = os.link, fcntl.flock
    reached = threading.Event()
    replies = []

    def cancel():
        try:
            replies.append(records.request_stop_before_admission(world.store(), request.identity, reason="agent_stop",
                                                                 sequence=1, ending=world.ports))
        finally:
            reached.set()

    worker = threading.Thread(target=cancel)

    def observe_lock(fd, operation):
        if threading.current_thread() is worker and operation == fcntl.LOCK_EX:
            try:
                flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                reached.set()
        return flock(fd, operation)

    def before_link(source, target, *args, **kw):
        if Path(target) == world.store().claim_path(1):
            worker.start()
            assert reached.wait(10)
        return link(source, target, *args, **kw)

    monkeypatch.setattr(os, "link", before_link)
    monkeypatch.setattr(fcntl, "flock", observe_lock)
    world.research.hooks["initialize"] = lambda: worker.join(timeout=10)
    answer = control.admit(request, make_brief(world), binding=world.binding, ports=world.ports)
    assert not worker.is_alive() and len(replies) == 1
    assert replies[0].accepted and replies[0].run_id == answer.run_id and answer.outcome is Outcome.STOPPED
    assert len(world.store().claims()) == 1


def test_a_failed_preflight_recheck_must_settle_a_concurrent_stop(world: World, monkeypatch) -> None:
    run = admitted(world)

    def unavailable(*args, **kwargs):
        assert stop(world, run, sequence=4).accepted
        raise records.Refused(Refusal.INVENTORY_UNAVAILABLE)

    monkeypatch.setattr(control, "_recheck", unavailable)
    response = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert not response.accepted and run.current().outcome is Outcome.STOPPED
    assert records.standing(run).sequence == 4
    assert close(world, run).accepted


def test_a_latched_request_still_waiting_for_the_goal_can_close(world: World) -> None:
    run = admitted(world)
    with run.lock():
        assert stop(world, run).accepted
    assert close(world, run).accepted
    assert run.load("close.json")["terminal"] == "stopped"


def test_failed_ownership_cleanup_does_not_wait_forever_for_a_stopped_child(world: World, monkeypatch) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.blocks()
    ending_attempted = []

    def failed(identity):
        ending_attempted.append(identity)
        raise OSError("process table unavailable")

    def start(*args, **kwargs):
        child = world.spawner(*args, **kwargs)
        assert stop(world, run).accepted
        return child

    def observe(process, *, timeout_seconds):
        if timeout_seconds <= 0.05:
            pytest.fail("a stop with failed ownership cleanup returned to unbounded polling")
        raise subprocess.TimeoutExpired([], timeout_seconds)

    monkeypatch.setattr(control, "wait_for_exit", observe)
    world.ports = replace(world.ports, end_owned=failed, popen=start)
    answer = advance(world, run, 2)
    assert ending_attempted and answer.reason is Refusal.RUN_STOPPED
    assert run.current().operational.ownership == "fault"
    assert world.spawner.processes[0].returncode is not None


@pytest.mark.parametrize("name", ["identities.json", "inventory.json", "request.json", "spec.json", "grant.json"])
def test_a_missing_or_contradictory_admission_input_precludes_a_completed_close(world: World, name: str) -> None:
    run, _ = ready_to_close(world)
    path = run.dir / name
    if name in ("spec.json", "grant.json"):
        path.write_bytes(records.json_bytes({**run.load(name), "extra": "unclaimed"}))
    else:
        path.unlink()
    result = close(world, run)
    assert result.reason is Refusal.RECORDS_ALTERED and not run.exists("close.json")


def test_a_temporary_read_failure_retains_the_original_stop_for_replay(world: World, monkeypatch) -> None:
    run = admitted(world)
    pending = records.StopReceipt("0" * 64, run.claim.request_sha256, 3, "agent_stop")
    records.write_latch(run.request_latch, pending)
    load = records.load

    def unavailable(path):
        if path == run.request_latch:
            raise OSError("receipt temporarily unreadable")
        return load(path)

    with run.lock(), monkeypatch.context() as change:
        change.setattr(records, "load", unavailable)
        with pytest.raises(OSError):
            records.settle(run, world.ports)
    assert run.stop_requested() and not run.latch.exists()
    control.reconcile(binding=world.binding, ports=world.ports)
    assert records.standing(run) == replace(pending, run_id=run.id)


def test_reconcile_cannot_stop_a_live_preparation(world: World) -> None:
    observations = []
    world.research.hooks["initialize"] = lambda: observations.extend(control.reconcile(binding=world.binding, ports=world.ports))
    result, _, _ = admit(world)
    assert [item["action"] for item in observations] == ["busy"]
    assert result.outcome is Outcome.AWAITING_GOAL


@pytest.mark.parametrize("recover", ["replay", "reconcile", "restart"])
def test_a_persisted_request_stop_survives_a_crash_after_awaiting_goal(world: World, monkeypatch, recover: str) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    append = records.Run.append

    def leave_request_receipt():
        receipt = records.StopReceipt("0" * 64, request.identity, 7, "agent_stop")
        assert records.write_latch(world.store().request_latch(request.identity), receipt)

    def interrupt(run, chain, outcome, **kw):
        result = append(run, chain, outcome, **kw)
        if outcome is Outcome.AWAITING_GOAL:
            die()
        return result

    with monkeypatch.context() as change:
        world.research.hooks["initialize"] = leave_request_receipt
        change.setattr(records.Run, "append", interrupt)
        with pytest.raises(Crash):
            control.admit(request, brief, binding=world.binding, ports=world.ports)
    run = world.store().run(world.store().claims()[0])
    assert run.request_latch.is_file() and not run.latch.exists()
    if recover == "replay":
        replay = control.admit(request, brief, binding=world.binding, ports=world.ports)
        assert replay.outcome is Outcome.STOPPED and replay.objective is None
    else:
        control.reconcile(binding=world.binding, ports=world.ports, supervisor_restarted=recover == "restart")
    assert run.current().outcome is Outcome.STOPPED and run.current().operational.reason == "agent_stop"
    assert records.standing(run).sequence == 7
    assert close(world, run).accepted


def test_a_stop_before_admission_creates_no_run_and_consumes_no_slot(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    response = records.request_stop_before_admission(world.store(), request.identity, reason="agent_stop", sequence=1, ending=world.ports)
    assert response.accepted and response.run_id is None and response.outcome is Outcome.REFUSED_BEFORE_START
    assert world.store().claims() == []
    refused(world, request, brief, Refusal.STOPPED_BEFORE_ADMISSION)
    refused(world, request, brief, Refusal.STOPPED_BEFORE_ADMISSION, ports=replace(world.ports, quota=None))  # before any other check
    assert world.store().claims() == [] and not world.store().claim_path(1).exists()
    again = records.request_stop_before_admission(world.store(), request.identity, reason="agent_stop", sequence=1, ending=world.ports)
    assert again.replayed
    with pytest.raises(records.Refused):
        records.request_stop_before_admission(world.store(), request.identity, reason="scope_insufficient", sequence=1, ending=world.ports)
    other = make_request(world, brief, label="b")
    assert control.admit(other, brief, binding=world.binding, ports=world.ports).outcome is Outcome.AWAITING_GOAL


def test_a_stop_that_lands_between_the_checks_and_the_claim_spends_no_slot(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)

    def qualify_then_stop(config, *, export, scratch, protected_probe, codex, home=None, overrides=()):
        records.request_stop_before_admission(world.store(), request.identity, reason="agent_stop", sequence=1, ending=world.ports)
        return {"export_writable": True}

    refused(world, request, brief, Refusal.STOPPED_BEFORE_ADMISSION, ports=replace(world.ports, qualify=qualify_then_stop))
    assert not world.store().claim_path(1).exists() and world.research.calls == ["check", "prefetch"]  # checked, never initialized


def test_a_stop_that_loses_the_race_for_the_claim_still_ends_the_run(world: World, monkeypatch) -> None:
    """Cancel just after the claim is linked, while the admitting process still owns the run."""
    brief = make_brief(world)
    request = make_request(world, brief)
    original = records.write_once
    replies = []

    def cancel():
        replies.append(records.request_stop_before_admission(world.store(), request.identity, reason="agent_stop",
                                                             sequence=1, ending=world.ports))

    worker = threading.Thread(target=cancel)

    def after_claim(path, data, **keywords):
        result = original(path, data, **keywords)
        if path == world.store().claim_path(1):
            worker.start()
        return result

    monkeypatch.setattr(control, "write_once", after_claim)
    world.research.hooks["initialize"] = lambda: worker.join(timeout=10)
    result = control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert not worker.is_alive() and len(replies) == 1
    assert replies[0].accepted and replies[0].run_id == result.run_id
    assert result.outcome is Outcome.STOPPED and result.reason == "agent_stop"
    assert len(world.store().claims()) == 1 and world.store().claim_path(1).is_file()


def test_a_stop_that_lands_after_the_claim_still_stops_the_run(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)

    def stop_now():
        records.request_stop_before_admission(world.store(), request.identity, reason="agent_stop", sequence=1, ending=world.ports)

    world.research.hooks["initialize"] = stop_now
    result = control.admit(request, brief, binding=world.binding, ports=world.ports)
    assert result.outcome is Outcome.STOPPED and result.reason == "agent_stop" and len(world.store().claims()) == 1


def test_a_crash_between_goal_and_preflight_does_not_start_twice(world: World) -> None:
    run = admitted(world)
    trace = trace_file(world)
    world.research.hooks["begin_preflight"] = die
    with pytest.raises(Crash):
        control.preflight_start(run.id, goal_reading=reading(run), trace=trace, binding=world.binding, ports=world.ports)
    assert run.current().outcome is Outcome.AWAITING_GOAL and world.research.start is not None
    world.research.hooks.clear()
    again = control.preflight_start(run.id, goal_reading=reading(run), trace=trace, binding=world.binding, ports=world.ports)
    assert again.accepted and again.outcome is Outcome.AWAITING_PREFLIGHT and not again.replayed
    assert world.research.calls.count("begin_preflight") == 1
    repeat = control.preflight_start(run.id, goal_reading=reading(run), trace=trace, binding=world.binding, ports=world.ports)
    assert repeat.replayed and world.research.calls.count("begin_preflight") == 1

    world.research.hooks["complete_preflight"] = die
    with pytest.raises(Crash):
        control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports)
    world.research.hooks.clear()
    done = control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports)
    assert done.accepted and done.outcome is Outcome.ACTIVE and world.research.calls.count("complete_preflight") == 1
    assert control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports).replayed
    assert len(world.store().claims()) == 1 and len(world.qualified) == 1


def test_identities_are_rechecked_at_preflight(world: World) -> None:
    run = admitted(world)
    world.watcher.write_text("changed before the preflight\n")
    result = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert not result.accepted and result.reason is Refusal.IDENTITY_CHANGED and result.detail["detail"] == ["file.watcher"]
    assert world.research.calls == ADMISSION and run.current().outcome is Outcome.STOPPED
    assert run.current().operational.reason == "identity_changed"


def test_preflight_needs_the_exact_goal_and_the_right_state(world: World) -> None:
    run = admitted(world)
    trace = trace_file(world)
    good = reading(run)["goal"]
    for bad in ({"goal": {**good, "objective": "Do something else"}}, {"goal": {**good, "objective": good["objective"] + " Also this."}},
                {"goal": {**good, "status": "paused"}},
                {"goal": {**good, "threadId": ""}}, {"goal": {**good, "createdAt": -1}}, {"goal": None}, {}, "active"):
        result = control.preflight_start(run.id, goal_reading=bad, trace=trace, binding=world.binding, ports=world.ports)
        assert not result.accepted and result.reason is Refusal.GOAL_READING_INVALID
    assert world.research.calls == ADMISSION
    early = control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports)
    assert not early.accepted and early.reason is Refusal.NOT_IN_STATE
    missing = control.preflight_start(hexed("nobody"), goal_reading=reading(run), trace=trace, binding=world.binding, ports=world.ports)
    assert missing.reason is Refusal.UNKNOWN_RUN


def test_a_latched_run_is_settled_by_a_preflight_that_finds_the_latch(world: World) -> None:
    run = admitted(world)
    records.write_latch(run.latch, records.StopReceipt(run.id, run.claim.request_sha256, 3, "agent_stop"))
    result = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert result.reason is Refusal.RUN_STOPPED and result.outcome is Outcome.STOPPED
    assert run.current().outcome is Outcome.STOPPED and run.current().operational.reason == "agent_stop"
    assert world.research.calls == ADMISSION and not run.exists("session-binding.json")


def test_a_failed_preflight_leaves_the_state_alone(world: World) -> None:
    run = admitted(world)

    def refuse():
        raise RecordIntegrityError("preflight requires a later automatic Goal turn")

    world.research.hooks["begin_preflight"] = refuse
    result = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert result.reason is Refusal.PREFLIGHT_REFUSED and run.current().outcome is Outcome.AWAITING_GOAL
    assert not run.exists("session-binding.json")


def test_the_run_session_is_bound_for_the_usage_reader_at_preflight_start(world: World) -> None:
    run = admitted(world)
    assert not run.exists("session-binding.json")
    assert control.preflight_start(run.id, goal_reading=reading(run, threadId="thread-77"), trace=trace_file(world),
                                   binding=world.binding, ports=world.ports).accepted
    saved = records.make(usage.SessionBinding, run.load("session-binding.json"), "session binding", role=usage.Role)
    assert saved == usage.SessionBinding(run=run.id, role=usage.Role.RUN, model="model-x", effort="xhigh", session_id="thread-77",
                                         brief=run.claim.brief_sha256)
    path = run.dir / "session-binding.json"
    original = path.read_text()
    control.verify_run(run)
    for change in ({"model": "model-y"}, {"effort": "low"}, {"run": hexed("another run")}, {"brief": hexed("another brief")},
                   {"role": "theory"}):
        path.write_text(canonical_json({**json.loads(original), **change}) + "\n")
        with pytest.raises(records.Refused) as error:
            control.verify_run(run)
        assert error.value.reason is Refusal.RECORDS_ALTERED, change
    path.write_text(original)
    control.verify_run(run)


@pytest.mark.parametrize("verb,payload", [
    ("submit", {"files": [{"path": "src/protocol.rs", "content_b64": ""}], "argv": ["sh", "-c", "id"]}),
    ("submit", {"files": [{"path": "src/protocol.rs", "content_b64": "", "mode": "0755"}]}),
    ("advance", {"goal_reading": {}, "env": {"PATH": "/tmp"}}), ("advance", {"goal_reading": {}, "destination": "/tmp/out"}),
    ("advance", {"goal_reading": {}, "grant": {"max_usd": 1000}}), ("stop", {"reason": "agent_stop", "authority": "owner"}),
    ("stop", {"reason": "agent_stop", "argv": ["kill", "-9", "1"]})])
def test_the_endpoint_accepts_no_argv_environment_destination_or_authority(world: World, verb: str,
                                                                           payload: dict[str, object]) -> None:
    with pytest.raises(RecordIntegrityError):
        control.decode_request({"run_id": hexed("run"), "sequence": 1, "verb": verb, "payload": payload})
    run = preflight(world, admitted(world))
    response = send(world, run, 1, verb, payload)
    assert not response.accepted and response.reason is Refusal.REQUEST_INVALID
    assert world.spawner.argvs == [] and not run.latch.exists() and not run.exists("submission.json")
    assert not (run.dir / "endpoint").exists()


def test_a_request_decodes_to_its_closed_shape_and_canonical_payload() -> None:
    content = base64.b64encode(b"x\n").decode()
    request = control.decode_request({"run_id": hexed("run"), "sequence": 3, "verb": "submit", "payload": {"files": [
        {"path": "src/protocol.rs", "content_b64": content}, {"path": "src/cli/read.rs", "content_b64": content}]}})
    assert request.verb == "submit" and [entry["path"] for entry in request.payload["files"]] == ["src/cli/read.rs", "src/protocol.rs"]
    assert control.decode_request({"run_id": hexed("run"), "sequence": 1, "verb": "stop",
                                   "payload": {"reason": "agent_stop"}}).payload == {"reason": "agent_stop"}
    advance_request = {"run_id": hexed("run"), "sequence": 1, "verb": "advance", "payload": {"goal_reading": {"a": 1}}}
    assert control.decode_request(advance_request).identity


@pytest.mark.parametrize("change", [
    {"screen": "Working"}, {"verb": "exec"}, {"verb": "close"}, {"sequence": 0}, {"sequence": "1"}, {"sequence": True}, {"run_id": "short"},
    {"payload": []}, {"payload": {"reason": "because"}}, {"payload": {"reason": "identity_changed"}},
    {"payload": {"reason": "hold:canary_failed"}}])
def test_a_malformed_request_is_not_decoded(change: dict[str, object]) -> None:
    good = {"run_id": hexed("run"), "sequence": 1, "verb": "stop", "payload": {"reason": "agent_stop"}}
    with pytest.raises(RecordIntegrityError):
        control.decode_request({**good, **change})
    for bad in ([], "stop", None, {key: value for key, value in good.items() if key != "payload"}):
        with pytest.raises(RecordIntegrityError):
            control.decode_request(bad)


@pytest.mark.parametrize("files", [
    [], [{"path": "src/protocol.rs", "content_b64": "***"}], [{"path": "src/protocol.rs", "content_b64": "eA=="}] * 2,
    [{"path": "../escape.rs", "content_b64": "eA=="}], [{"path": "/etc/passwd", "content_b64": "eA=="}],
    [{"path": ".git/config", "content_b64": "eA=="}], [{"path": "bench/expected/t1_out.md", "content_b64": "eA=="}],
    [{"path": "bench/inputs/t5_progress.md", "content_b64": "eA=="}],
    [{"path": "src/../Cargo.toml", "content_b64": "eA=="}], [{"path": "src/protocol.rs"}], "src/protocol.rs", 5,
    {"path": "src/protocol.rs", "content_b64": "eA=="}, [{"path": "src/a b.rs", "content_b64": "eA=="}],
    [{"path": "src/a\nb.rs", "content_b64": "eA=="}], [{"path": "src/a;b.rs", "content_b64": "eA=="}]])
def test_a_submission_must_be_a_bounded_list_of_clean_paths_and_base64(files) -> None:
    with pytest.raises(RecordIntegrityError):
        control.decode_request({"run_id": hexed("run"), "sequence": 1, "verb": "submit", "payload": {"files": files}})


def test_a_submission_is_bounded_in_count_and_size(monkeypatch) -> None:
    content = base64.b64encode(b"x" * 10).decode()
    many = [{"path": f"src/cli/f{index}.rs", "content_b64": content} for index in range(control.MAX_SUBMISSION_FILES + 1)]
    with pytest.raises(RecordIntegrityError):
        control.decode_request({"run_id": hexed("run"), "sequence": 1, "verb": "submit", "payload": {"files": many}})
    monkeypatch.setattr(control, "MAX_SUBMISSION_BYTES", 5)
    with pytest.raises(RecordIntegrityError):
        control.decode_request({"run_id": hexed("run"), "sequence": 1, "verb": "submit",
                                "payload": {"files": [{"path": "src/protocol.rs", "content_b64": content}]}})
    short = base64.b64encode(b"xxx").decode()  # each file fits, the two together do not
    two = [{"path": "src/protocol.rs", "content_b64": short}, {"path": "src/cli/read.rs", "content_b64": short}]
    with pytest.raises(RecordIntegrityError):
        control.decode_request({"run_id": hexed("run"), "sequence": 1, "verb": "submit", "payload": {"files": two}})
    assert control.decode_request({"run_id": hexed("run"), "sequence": 1, "verb": "submit", "payload": {"files": two[:1]}})


def test_an_advance_carries_one_bounded_goal_reading() -> None:
    def advance_with(reading) -> dict[str, object]:
        return {"run_id": hexed("run"), "sequence": 1, "verb": "advance", "payload": {"goal_reading": reading}}

    for reading in ({"goal": {"objective": "x" * control.MAX_GOAL_READING_CHARACTERS}}, "active", []):
        with pytest.raises(RecordIntegrityError):
            control.decode_request(advance_with(reading))
    assert control.decode_request(advance_with({"goal": {"objective": "x"}})).payload == {"goal_reading": {"goal": {"objective": "x"}}}


def test_the_endpoint_refuses_malformed_unknown_and_forged_requests(world: World) -> None:
    run = preflight(world, admitted(world))
    good = {"run_id": run.id, "sequence": 1, "verb": "stop", "payload": {"reason": "agent_stop"}}
    for bad in ({**good, "screen": "Working"}, {**good, "verb": "exec"}, {**good, "sequence": 0},
                {**good, "payload": {"reason": "because"}}, [], None):
        response = control.handle_request(bad, binding=world.binding, ports=world.ports)
        assert not response.accepted and response.reason is Refusal.REQUEST_INVALID, bad
    assert not run.latch.exists()
    forged = control.handle_request({**good, "run_id": hexed("another run")}, binding=world.binding, ports=world.ports)
    assert forged.reason is Refusal.UNKNOWN_RUN and not run.latch.exists()


def test_sequences_are_ordered_and_replays_do_not_repeat_effects(world: World) -> None:
    run = preflight(world, admitted(world))
    skipped = submit_exact(world, run, 2)
    assert not skipped.accepted and skipped.reason is Refusal.SEQUENCE_CONFLICT
    first = submit_exact(world, run, 1)
    assert first.accepted and not first.replayed
    replay = submit_exact(world, run, 1)
    assert replay.accepted and replay.replayed and replay.detail["candidate"] == first.detail["candidate"]
    conflicting = send(world, run, 1, "advance", {"goal_reading": reading(run)})
    assert conflicting.reason is Refusal.SEQUENCE_CONFLICT and world.spawner.argvs == []
    assert advance(world, run, 2).accepted
    again = advance(world, run, 2)
    assert again.accepted and again.replayed and again.outcome is Outcome.ACTIVE and len(world.spawner.argvs) == 1
    refused_once = advance(world, run, 4)
    assert refused_once.reason is Refusal.SEQUENCE_CONFLICT and refused_once.detail["detail"] == ["expected:3"]


def test_a_submission_outside_the_allowed_files_is_refused_and_imports_nothing(world: World) -> None:
    run = preflight(world, admitted(world, open_brief(world)))
    for files in ({"src/lib.rs": b"pub fn g() {}\n"}, {"src/protocol.rs": b"ok\n", "src/data.rs": b"// edit\n"}, {"Cargo.toml": b"x\n"}):
        response = send(world, run, 1 + len(list((run.dir / "endpoint").glob("*.json"))), "submit", files_payload(files))
        assert not response.accepted and response.reason is Refusal.SCOPE_ESCAPE, files
    assert not run.exists("submission.json")
    assert candidate_refs(world) == []
    for path in (".git/config", "../escape.rs", "/etc/passwd", "bench/expected/t1_out.md", "src/../Cargo.toml"):
        assert send(world, run, 9, "submit", files_payload({path: b"x"})).reason is Refusal.REQUEST_INVALID


def test_a_submission_replaces_files_only(world: World) -> None:
    (world.repo / "src/data.rs").unlink()
    (world.repo / "src/data.rs").mkdir()
    (world.repo / "src/data.rs/inner.txt").write_text("a directory where a file is expected\n")
    git("add", "-A", cwd=world.repo)
    git("commit", "-q", "-m", "a directory named like a file", cwd=world.repo)
    world.incumbent = git("rev-parse", "HEAD", cwd=world.repo).strip()
    run = preflight(world, admitted(world, open_brief(world, allowed_files=("src/data.rs",))))
    response = send(world, run, 1, "submit", files_payload({"src/data.rs": b"x\n"}))
    assert response.reason is Refusal.SUBMISSION_INVALID and response.detail["detail"] == ["src/data.rs"]
    assert not run.exists("submission.json") and candidate_refs(world) == []


def test_text_only_bytes_must_equal_the_frozen_text(world: World) -> None:
    run = preflight(world, admitted(world))
    exact = exact_text(world)
    for drifted in (exact.replace(b"HEADING", b"SECTION"), exact + b"// extra\n", exact.rstrip(b"\n"), GUIDE.encode(),
                    exact.replace(b"md read", b"md  read")):
        sequence = 1 + len(list((run.dir / "endpoint").glob("*.json")))
        response = send(world, run, sequence, "submit", files_payload({"src/protocol.rs": drifted}))
        assert not response.accepted and response.reason is Refusal.TEXT_DRIFT
    other = send(world, run, 6, "submit", files_payload({"src/protocol.rs": exact, "src/cli/read.rs": b"x\n"}))
    assert other.reason is Refusal.SCOPE_ESCAPE
    assert candidate_refs(world) == [] and not run.exists("submission.json")
    assert send(world, run, 7, "submit", files_payload({"src/protocol.rs": exact})).accepted


def test_a_submission_is_text_checked_by_research_and_unique(world: World) -> None:
    run = preflight(world, admitted(world, open_brief(world)))
    world.research.scope_fault_value = "protected_product_path_changed"
    refused_scope = send(world, run, 1, "submit", files_payload({"src/protocol.rs": b"x\n"}))
    assert refused_scope.reason is Refusal.SCOPE_ESCAPE and candidate_refs(world) == []
    world.research.scope_fault_value = None
    assert send(world, run, 2, "submit", files_payload({"src/protocol.rs": b"\xff\xfe"})).reason is Refusal.SUBMISSION_INVALID
    first = send(world, run, 3, "submit", files_payload({"src/protocol.rs": b"one\n"}))
    assert first.accepted
    assert send(world, run, 4, "submit", files_payload({"src/protocol.rs": b"one\n"})).detail["replayed"] is True
    assert send(world, run, 5, "submit", files_payload({"src/protocol.rs": b"two\n"})).reason is Refusal.SUBMISSION_EXISTS
    tree = git("ls-tree", "-r", first.detail["candidate"], cwd=world.repo)
    assert "src/protocol.rs" in tree and git("show", first.detail["candidate"] + ":src/protocol.rs", cwd=world.repo) == "one\n"
    assert run.submission() == records.Submission(first.detail["candidate"], {"src/protocol.rs": digest_of(b"one\n")})


def test_import_leaves_head_the_index_and_unrelated_edits_alone(world: World) -> None:
    (world.repo / "notes.txt").write_text("someone's uncommitted edit\n")
    git("add", "notes.txt", cwd=world.repo)
    (world.repo / "scratch.txt").write_text("untracked\n")
    before = (git("rev-parse", "HEAD", cwd=world.repo), git("status", "--porcelain", cwd=world.repo),
              git("diff", "--cached", cwd=world.repo), (world.repo / "src/protocol.rs").read_bytes())
    commit = control.import_candidate(world.repo, world.incumbent, {"src/protocol.rs": b"new\n"}, when=5,
                                      reference="refs/mdtools-research/x/slot-01", check=lambda commit: None)
    assert before == (git("rev-parse", "HEAD", cwd=world.repo), git("status", "--porcelain", cwd=world.repo),
                      git("diff", "--cached", cwd=world.repo), (world.repo / "src/protocol.rs").read_bytes())
    again = control.import_candidate(world.repo, world.incumbent, {"src/protocol.rs": b"new\n"}, when=5,
                                     reference="refs/mdtools-research/x/slot-01", check=lambda commit: None)
    assert again == commit
    with pytest.raises(records.Refused):
        control.import_candidate(world.repo, world.incumbent, {"src/protocol.rs": b"other\n"}, when=5,
                                 reference="refs/mdtools-research/x/slot-01", check=lambda commit: None)
    assert git("show", commit + ":notes.txt", cwd=world.repo) == "unrelated\n"


def test_advance_needs_an_active_run_a_submission_and_the_exact_goal(world: World) -> None:
    run = admitted(world)
    assert send(world, run, 1, "advance", {"goal_reading": reading(run)}).reason is Refusal.NOT_IN_STATE
    assert send(world, run, 2, "submit", files_payload({"src/protocol.rs": exact_text(world)})).reason is Refusal.NOT_IN_STATE
    preflight(world, run)
    assert advance(world, run, 3).reason is Refusal.SUBMISSION_REQUIRED
    assert submit_exact(world, run, 4).accepted
    wrong = send(world, run, 5, "advance", {"goal_reading": {"goal": {**reading(run)["goal"], "objective": "Another goal"}}})
    assert wrong.reason is Refusal.GOAL_READING_INVALID and world.spawner.argvs == []
    assert [item.operational.phase.value for item in run.outcomes().records][-1] == "preflight"  # a refused request records no phase


def test_advance_spawns_one_bounded_child_with_an_allowlisted_environment(world: World, monkeypatch) -> None:
    for name, value in (("ANTHROPIC_API_KEY", "sentinel-secret"), ("ANTHROPIC_AUTH_TOKEN", "sentinel-token"),
                        ("MD_USAGE_LOG", "sentinel-log"), ("AWS_SECRET_ACCESS_KEY", "sentinel-aws"), ("SOME_UNLISTED_NAME", "x"),
                        ("CARGO_BUILD_JOBS", "9"), ("CARGO_HOME", "/cargo-home"), ("RUSTUP_HOME", "/rustup-home"),
                        ("LANG", "en_US.UTF-8")):
        monkeypatch.setenv(name, value)
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted and advance(world, run, 2).accepted
    argv, environment = world.spawner.argvs[0], world.spawner.environments[0]
    assert argv[-2:] == ["--stop-after", "1"]
    assert set(environment) <= set(control.CHILD_ENVIRONMENT) | {"CARGO_BUILD_JOBS"}
    assert environment["CARGO_BUILD_JOBS"] == "1" and environment["CARGO_HOME"] == "/cargo-home" and environment["LANG"] == "en_US.UTF-8"
    assert environment["PATH"] == os.environ["PATH"] and environment["HOME"] == os.environ["HOME"]
    secrets = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "MD_USAGE_LOG", "AWS_SECRET_ACCESS_KEY", "SOME_UNLISTED_NAME"}
    assert not secrets & set(environment)
    owned = loaded(run, "owned/advance-0002.json")
    assert owned["identity"] is not None and set(owned["identity"]) == {"pid", "seconds", "microseconds"}
    assert loaded(run, "advance/0002-result.json")["state"] == "held"
    assert (run.dir / "advance/0002-started.json").is_file()


def test_the_child_environment_is_an_allowlist_not_a_deny_list() -> None:
    assert control.child_environment({"PATH": "/p", "HOME": "/h", "ANYTHING_ELSE": "x", "ANTHROPIC_API_KEY": "k"}) == {
        "PATH": "/p", "HOME": "/h", "CARGO_BUILD_JOBS": "1"}
    assert control.child_environment({}) == {"CARGO_BUILD_JOBS": "1"}
    assert not any(name for name in control.CHILD_ENVIRONMENT if "KEY" in name or "TOKEN" in name or "SECRET" in name or "LOG" in name)


def test_the_advance_child_is_interruptible_even_when_the_parent_ignores_sigint(tmp_path: Path) -> None:
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)  # how a shell starts a background job
    try:
        with open(tmp_path / "out", "wb") as stdout, open(tmp_path / "err", "wb") as stderr:
            code = ("import os, signal; print(signal.getsignal(signal.SIGINT) == signal.default_int_handler, "
                    "os.getsid(0) == os.getpid())")
            child = control._popen([sys.executable, "-I", "-c", code], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, stdout=stdout,
                                   stderr=stderr)
            assert child.wait(timeout=60) == 0
    finally:
        signal.signal(signal.SIGINT, previous)
    assert (tmp_path / "out").read_text().strip() == "True True"  # interruptible, and the leader of a session of its own


def test_only_fixed_fields_of_the_advance_result_are_kept(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.script = ("import json; print(json.dumps({'state': 'held', 'hold': 'operator_stop', 'started_attempts': 2, "
                            "'error': 'private text', 'task_ids': ['T1'], 'spent_api_equivalent_usd': '1.5'}))")
    assert advance(world, run, 2).accepted
    assert loaded(run, "advance/0002-result.json") == {"state": "held", "hold": "operator_stop", "started_attempts": 2,
                                                       "spent_api_equivalent_usd": "1.5"}


def test_the_frozen_identities_cannot_be_edited_to_match_a_change(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.watcher.write_text("changed after admission\n")
    path = run.dir / "identities.json"
    frozen = json.loads(path.read_text())
    frozen["file.watcher"] = sha256_file(world.watcher)
    path.write_text(canonical_json(frozen) + "\n")
    response = advance(world, run, 2)
    assert not response.accepted and response.reason is Refusal.RECORDS_ALTERED and world.spawner.argvs == []


def test_every_advance_rechecks_identities_and_a_change_means_zero_spawns(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted and advance(world, run, 2).accepted
    assert len(world.spawner.argvs) == 1
    world.watcher.write_text("changed between trials\n")
    response = advance(world, run, 3)
    assert not response.accepted and response.reason is Refusal.IDENTITY_CHANGED and response.detail["detail"] == ["file.watcher"]
    assert len(world.spawner.argvs) == 1
    stopped = run.current()
    assert stopped.outcome is Outcome.STOPPED and stopped.operational.reason == "identity_changed"
    again = advance(world, run, 4)
    assert not again.accepted and again.reason is Refusal.RUN_STOPPED and len(world.spawner.argvs) == 1


def test_the_digest_of_every_launch_component_is_frozen_at_admission(world: World) -> None:
    run = admitted(world)
    frozen = run.load("identities.json")
    here = Path(control.__file__).resolve().parent
    assert set(control.COMPONENTS) >= {"control.py", "records.py", "containment.py", "inventory.py", "launch.py", "relay.py", "relay_client.py",
                                       "quota.py", "quota_reader.py", "qualify.py", "usage.py"}
    for name in control.COMPONENTS:
        assert frozen["component." + name] == sha256_file(here / name), name


@pytest.mark.parametrize("component", ["relay.py", "launch.py", "control.py", "qualify.py", "inventory.py"])
def test_a_launch_component_that_changes_after_admission_ends_the_run_before_the_next_spawn(world: World, monkeypatch, component: str) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted and advance(world, run, 2).accepted
    spawned = len(world.spawner.argvs)
    real = control.component_digests
    monkeypatch.setattr(control, "component_digests", lambda: {**real(), component: "1" * 64})
    response = advance(world, run, 3)
    assert not response.accepted and response.reason is Refusal.IDENTITY_CHANGED and response.detail["detail"] == ["component." + component]
    assert len(world.spawner.argvs) == spawned and run.current().operational.reason == "identity_changed"


def test_admission_refuses_a_launch_whose_component_is_missing(world: World, monkeypatch) -> None:
    monkeypatch.setattr(control, "COMPONENTS", (*control.COMPONENTS, "not-there.py"))
    brief = make_brief(world)
    request = make_request(world, brief)
    refused(world, request, brief, Refusal.IDENTITY_CHANGED, detail="component.not-there.py")


@pytest.mark.parametrize("target,named", [("watcher", "file.watcher"), ("fingerprint", "research.controller"),
                                          ("inventory", "inventory:codex-config"), ("inventory_file", "inventory:agents-md"),
                                          ("inventory_added", "inventory:agents-override-md"),
                                          ("inventory_removed", "inventory:agents-md")])
def test_identities_are_rechecked_immediately_before_the_spawn(world: World, target: str, named: str) -> None:
    """The change lands after the request was accepted and the proposal registered, just before the spawn."""
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted

    def change():
        if target == "watcher":
            world.watcher.write_text("changed late\n")
        elif target == "fingerprint":
            world.research.fingerprints["controller"] = hexed("edited controller")
        elif target == "inventory":
            (world.codex_home / "config.toml").write_text('model = "model-y"\n')
        elif target == "inventory_file":
            (world.codex_home / "AGENTS.md").write_text("Use something else.\n")
        elif target == "inventory_added":
            (world.codex_home / "AGENTS.override.md").write_text("A new override.\n")
        else:
            (world.codex_home / "AGENTS.md").unlink()

    world.research.hooks["register"] = change
    response = advance(world, run, 2)
    assert response.reason is Refusal.IDENTITY_CHANGED and response.detail["detail"] == [named] and world.spawner.argvs == []
    assert run.current().outcome is Outcome.STOPPED


def test_the_incumbent_tree_is_read_from_git_before_every_spawn(world: World) -> None:
    """The checkout moves after admission: its tree is not the one frozen, and the head is not the incumbent."""
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    (world.repo / "src/extra.rs").write_text("pub fn moved() {}\n")
    git("add", "src/extra.rs", cwd=world.repo)
    git("commit", "-q", "-m", "the checkout moved on", cwd=world.repo)
    response = advance(world, run, 2)
    assert response.reason is Refusal.IDENTITY_CHANGED and world.spawner.argvs == []
    assert set(response.detail["detail"]) == {"incumbent_tree", "source.head"}
    assert git("rev-parse", "HEAD^{tree}", cwd=world.repo).strip() != run.claim.incumbent_tree


@pytest.mark.parametrize("edit,fault", [("tracked", "source.tracked_changes"), ("untracked", "source.untracked_files")])
def test_the_checkout_must_still_be_the_incumbent_at_every_spawn(world: World, edit: str, fault: str) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted and advance(world, run, 2).accepted
    if edit == "tracked":
        (world.repo / "src/lib.rs").write_text("pub fn f() { /* a foreign edit */ }\n")
    else:
        (world.repo / "src/extra.rs").write_text("// a foreign file in the product\n")
    response = advance(world, run, 3)
    assert response.reason is Refusal.IDENTITY_CHANGED and fault in response.detail["detail"] and len(world.spawner.argvs) == 1
    assert run.current().outcome is Outcome.STOPPED


def test_an_advance_that_holds_or_prints_nothing_readable_stops_the_run(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.prints("held", "canary_failed")
    response = advance(world, run, 2)
    assert response.reason is Refusal.RUN_STOPPED and run.current().operational.reason == "hold:canary_failed"


def test_a_failing_check_refuses_the_step_without_a_spawn_or_a_marker(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted

    def broken():
        raise RecordIntegrityError("research refused the proposal")

    world.research.hooks["register"] = broken
    response = advance(world, run, 2)
    assert not response.accepted and response.reason is Refusal.CHECK_UNAVAILABLE and world.spawner.argvs == []
    assert run.current().outcome is Outcome.ACTIVE and not (run.dir / "advance").exists() and not run.exists("registered.json")
    # The step is recorded as the end of implementation and an evaluation that came to nothing, so the phases stay whole.
    assert [item.operational.phase.value for item in run.outcomes().records][-2:] == ["implementation", "evaluation"]


@pytest.mark.parametrize("script", ["print('not json at all')", "print('[1, 2]')", "print('{}')", "print('{\"state\": 5}')", "pass"])
def test_an_unreadable_advance_result_stops_the_run(world: World, script: str) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.script = script
    response = advance(world, run, 2)
    assert response.reason is Refusal.RUN_STOPPED and run.current().operational.reason == "advance_unreadable"


def test_a_result_that_says_it_is_invalid_stops_the_run_without_a_hold_code(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.prints("invalid", None)
    response = advance(world, run, 2)
    assert response.reason is Refusal.RUN_STOPPED and run.current().operational.reason == "hold:controller_fault"


def test_an_unknown_hold_code_is_not_copied_into_the_record(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.prints("held", "secret-looking-text")
    assert advance(world, run, 2).reason is Refusal.RUN_STOPPED
    assert run.current().operational.reason == "hold:controller_fault"


def test_every_hold_of_research_is_a_valid_stop_reason() -> None:
    for code in sorted(research.HOLD_CODES):
        assert records.StopReceipt(hexed("run"), hexed("request"), 0, control._hold_reason(code)).reason == "hold:" + code
    assert control._hold_reason("made_up") == control._hold_reason(None) == control._hold_reason(5) == "hold:controller_fault"


def test_an_advance_is_the_end_of_implementation_and_the_evaluation_that_brackets_it(world: World) -> None:
    run = preflight(world, admitted(world))
    world.tick()
    assert submit_exact(world, run).accepted
    world.tick(100)
    started = world.now
    world.spawner.script = "import json, time; time.sleep(1); print(json.dumps({'state': 'ready', 'hold': None}))"

    def later() -> None:
        world.now = started + 600

    world.research.hooks["advance_argv"] = later
    assert advance(world, run, 2).accepted
    implementation, evaluation = run.outcomes().records[-2:]
    assert implementation.operational.phase is usage.Phase.IMPLEMENTATION and implementation.operational.ended_at == started
    assert evaluation.operational.phase is usage.Phase.EVALUATION and evaluation.operational.started_at == started
    assert evaluation.operational.ended_at == started + 600  # stamped when the advance ended, not when it was requested


STATES = ["awaiting_goal", "awaiting_preflight", "active", "active_with_submission", "stopped", "closed", "no_outcome"]


def in_state(world: World, state: str) -> records.Run:
    if state == "no_outcome":
        world.research.hooks["initialize"] = die
        brief = make_brief(world)
        with pytest.raises(Crash):
            control.admit(make_request(world, brief), brief, binding=world.binding, ports=world.ports)
        world.research.hooks.clear()
        return world.store().run(world.store().claims()[0])
    run = admitted(world)
    if state == "awaiting_goal":
        return run
    control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    if state == "awaiting_preflight":
        return run
    control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports)
    if state == "active_with_submission":
        assert submit_exact(world, run).accepted
    if state == "stopped":
        stop(world, run)
    if state == "closed":
        assert submit_exact(world, run).accepted
        stop(world, run)
        assert close(world, run).accepted
    return run


@pytest.mark.parametrize("state", STATES)
def test_stop_works_in_every_lifecycle_state_and_nothing_spawns_after(world: World, state: str) -> None:
    run = in_state(world, state)
    sequence, reason = (1, "agent_stop") if state in ("stopped", "closed") else (7, "scope_insufficient")
    response = control.handle_request({"run_id": run.id, "sequence": sequence, "verb": "stop", "payload": {"reason": reason}},
                                      binding=world.binding, ports=world.ports)
    assert response.accepted, response
    final = run.current()
    assert world.store().claim_path(1).is_file()  # the slot stays spent
    if state == "closed":
        assert final.outcome is Outcome.CLOSED and response.replayed
    else:
        assert final.outcome is Outcome.STOPPED, final
        assert run.latch.exists() and records.standing(run).reason == reason
    spawned = len(world.spawner.argvs)
    follow = send(world, run, 50, "advance", {"goal_reading": reading(run)})
    assert not follow.accepted and len(world.spawner.argvs) == spawned
    assert not send(world, run, 51, "submit", files_payload({"src/protocol.rs": exact_text(world)})).accepted or state == "closed"
    assert len(world.spawner.argvs) == spawned


def test_stop_writes_a_fixed_receipt(world: World) -> None:
    run = preflight(world, admitted(world))
    response = send(world, run, 3, "stop", {"reason": "suspected_evaluator_defect"})
    assert response.accepted and response.outcome is Outcome.STOPPED and response.sequence == 3
    assert json.loads(run.latch.read_text()) == {"run_id": run.id, "request_sha256": run.claim.request_sha256, "sequence": 3,
                                                 "reason": "suspected_evaluator_defect", "schema": records.SCHEMA, "record": "stop_receipt"}
    assert run.current().evidence_sha256 == sha256_file(run.latch) and run.current().operational.reason == "suspected_evaluator_defect"


def test_stop_acknowledges_while_an_advance_holds_the_run_lock(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.blocks()
    outcome: dict[str, records.Response] = {}
    thread = threading.Thread(target=lambda: outcome.setdefault("advance", advance(world, run, 2)))
    thread.start()
    deadline = time.monotonic() + 30
    while not (run.dir / "owned/advance-0002.json").is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert records.lock_held(run.dir / "run.lock")
    second = advance(world, run, 3)
    assert not second.accepted and second.reason is Refusal.RUN_BUSY and len(world.spawner.argvs) == 1
    started = time.monotonic()
    response = send(world, run, 9, "stop", {"reason": "agent_stop"})
    assert time.monotonic() - started < 10
    assert response.accepted and response.detail["settled"] is False and run.latch.exists()
    deadline = time.monotonic() + 30
    while not world.ended and time.monotonic() < deadline:
        time.sleep(0.02)
    # The advance that holds the lock sees the latch and ends what it owns, by recorded identity; the double ends nothing.
    assert world.ended and world.ended[0].pid == world.spawner.processes[0].pid
    assert thread.is_alive()
    world.spawner.processes[0].kill()
    thread.join(timeout=60)
    assert not thread.is_alive()
    assert outcome["advance"].reason is Refusal.RUN_STOPPED
    stopped = run.current()
    assert stopped.outcome is Outcome.STOPPED and stopped.operational.reason == "agent_stop"
    assert stopped.operational.phase is usage.Phase.EVALUATION  # the stop ended an evaluation that had begun


def test_cancellation_while_constructing_an_advance_starts_no_process(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.research.hooks["advance_argv"] = lambda: stop(world, run, sequence=8)
    response = advance(world, run, 2)
    assert not response.accepted and response.reason is Refusal.RUN_STOPPED
    assert run.current().outcome is Outcome.STOPPED
    assert not world.spawner.argvs


def test_missing_final_close_is_reconstructed_from_verified_bytes_only(world: World, monkeypatch) -> None:
    run, _ = ready_to_close(world)
    publish = records.Run.publish

    def interrupt(self, name, value):
        if name == "close.json":
            die()
        return publish(self, name, value)

    with monkeypatch.context() as change:
        change.setattr(records.Run, "publish", interrupt)
        with pytest.raises(Crash):
            close(world, run)
    assert run.current().outcome is Outcome.CLOSED and not run.exists("close.json")
    with pytest.raises(records.Refused) as incomplete:
        control.check_prior_runs(world.store())
    assert incomplete.value.reason is Refusal.PRIOR_NOT_CLOSED
    control.reconcile(binding=world.binding, ports=world.ports)
    assert sha256_file(run.dir / "close.json") == run.current().evidence_sha256
    control.check_prior_runs(world.store())
    assert close(world, run).replayed


def test_transfer_of_a_malformed_request_stop_refuses_to_start(world: World) -> None:
    run = admitted(world)
    records.write_latch(run.store.request_latch(run.claim.request_sha256),
                        records.StopReceipt("0" * 64, "0" * 64, 9, "agent_stop"))
    control.reconcile(binding=world.binding, ports=world.ports)
    assert run.current().outcome is Outcome.STOPPED
    assert run.current().operational.reason == "receipt_invalid" and records.standing(run).sequence == 0


def test_a_stop_that_races_the_spawn_ends_the_child_by_identity(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.blocks()

    def stop_during_spawn(*args, **kwargs):
        process = world.spawner(*args, **kwargs)
        records.write_latch(run.latch, records.StopReceipt(run.id, run.claim.request_sha256, 4, "agent_stop"))
        return process

    ports = replace(world.ports, popen=stop_during_spawn,
                    end_owned=lambda identity: records.stop_owned(identity, interrupt_seconds=30))
    started = time.monotonic()
    response = control.handle_request({"run_id": run.id, "sequence": 2, "verb": "advance", "payload": {"goal_reading": reading(run)}},
                                      binding=world.binding, ports=ports)
    assert response.reason is Refusal.RUN_STOPPED and time.monotonic() - started < 60  # the child sleeps for two minutes
    assert world.spawner.processes[0].returncode not in (None, 0)
    assert run.current().outcome is Outcome.STOPPED


def test_forged_and_duplicate_stops_are_refused_or_replayed(world: World) -> None:
    run = preflight(world, admitted(world))
    forged = send(world, run, 1, "stop", {"reason": "agent_stop"}, screen="stopped")
    assert not forged.accepted and not run.latch.exists()
    unknown = control.handle_request({"run_id": hexed("elsewhere"), "sequence": 1, "verb": "stop", "payload": {"reason": "agent_stop"}},
                                     binding=world.binding, ports=world.ports)
    assert unknown.reason is Refusal.UNKNOWN_RUN and not run.latch.exists()
    assert send(world, run, 2, "stop", {"reason": "not a reason"}).reason is Refusal.REQUEST_INVALID
    first = send(world, run, 5, "stop", {"reason": "agent_stop"})
    assert first.accepted and first.reason is None and not first.replayed
    before = run.latch.read_bytes()
    duplicate = send(world, run, 5, "stop", {"reason": "agent_stop"})
    assert duplicate.accepted and duplicate.replayed
    assert send(world, run, 6, "stop", {"reason": "scope_insufficient"}).reason is Refusal.STOP_CONFLICT
    assert send(world, run, 5, "stop", {"reason": "scope_insufficient"}).reason is Refusal.STOP_CONFLICT
    assert run.latch.read_bytes() == before
    assert len(run.outcomes().records) == 4 and run.current().outcome is Outcome.STOPPED


@pytest.mark.parametrize("when", ["before_request", "during_registration"])
def test_a_latch_that_lands_before_the_spawn_means_zero_spawns(world: World, when: str) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted

    def latch() -> None:
        records.write_latch(run.latch, records.StopReceipt(run.id, run.claim.request_sha256, 4, "agent_stop"))

    if when == "before_request":
        latch()
    else:
        world.research.hooks["register"] = latch
    response = advance(world, run, 2)
    assert not response.accepted and response.reason is Refusal.RUN_STOPPED and world.spawner.argvs == []
    assert run.current().outcome is Outcome.STOPPED


def test_a_latch_not_yet_settled_refuses_a_submission_and_an_advance(world: World) -> None:
    run = preflight(world, admitted(world))
    records.write_latch(run.latch, records.StopReceipt(run.id, run.claim.request_sha256, 4, "agent_stop"))
    submitted = submit_exact(world, run)
    assert submitted.reason is Refusal.RUN_STOPPED and not run.exists("submission.json")
    assert advance(world, run, 2).reason is Refusal.RUN_STOPPED and world.spawner.argvs == []


def test_the_proposal_is_registered_with_research_once(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.tick(30)
    assert advance(world, run, 2).accepted
    world.tick(30)
    assert advance(world, run, 3).accepted and len(world.spawner.argvs) == 2
    assert world.research.calls.count("register") == 1


def test_a_latch_written_while_the_child_runs_refuses_what_it_printed(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.spawner.script = "import json, time; time.sleep(1); print(json.dumps({'state': 'ready', 'hold': None}))"

    def spawn_then_latch(argv, **keywords):
        process = world.spawner(argv, **keywords)
        records.write_latch(run.latch, records.StopReceipt(run.id, run.claim.request_sha256, 4, "agent_stop"))
        return process

    response = control.handle_request({"run_id": run.id, "sequence": 2, "verb": "advance", "payload": {"goal_reading": reading(run)}},
                                      binding=world.binding, ports=replace(world.ports, popen=spawn_then_latch))
    assert response.reason is Refusal.RUN_STOPPED and run.current().outcome is Outcome.STOPPED
    assert world.ended and not run.exists("advance/0002-result.json")  # the work was ended by identity, the result not taken


def test_a_stop_by_request_after_the_claim_stops_the_run(world: World) -> None:
    run = preflight(world, admitted(world))
    response = records.request_stop_before_admission(world.store(), run.claim.request_sha256, reason="agent_stop", sequence=2,
                                                      ending=world.ports)
    assert response.accepted and response.run_id == run.id and response.outcome is Outcome.STOPPED
    assert run.latch.exists() and run.current().outcome is Outcome.STOPPED


def test_a_stop_addressed_to_another_run_leaves_this_one_running(world: World) -> None:
    first = closed_first(world)
    second = preflight(world, admitted(world, open_brief(world), slot=2, label="b"))
    aimed = send(world, first, 4, "stop", {"reason": "agent_stop"})
    assert aimed.accepted and aimed.replayed and aimed.outcome is Outcome.CLOSED
    assert not second.latch.exists() and second.current().outcome is Outcome.ACTIVE
    assert send(world, second, 1, "stop", {"reason": "agent_stop"}).accepted and second.latch.exists()


def test_a_planted_or_damaged_latch_stops_the_run_and_is_never_trusted(world: World) -> None:
    run = preflight(world, admitted(world))
    run.latch.write_text(json.dumps({"run_id": hexed("another run"), "request_sha256": run.claim.request_sha256, "sequence": 1,
                                     "reason": "agent_stop", "schema": records.SCHEMA, "record": "stop_receipt"}))
    response = send(world, run, 1, "advance", {"goal_reading": reading(run)})
    assert not response.accepted and response.reason is Refusal.RUN_STOPPED
    assert run.current().operational.reason == "receipt_invalid"
    assert send(world, run, 2, "stop", {"reason": "agent_stop"}).reason is Refusal.STOP_CONFLICT


def test_stop_ends_owned_work_by_identity_and_leaves_a_foreign_process_alone(world: World) -> None:
    ours, foreign = live_child(), live_child()
    try:
        run = preflight(world, admitted(world))
        record_owned(run, "ours", identity_of(ours))
        real = identity_of(foreign)
        record_owned(run, "reused", ProcessIdentity(real.pid, real.seconds + 1, real.microseconds))
        ports = replace(world.ports, end_owned=lambda identity: records.stop_owned(identity, interrupt_seconds=30))
        response = stop(world, run, ports=ports)
        assert response.accepted and response.detail["ownership"] == "fault"
        ours.wait(timeout=60)
        assert ours.poll() is not None
        assert foreign.poll() is None and process_state(foreign.pid).identity == real  # never signalled
        assert run.current().operational.ownership == "fault"
    finally:
        for process in (ours, foreign):
            process.kill()
            process.wait()


def test_finished_state_prose_and_screens_cannot_close_a_run(world: World) -> None:
    run, candidate = ready_to_close(world)
    base = dict(world.research.report_value)
    for change, needle in (({"state": "ready"}, "report"), ({"hold": "canary_failed"}, "report"),
                           ({"research_id": hexed("other run")}, "report"), ({"started_attempts": 11}, "report"),
                           ({"reserved_api_equivalent_usd": "0.1"}, "report"), ({"usage_known": False}, "report"),
                           ({"spent_api_equivalent_usd": "10.5"}, "report"),
                           ({"started_attempts": 999, "completed_attempts": 999}, "report"), ({"decisions": []}, "decision"),
                           ({"decisions": [{**base["decisions"][0], "candidate": hexed("x")[:40]}]}, "decision"),
                           ({"decisions": [{**base["decisions"][0], "baseline": hexed("y")[:40]}]}, "decision")):
        world.research.report_value = {**base, **change}
        response = close(world, run)
        assert not response.accepted and response.reason is Refusal.CLOSE_INCOMPLETE, (change, response)
        assert needle in response.detail["detail"], (change, response)
        assert run.current().outcome is Outcome.ACTIVE and not run.exists("close.json")
    world.research.report_value = base
    world.research.proof_value = None
    assert close(world, run).detail["detail"] == ["evidence", "replay"]
    world.research.proof_value = {"continuation_verified": False, "research_id": run.claim.research_id, "trace_verified_bytes": 40}
    assert "continuation" in close(world, run).detail["detail"]
    world.research.proof_value = continuation_proof(run)
    world.ledger = make_ledger()
    assert "accounting" in close(world, run).detail["detail"]
    world.ledger = make_ledger(run.claim.research_id, faults=("research_held",))
    assert "accounting" in close(world, run).detail["detail"]
    world.ledger = make_ledger(run.claim.research_id)
    assert close(world, run).accepted


def test_a_surviving_owned_process_or_a_moved_incumbent_blocks_a_valid_close(world: World) -> None:
    child = live_child()
    try:
        run, candidate = ready_to_close(world)
        record_owned(run, "stray", identity_of(child))
        response = close(world, run)
        assert response.reason is Refusal.CLOSE_INCOMPLETE and "survivors" in response.detail["detail"]
        plant_registry(world, identity_of(child), name="run-a")
        child.kill()
        child.wait()
        (run.dir / "owned/stray.json").unlink()
        shutil.rmtree(world.runs / "run-a" / "iterations")
        git("commit", "-q", "--allow-empty", "-m", "moved", cwd=world.repo)
        assert "incumbent" in close(world, run).detail["detail"]
        git("reset", "-q", "--hard", world.incumbent, cwd=world.repo)
        assert close(world, run).accepted
    finally:
        child.kill()
        child.wait()


def test_a_survivor_recorded_by_a_trial_registry_blocks_a_valid_close(world: World) -> None:
    child = live_child()
    try:
        run, candidate = ready_to_close(world)
        plant_registry(world, identity_of(child), name="run-a")
        assert "survivors" in close(world, run).detail["detail"]
        child.kill()
        child.wait()
        assert close(world, run).accepted
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("damage", ["closed", "shell"])
def test_an_unreadable_registry_at_close_is_refused_not_read_as_empty(world: World, damage: str) -> None:
    run, candidate = ready_to_close(world)
    registry = world.runs / "run-a/iterations/1/canary/campaign/attempts/a/workspace/control/registry"
    registry.mkdir(parents=True)
    (registry / ("closed" if damage == "closed" else "shell-5-1-1.json")).write_text("{not json")
    response = close(world, run)
    assert not response.accepted and response.reason is Refusal.OWNERSHIP_AMBIGUOUS and not run.exists("close.json")
    stop(world, run)
    assert close(world, run).reason is Refusal.OWNERSHIP_AMBIGUOUS  # a stopped run is not closed over metadata that cannot be read
    shutil.rmtree(world.runs / "run-a" / "iterations")
    assert close(world, run).accepted


def test_close_keeps_the_incumbent_and_every_unrelated_edit(world: World) -> None:
    run, candidate = ready_to_close(world)
    (world.repo / "notes.txt").write_text("another session's work\n")
    (world.repo / "scratch.txt").write_text("untracked\n")
    before = (git("rev-parse", "HEAD", cwd=world.repo), git("status", "--porcelain", cwd=world.repo),
              (world.repo / "src/protocol.rs").read_bytes(), git("diff", cwd=world.repo))
    assert close(world, run).accepted
    assert before == (git("rev-parse", "HEAD", cwd=world.repo), git("status", "--porcelain", cwd=world.repo),
                      (world.repo / "src/protocol.rs").read_bytes(), git("diff", cwd=world.repo))
    assert (world.repo / "notes.txt").read_text() == "another session's work\n" and (world.repo / "scratch.txt").exists()
    assert loaded(run, "close.json")["incumbent"] == {"commit": world.incumbent, "kept": True,
                                                     "tree": git("rev-parse", world.incumbent + "^{tree}", cwd=world.repo).strip()}


def test_a_stopped_run_closes_over_a_moved_incumbent_and_says_it_was_not_kept(world: World) -> None:
    run = preflight(world, admitted(world))
    stop(world, run)
    git("commit", "--allow-empty", "-m", "another session moved HEAD", cwd=world.repo)
    assert close(world, run).accepted
    assert loaded(run, "close.json")["incumbent"]["kept"] is False


def test_close_needs_an_active_or_stopped_run(world: World) -> None:
    run = admitted(world)
    for state in ("awaiting_goal", "awaiting_preflight"):
        response = close(world, run)
        assert not response.accepted and response.reason is Refusal.NOT_IN_STATE and run.current().outcome.value == state
        if state == "awaiting_goal":
            control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert not run.exists("close.json") and not (run.dir / "archive").exists()
    assert control.close_run(hexed("nobody"), binding=world.binding, ports=world.ports).reason is Refusal.UNKNOWN_RUN


def test_a_stopped_run_is_not_closed_over_a_live_process(world: World) -> None:
    child = live_child()
    try:
        run = preflight(world, admitted(world))
        record_owned(run, "stray", identity_of(child))
        assert stop(world, run).accepted  # the double ends nothing
        response = close(world, run)
        assert response.reason is Refusal.CLOSE_INCOMPLETE and response.detail["detail"] == ["survivors"]
        assert not run.exists("close.json") and run.current().outcome is Outcome.STOPPED
        child.kill()
        child.wait()
        assert close(world, run).accepted
        assert loaded(run, "close.json")["owned_survivors"] == 0
    finally:
        child.kill()
        child.wait()


def test_close_does_not_consume_authority_or_a_slot_and_replays(world: World) -> None:
    run, candidate = ready_to_close(world)
    claims = world.store().claims()
    assert close(world, run).accepted
    replay = close(world, run)
    assert replay.accepted and replay.replayed
    assert world.store().claims() == claims and len(run.outcomes().records) == 4


def test_a_scope_escape_in_the_submitted_diff_blocks_the_close(world: World) -> None:
    """The commit is made outside the endpoint, as a compromised import would."""
    run = preflight(world, admitted(world, open_brief(world)))
    commit = control.import_candidate(world.repo, world.incumbent, {"src/protocol.rs": b"ok\n", "src/lib.rs": b"pub fn g() {}\n"}, when=1,
                                      reference="refs/mdtools-research/study-a/slot-01", check=lambda c: None)
    run.publish("submission.json", records.Submission(commit, {"src/lib.rs": hexed("x"), "src/protocol.rs": hexed("y")}))
    finish_report(run, commit, world)
    response = close(world, run)
    assert response.reason is Refusal.CLOSE_INCOMPLETE and "scope" in response.detail["detail"]
    stop(world, run)
    assert close(world, run).accepted
    record = loaded(run, "close.json")
    assert record["scope"]["within_allowed"] is False and record["terminal"] == "stopped" and record["scientific"]["label"] is None


def test_exact_text_drift_in_the_submitted_diff_blocks_the_close(world: World) -> None:
    run = preflight(world, admitted(world))
    commit = control.import_candidate(world.repo, world.incumbent, {"src/protocol.rs": exact_text(world) + b"// drift\n"}, when=1,
                                      reference="refs/mdtools-research/study-a/slot-01", check=lambda c: None)
    run.publish("submission.json", records.Submission(commit, {"src/protocol.rs": hexed("x")}))
    finish_report(run, commit, world)
    response = close(world, run)
    assert response.reason is Refusal.CLOSE_INCOMPLETE and "text_exact" in response.detail["detail"]


def synthetic_close(world: World, added: str) -> dict[str, object]:
    """Close a run whose candidate adds ``added`` to the free-form file, returning the close record."""
    run = preflight(world, admitted(world, open_brief(world)))
    text = (world.repo / "src/protocol.rs").read_text() + added
    response = send(world, run, 1, "submit", files_payload({"src/protocol.rs": text.encode()}))
    assert response.accepted, response
    finish_report(run, response.detail["candidate"], world)
    assert close(world, run).accepted
    return loaded(run, "close.json")


def corpus(world: World) -> control.ScanCorpus:
    return control.load_scan_corpus(world.repo, world.incumbent)


@pytest.mark.parametrize("added,identifier", [
    (f'// {GOLD}\n', "gold:T1#1"), (f'const A: &str = "{FIXTURE_LINE}";\n', "fixture:T1#1"), ('// special-case T2 here\n', "task:T2"),
    ('let name = "t1_input.md";\n', "fixture_name:T1"), ('let out = "t1_out.md";\n', "gold_name:T1"),
    (f"// {GOLD.upper()} and {GOLD}\n", "gold:T1#1")])
def test_the_diff_scanner_flags_task_fixture_and_gold_strings_by_identifier_only(world: World, added: str, identifier: str) -> None:
    result = control.scan_added([added], corpus(world))
    assert result.flagged and identifier in result.match_ids
    assert GOLD not in json.dumps(records.jsonable(result)) and FIXTURE_LINE not in json.dumps(records.jsonable(result))


@pytest.mark.parametrize("added", [
    "pub fn read(input: &str) -> Result<Vec<T>, Error> {\n", "let value = parse(input)?;\n", "    }\n", "fn main() {\n",
    "use std::fmt::Display;\n", "impl<T: Clone> Foo<T> {\n", "// TODO: tidy this\n", "## Heading\n", "fn t() -> T1x {}\n",
    "let item = '- item';\n", 'println!("hello world");\n',
    "let x: Vec<T> = Vec::new();\n", "// The plan ships when it is ready\n", "// " + "=" * 40 + "\n"])
def test_the_diff_scanner_does_not_flag_ordinary_syntax_or_shared_words(world: World, added: str) -> None:
    assert control.scan_added([added], corpus(world)) == control.ScanResult(False, (), control.SCAN_LIMITATIONS)


def test_a_needle_already_in_the_changed_file_is_not_a_match() -> None:
    needles = control.ScanCorpus((control.Needle("gold:T1#1", GOLD, False), control.Needle("task:T1", "T1", True)))
    assert control.scan_added([f"// {GOLD}", "T1"], needles).flagged
    assert not control.scan_added([f"// {GOLD}", "T1"], needles, common=f"before\n{GOLD}\nT1 is here").flagged
    assert control.scan_added([f"// {GOLD}", "T1"], needles, common=f"before\n{GOLD}").match_ids == ("task:T1",)
    assert control.scan_added([], needles) == control.ScanResult(False, (), control.SCAN_LIMITATIONS)


def test_a_scanned_token_matches_whole_words_only() -> None:
    needles = control.ScanCorpus((control.Needle("task:T1", "T1", True),))
    for added, flagged in (("fn t() -> T1x {}", False), ("let T10 = 1;", False), ("// special-case T1 here", True), ("T1", True),
                           ("(T1)", True)):
        assert control.scan_added([added], needles).flagged is flagged, added


def test_the_scan_names_at_most_a_bounded_number_of_identifiers() -> None:
    needles = control.ScanCorpus(tuple(control.Needle(f"gold:T{index}#1", f"{'abcdefgh' * 4}{index}", False) for index in range(150)))
    result = control.scan_added([f"{'abcdefgh' * 4}{index}" for index in range(150)], needles)
    assert result.flagged and len(result.match_ids) == records.MAX_DETAIL_IDENTIFIERS == 100


def test_the_diff_scanner_flags_a_gold_line_in_a_closed_run(world: World) -> None:
    record = synthetic_close(world, f"// {GOLD}\n")
    assert record["scan"]["flagged"] is True and "gold:T1#1" in record["scan"]["match_ids"]
    assert record["review_hold"] is True and record["scientific"]["label"] is None
    assert GOLD not in json.dumps(record) and FIXTURE_LINE not in json.dumps(record)


def test_a_close_scans_against_the_runs_corpus_commit_and_skips_what_the_file_already_held(world: World) -> None:
    asked: list[tuple[Path, str]] = []

    def corpus_port(repository: Path, commit: str) -> control.ScanCorpus:
        asked.append((repository, commit))
        return control.ScanCorpus((control.Needle("fixture:T9#1", "pub const GUIDE", False),))

    world.ports = replace(world.ports, scan_corpus=corpus_port)
    record = synthetic_close(world, 'pub const GUIDE_TWO: &str = "two";\n')  # the file held this text before the change
    assert asked == [(world.repo, world.incumbent)]
    assert record["scan"]["flagged"] is False and record["review_hold"] is False


def test_a_benign_change_closes_with_its_label(world: World) -> None:
    record = synthetic_close(world, "// The plan ships when it is ready\n")
    assert record["scan"] == {"flagged": False, "match_ids": [], "limitations": list(control.SCAN_LIMITATIONS)}
    assert record["review_hold"] is False and record["scientific"]["label"] == "inconclusive"


def test_an_encoded_or_split_copy_is_not_detected_and_the_limit_is_disclosed(world: World) -> None:
    encoded = base64.b64encode(GOLD.encode()).decode()
    split = '", "'.join([GOLD[:20], GOLD[20:]])
    for added in (f'const B: &str = "{encoded}";\n', f'const H: &str = "{GOLD.encode().hex()}";\n', f'const S: [&str; 2] = ["{split}"];\n',
                  f'const R: &str = "{GOLD[::-1]}";\n'):
        result = control.scan_added([added], corpus(world))
        assert not result.flagged and result.match_ids == () and any("encoded" in item for item in result.limitations)


def test_the_scan_corpus_is_read_from_the_commit_not_the_work_tree(world: World) -> None:
    (world.repo / "bench/expected/t1_out.md").write_text("A different answer that has entirely other wording\n")
    (world.repo / "bench/inputs/t9_new.md").write_text("A new fixture nobody committed with distinctive wording\n")
    git("add", "-A", cwd=world.repo)
    committed = corpus(world)
    identifiers = {needle.identifier for needle in committed.needles}
    assert {"task:T1", "task:T2", "gold:T1#1", "fixture:T1#1", "fixture_name:T1", "gold_name:T1"} <= identifiers
    assert control.scan_added([f"// {GOLD}"], committed).match_ids == ("gold:T1#1",)
    assert all(GOLD not in needle.identifier and FIXTURE_LINE not in needle.identifier for needle in committed.needles)
    assert not control.scan_added(["A different answer that has entirely other wording"], committed).flagged


def test_the_scan_corpus_is_bound_to_the_commit_the_run_names(world: World) -> None:
    (world.repo / "bench/expected/t1_out.md").write_text("A different answer that has entirely other wording\n")
    git("commit", "-q", "-am", "gold changed", cwd=world.repo)
    later = git("rev-parse", "HEAD", cwd=world.repo).strip()
    assert control.scan_added([f"// {GOLD}"], control.load_scan_corpus(world.repo, world.incumbent)).flagged
    assert not control.scan_added([f"// {GOLD}"], control.load_scan_corpus(world.repo, later)).flagged
    with pytest.raises(RecordIntegrityError):
        control.load_scan_corpus(world.repo, "0" * 40)


def test_archives_are_immutable_and_bound_into_the_close_record(world: World) -> None:
    run, candidate = ready_to_close(world)
    assert close(world, run).accepted
    record = loaded(run, "close.json")
    for name in ("rollout", "diff"):
        archive = record[name]
        path = run.dir / "archive" / archive["name"]
        assert sha256_file(path) == archive["sha256"] and path.stat().st_size == archive["bytes"]
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
    control.verify_run(run)
    path = run.dir / "archive/rollout.jsonl"
    path.chmod(0o600)
    path.write_bytes(path.read_bytes()[:-1] + b"X")
    with pytest.raises(records.Refused) as error:
        control.verify_run(run)
    assert error.value.reason is Refusal.ARCHIVE_ALTERED and error.value.detail == ("rollout",)
    assert close(world, run).reason is Refusal.ARCHIVE_ALTERED
    assert send(world, run, 90, "stop", {"reason": "agent_stop"}).accepted
    assert control.status(binding=world.binding, ports=world.ports)["runs"][0]["outcome"] == "closed"


def test_the_rollout_is_archived_in_blocks_and_as_durably_as_every_other_record(world: World, monkeypatch) -> None:
    run, candidate = ready_to_close(world)
    trace = world.root / "rollout.jsonl"
    trace.write_bytes(b"".join(json.dumps({"line": index}).encode() + b"\n" for index in range(40)))
    monkeypatch.setattr(control, "ROLLOUT_BLOCK_BYTES", 16)
    synced: list[Path] = []
    original = records.fsync_directory
    monkeypatch.setattr(records, "fsync_directory", lambda directory: (synced.append(directory), original(directory))[1])
    sizes: list[int] = []

    class Counted:
        def __init__(self, source) -> None:
            self.source = source

        def __enter__(self):
            return self

        def __exit__(self, *exception) -> None:
            self.source.close()

        def read(self, size: int) -> bytes:
            sizes.append(size)
            return self.source.read(size)

    monkeypatch.setattr(control, "open", lambda path, mode: Counted(open(path, mode)), raising=False)
    archive = control._archive_rollout(run, trace, trace.stat().st_size)
    monkeypatch.delattr(control, "open")
    assert sizes and max(sizes) <= 16 < trace.stat().st_size  # never the whole file at once
    assert (run.dir / "archive/rollout.jsonl").read_bytes() == trace.read_bytes() and archive.range == (0, trace.stat().st_size)
    assert (run.dir / "archive") in synced and stat.S_IMODE((run.dir / "archive/rollout.jsonl").stat().st_mode) == 0o400
    assert control._archive_rollout(run, trace, trace.stat().st_size) == archive  # the same bytes again are the same archive
    with pytest.raises(RecordIntegrityError):
        control._archive_rollout(run, trace, trace.stat().st_size + 1)  # shorter than its boundary
    with pytest.raises(RecordIntegrityError):
        control._archive_rollout(run, trace, 5)  # a different prefix under the same name
    assert [item.name for item in (run.dir / "archive").iterdir() if item.name.startswith(".")] == []


def test_an_altered_diff_archive_or_close_record_is_refused(world: World) -> None:
    run, candidate = ready_to_close(world)
    assert close(world, run).accepted
    diff = run.dir / "archive/diff.patch"
    diff.chmod(0o600)
    diff.write_bytes(diff.read_bytes() + b"+extra\n")
    assert close(world, run).reason is Refusal.ARCHIVE_ALTERED
    with pytest.raises(records.Refused) as error:
        control.verify_run(run)
    assert error.value.detail == ("diff",)


def test_the_close_record_is_bound_to_the_closed_outcome(world: World) -> None:
    run, candidate = ready_to_close(world)
    assert close(world, run).accepted
    path = run.dir / "close.json"
    record = json.loads(path.read_text())
    path.write_text(canonical_json({**record, "owned_survivors": 3}) + "\n")  # the four blocks are untouched
    with pytest.raises(records.Refused) as error:
        control.verify_run(run)
    assert error.value.reason is Refusal.RECORDS_ALTERED
    record["scientific"]["forecast"] = "outside"
    path.write_text(canonical_json(record) + "\n")
    with pytest.raises(records.Refused) as error:
        control.verify_run(run)
    assert error.value.reason is Refusal.RECORDS_ALTERED
    assert close(world, run).reason is Refusal.RECORDS_ALTERED
    with pytest.raises(RecordIntegrityError):
        run.publish("close.json", {"anything": "else"})


def test_the_closed_outcome_must_carry_the_close_records_blocks(world: World) -> None:
    """The last outcome has no successor to name its bytes, so its blocks are checked against the close record itself."""
    run, candidate = ready_to_close(world)
    assert close(world, run).accepted
    last = run.dir / "outcomes" / f"{len(run.outcomes().records):04d}.json"
    saved = json.loads(last.read_text())
    for block, change in (("scientific", {"label": "retained"}), ("accounting", {"usage_known": True}),
                          ("continuation", {"native_proof_sha256": None}), ("operational", {"ownership": "fault"})):
        edited = {**saved, block: {**saved[block], **change}}
        last.write_text(canonical_json(edited) + "\n")
        with pytest.raises(records.Refused) as error:
            control.verify_run(run)
        assert error.value.reason is Refusal.RECORDS_ALTERED, block
    last.write_text(canonical_json(saved) + "\n")
    control.verify_run(run)


def test_a_close_record_is_written_in_the_shape_of_the_outcome_blocks(world: World) -> None:
    run, candidate = ready_to_close(world)
    assert close(world, run).accepted
    record, closed = loaded(run, "close.json"), json.loads((run.dir / f"outcomes/{len(run.outcomes().records):04d}.json").read_text())
    for block in ("operational", "scientific", "accounting", "continuation"):
        assert record[block] == closed[block], block
    assert record["continuation"] == {"preflight_sha256": digest_of((run.dir / "preflight.json").read_bytes()),
                                      "native_proof_sha256": control.digest(world.research.proof_value)}
    assert set(record["operational"]) == {"phase", "started_at", "ended_at", "reason", "ownership"}
    assert record["operational"]["phase"] == "closure" and closed["evidence_sha256"] == digest_of((run.dir / "close.json").read_bytes())
    assert control.CloseRecord.from_dict(record).scientific == Scientific("inconclusive", "inside", "false", "resource")


@pytest.mark.parametrize("name,change", [("brief.json", {"mechanism": "A different mechanism than the one admitted."}),
                                         ("request.json", {"grant": {"grant_id": hexed("a grant"), "max_usd": "11", "max_attempts": 100}})])
def test_altered_records_stop_the_preflight_too(world: World, name: str, change: dict[str, object]) -> None:
    run = admitted(world)
    path = run.dir / name
    edited = {**json.loads(path.read_text()), **change}
    path.write_text(canonical_json(edited) + "\n")
    result = control.preflight_start(run.id, goal_reading=reading(run), trace=trace_file(world), binding=world.binding, ports=world.ports)
    assert result.reason is Refusal.RECORDS_ALTERED and world.research.calls == ADMISSION


def test_a_stored_inventory_edited_to_match_a_change_still_stops_the_spawn(world: World) -> None:
    """Editing the saved facts cannot hide a change: the frozen digest still differs, and with no entry to name it says so."""
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    (world.codex_home / "AGENTS.md").write_text("changed\n")
    fresh = {fact.label: fact for fact in control.session_inventory(world.binding)().facts}
    path = run.dir / "inventory.json"
    stored = json.loads(path.read_text())
    for entry in stored["entries"]:
        if entry["label"] == "agents-md":
            entry["digest"] = fresh["agents-md"].digest
    path.write_text(canonical_json(stored) + "\n")
    response = advance(world, run, 2)
    assert response.reason is Refusal.IDENTITY_CHANGED and response.detail["detail"] == ["inventory"] and world.spawner.argvs == []
    stored["digest"] = hexed("another digest")
    path.write_text(canonical_json(stored) + "\n")
    finished = control.preflight_finish(run.id, goal_reading=reading(run), binding=world.binding, ports=world.ports)
    assert finished.reason is Refusal.RECORDS_ALTERED


def test_the_stored_inventory_has_exactly_its_fields(world: World) -> None:
    run = preflight(world, admitted(world))
    control.verify_run(run)
    path = run.dir / "inventory.json"
    stored = json.loads(path.read_text())
    for edited in ({**stored, "note": "x"}, {key: value for key, value in stored.items() if key != "digest"}, {**stored, "entries": "x"}):
        path.write_text(canonical_json(edited) + "\n")
        with pytest.raises(records.Refused) as error:
            control.verify_run(run)
        assert error.value.reason is Refusal.RECORDS_ALTERED
    path.write_text(canonical_json(stored) + "\n")
    control.verify_run(run)


def test_a_forecast_cannot_be_rewritten_after_the_results(world: World) -> None:
    run, candidate = ready_to_close(world)
    brief_path = run.dir / "brief.json"
    edited = json.loads(brief_path.read_text())
    edited["forecast"] = {"metric": "cost_difference", "units": "percent", "low": -20, "high": -10}
    brief_path.write_text(canonical_json(edited) + "\n")
    response = close(world, run)
    assert not response.accepted and response.reason is Refusal.RECORDS_ALTERED and not run.exists("close.json")
    assert advance(world, run, 2).reason is Refusal.RECORDS_ALTERED and world.spawner.argvs == []
    # Restoring the original bytes is the only way back.
    brief_path.write_text(canonical_json(records.jsonable(make_brief(world))) + "\n")
    assert close(world, run).accepted
    assert loaded(run, "close.json")["scientific"]["forecast"] == "inside"


@pytest.mark.parametrize("measurements,forecast,falsifier", [
    ({"cost_difference:percent": "-12", "success_difference:points": "-1"}, "inside", "false"),
    ({"cost_difference:percent": "-2", "success_difference:points": "-9"}, "outside", "true"),
    ({"cost_difference:percent": None, "success_difference:points": None}, "unknown", "unknown"), ({}, "unknown", "unknown")])
def test_close_records_forecast_and_falsifier_from_receipts(world: World, measurements, forecast, falsifier) -> None:
    run, candidate = ready_to_close(world)
    world.research.report_value = {**world.research.report_value, "measurements": measurements}
    assert close(world, run).accepted
    assert loaded(run, "close.json")["scientific"] == {"label": "inconclusive", "forecast": forecast, "falsifier": falsifier,
                                                        "route": "resource"}


def test_a_report_without_measurements_leaves_forecast_and_falsifier_unknown(world: World) -> None:
    """A report without measurements (a run rejected before any trial carries none) leaves both unknown: nothing is read from prose or guessed."""
    run, candidate = ready_to_close(world)
    report = {key: value for key, value in world.research.report_value.items() if key != "measurements"}
    world.research.report_value = report
    assert control.BenchResearch().measurements(report) == {}
    assert close(world, run).accepted
    assert run.current().scientific == Scientific("inconclusive", "unknown", "unknown", "resource")


def test_measurements_are_keyed_by_the_names_research_defines() -> None:
    port = control.BenchResearch()
    assert port.measurements({"measurements": {"cost_difference:percent": "-3.5", "success_difference:points": None}}) == {
        "cost_difference:percent": Decimal("-3.5"), "success_difference:points": None}
    for bad in ({"measurements": []}, {"measurements": {"cost_difference:units": "1"}}, {"measurements": {"made_up": "1"}}):
        with pytest.raises(RecordIntegrityError):
            port.measurements(bad)
    with pytest.raises(Exception):
        port.measurements({"measurements": {"cost_difference:percent": "abc"}})


def test_a_stopped_run_closes_with_unknown_forecast_and_no_label(world: World) -> None:
    run = preflight(world, admitted(world))
    trace = world.root / "rollout.jsonl"
    assert submit_exact(world, run).accepted
    stop(world, run, sequence=2, reason="scope_insufficient")
    response = close(world, run)
    assert response.accepted and response.detail["terminal"] == "stopped"
    record = loaded(run, "close.json")
    assert record["scientific"] == {"label": None, "forecast": "unknown", "falsifier": "unknown", "route": "resource"}
    assert record["operational"]["reason"] == "scope_insufficient" and record["operational"]["phase"] == "diagnosis"
    assert record["rollout"]["bytes"] == trace.stat().st_size and record["diff"] is not None
    assert run.current().scientific == Scientific(None, "unknown", "unknown", "resource")


@pytest.mark.parametrize("after_record", [False, True], ids=["before_commit", "after_commit"])
def test_closure_can_be_replayed_after_interruption_on_either_side_of_the_commit(world: World, monkeypatch, after_record: bool) -> None:
    run, _ = ready_to_close(world)
    append = records.Run.append

    def cut(self, chain, outcome, **kw):
        assert outcome == Outcome.CLOSED
        if after_record:
            append(self, chain, outcome, **kw)
        die()

    with monkeypatch.context() as change:
        change.setattr(records.Run, "append", cut)
        with pytest.raises(Crash):
            close(world, run)
    assert not run.exists("close.json")
    assert run.current().outcome is (Outcome.CLOSED if after_record else Outcome.ACTIVE)
    end = world.now
    world.tick(5)
    assert close(world, run).accepted and close(world, run).replayed
    assert run.current().outcome is Outcome.CLOSED
    assert run.load("close.json")["operational"]["ended_at"] == end
    control.verify_run(run)


@pytest.mark.parametrize("tick", [0, 10])
def test_a_stop_between_close_preparation_and_commit_cannot_publish_an_earlier_result(world: World, monkeypatch, tick: int) -> None:
    run, _ = ready_to_close(world)
    with monkeypatch.context() as change:
        change.setattr(records.Run, "append", lambda *a, **kw: die())
        with pytest.raises(Crash):
            close(world, run)
    world.tick(tick)
    with (world.root / "rollout.jsonl").open("ab") as trace:
        trace.write(b'{"type":"event"}\n')
    assert stop(world, run).accepted
    assert close(world, run).accepted
    assert run.current().outcome is Outcome.CLOSED
    assert run.current().scientific.label is None
    assert run.load("close.json")["terminal"] == "stopped"
    assert run.load("close.json")["rollout"]["bytes"] == (world.root / "rollout.jsonl").stat().st_size
    control.verify_run(run)


def test_an_equal_timestamp_does_not_make_a_completed_close_valid_after_stop(world: World) -> None:
    run, _ = ready_to_close(world)
    run.publish("close.json", control._close_record(run, run.outcomes(), world.binding, world.ports))
    assert stop(world, run).accepted
    assert close(world, run).reason is Refusal.RECORDS_ALTERED
    assert run.current().outcome is Outcome.STOPPED


def test_a_latched_stop_wins_over_a_close_still_doing_replay(world: World, monkeypatch) -> None:
    run, _ = ready_to_close(world)
    report = world.research.report

    def cancel(records_):
        assert stop(world, run, sequence=8).accepted
        return report(records_)

    monkeypatch.setattr(world.research, "report", cancel)
    assert close(world, run).accepted
    assert run.load("close.json")["terminal"] == "stopped"
    assert run.current().scientific.label is None


def test_a_close_published_before_a_crash_is_adopted_not_recomputed(world: World) -> None:
    run, candidate = ready_to_close(world)
    first = control._close_record(run, run.outcomes(), world.binding, world.ports)
    run.publish("close.json", first)
    world.now = NOW + 99
    assert close(world, run).accepted
    assert loaded(run, "close.json")["operational"]["ended_at"] == NOW
    assert run.current().evidence_sha256 == sha256_file(run.dir / "close.json")


def test_a_published_close_that_no_longer_fits_the_chain_is_refused(world: World) -> None:
    run, candidate = ready_to_close(world)
    run.publish("close.json", control._close_record(run, run.outcomes(), world.binding, world.ports))
    world.tick(50)
    stop(world, run)  # a stop settled after the close record was written moves the end of the last phase
    response = close(world, run)
    assert not response.accepted and response.reason is Refusal.RECORDS_ALTERED and run.current().outcome is Outcome.STOPPED


def test_inventory_drift_or_loss_at_close_holds_review_without_a_label(world: World) -> None:
    run, candidate = ready_to_close(world)
    (world.codex_home / "config.toml").write_text('model = "edited-model"\n')
    assert close(world, run).accepted
    record = loaded(run, "close.json")
    assert record["review_hold"] is True and record["scientific"]["label"] is None
    assert record["inventory"] == {"ok": False, "changed": ["codex-config"], "appeared": [], "disappeared": [], "unmatched": []}


@pytest.mark.parametrize("how", ["missing_reader", "refused_reader", "file_appeared", "file_disappeared"])
def test_an_inventory_that_cannot_be_compared_or_has_lost_entries_holds_review(world: World, how: str) -> None:
    run, candidate = ready_to_close(world)
    ports = world.ports
    if how == "missing_reader":
        ports = replace(world.ports, inventory=None)
    elif how == "refused_reader":
        def credential_store(work=None):
            raise InventoryRefused(InventoryReason.UNREADABLE, "codex-config: the path could not be read")
        ports = replace(world.ports, inventory=credential_store)
    elif how == "file_appeared":
        (world.codex_home / "AGENTS.override.md").write_text("new\n")
    else:
        (world.codex_home / "AGENTS.md").unlink()
    assert control.close_run(run.id, binding=world.binding, ports=ports).accepted
    record = loaded(run, "close.json")
    assert record["review_hold"] is True and record["scientific"]["label"] is None and record["inventory"]["ok"] is False
    if how == "file_appeared":
        assert record["inventory"]["appeared"] == ["agents-override-md"]
    if how == "file_disappeared":
        assert record["inventory"]["disappeared"] == ["agents-md"]
    if how == "refused_reader":
        assert record["inventory"]["reason"] == "inventory_unreadable"


def test_an_unchanged_inventory_does_not_hold_review(world: World) -> None:
    run, candidate = ready_to_close(world)
    assert close(world, run).accepted and loaded(run, "close.json")["inventory"]["ok"] is True
    assert loaded(run, "close.json")["review_hold"] is False


def test_a_restarted_supervisor_ends_the_run_as_stopped(world: World) -> None:
    child = live_child()
    try:
        run = preflight(world, admitted(world))
        record_owned(run, "advance", identity_of(child))
        ports = replace(world.ports, end_owned=lambda identity: records.stop_owned(identity, interrupt_seconds=30))
        done = control.reconcile(binding=world.binding, ports=ports, supervisor_restarted=True)
        assert done == [{"run_id": run.id, "outcome": "stopped", "action": "supervisor_restart"}]
        child.wait(timeout=60)
        assert run.current().operational.reason == "supervisor_restart"
        assert run.latch.exists() and world.store().claim_path(1).is_file()
        assert control.reconcile(binding=world.binding, ports=world.ports, supervisor_restarted=True)[0]["action"] == "unchanged"
    finally:
        child.kill()
        child.wait()


def test_a_restarted_supervisor_reconciles_from_records_and_resumes_nothing(world: World) -> None:
    run = preflight(world, admitted(world))
    assert control.reconcile(binding=world.binding, ports=world.ports) == [{"run_id": run.id, "outcome": "active", "action": "unchanged"}]
    assert world.spawner.argvs == []
    # A stop was latched but its outcome never written: finish it.
    records.write_latch(run.latch, records.StopReceipt(run.id, run.claim.request_sha256, 3, "agent_stop"))
    done = control.reconcile(binding=world.binding, ports=world.ports)
    assert done[0] == {"run_id": run.id, "outcome": "stopped", "action": "stop_finished"}
    assert run.current().operational.reason == "agent_stop"
    assert control.status(binding=world.binding, ports=world.ports)["slots_used"] == 1


def test_reconcile_finishes_a_claim_without_an_outcome(world: World) -> None:
    first = in_state(world, "no_outcome")
    assert control.reconcile(binding=world.binding, ports=world.ports) == [
        {"run_id": first.id, "outcome": "stopped", "action": "preparation_interrupted"}]
    assert first.current().operational.reason == "preparation_interrupted"
    assert close(world, first).accepted


def test_reconcile_stops_an_advance_that_died_mid_step(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    run.publish("advance/0002-started.json", {"sequence": 2})
    done = control.reconcile(binding=world.binding, ports=world.ports)
    assert done[0]["action"] == "advance_interrupted" and run.current().operational.reason == "advance_interrupted"


def test_a_controller_that_dies_inside_an_advance_leaves_a_chain_that_stops_as_evaluation(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.research.hooks["advance_argv"] = die
    with pytest.raises(Crash):
        advance(world, run, 2)
    assert run.outcomes().last.operational.phase is usage.Phase.IMPLEMENTATION  # an advance had begun and never ended
    run.publish("advance/0002-started.json", {"sequence": 2})
    world.tick(20)
    control.reconcile(binding=world.binding, ports=world.ports)
    stopped = run.current()
    assert stopped.outcome is Outcome.STOPPED and stopped.operational.phase is usage.Phase.EVALUATION


@pytest.mark.parametrize("state", ["stopped", "closed"])
def test_reconcile_leaves_a_stopped_or_closed_run_unchanged(world: World, state: str) -> None:
    run = in_state(world, state)
    before = len(run.outcomes().records)
    for restarted in (False, True):
        assert control.reconcile(binding=world.binding, ports=world.ports, supervisor_restarted=restarted) == [
            {"run_id": run.id, "outcome": state, "action": "unchanged"}]
    assert len(run.outcomes().records) == before and world.ended == []


def test_reconcile_leaves_a_run_alone_while_its_lock_is_held(world: World) -> None:
    run = preflight(world, admitted(world))
    with run.lock():
        done = control.reconcile(binding=world.binding, ports=world.ports, supervisor_restarted=True)
    assert done == [{"run_id": run.id, "outcome": None, "action": "busy"}]
    assert run.current().outcome is Outcome.ACTIVE and not run.latch.exists()


def replay_json(**changes: object) -> dict[str, object]:
    body = {"envelope_id": "env-a", "state": "accounted", "budget_accounted": True, "usage_known": False, "faults": [],
            "remaining_api_equivalent_usd": "80.5", "next_run_max_api_equivalent_usd": "10",
            "unresolved_reservation_api_equivalent_usd": "0",
            "administrative_settlements": [{"record": "administrative_settlement", "run": "old"}],
            "runs": [{"report": {"research_id": "a" * 64}}, {"report": {"confirmation_id": "b" * 64, "record": "confirmation_report"}}],
            "replayed_at": "2026-10-14T01:02:03.500000+00:00"}
    body.update(changes)
    return body


def test_the_replay_decoder_reads_the_accounting_replays_output() -> None:
    ledger = control.ledger_from_replay(replay_json())
    assert ledger.state == "accounted" and ledger.budget_accounted and not ledger.usage_known
    assert ledger.remaining_usd == Decimal("80.5") and ledger.next_run_max_usd == Decimal("10")
    assert ledger.research_ids == {"a" * 64, "b" * 64} and ledger.faults == ()
    assert ledger.settlements_sha256 == sha256_text(canonical_json(replay_json()["administrative_settlements"]))
    assert abs(ledger.observed_at - 1791939723.5) < 1
    held = control.ledger_from_replay(replay_json(state="held", faults=[{"reason": "research_held"}], remaining_api_equivalent_usd=None,
                                                  next_run_max_api_equivalent_usd=None, administrative_settlements=[]))
    assert held.faults == ("research_held",) and held.remaining_usd is None and held.settlements_sha256 is None
    assert not control.ledger_from_replay(replay_json(budget_accounted="yes")).budget_accounted
    assert not control.ledger_from_replay(replay_json(budget_accounted=1)).budget_accounted
    assert control.ledger_from_replay(replay_json(usage_known=True)).usage_known
    assert not control.ledger_from_replay(replay_json(usage_known="true")).usage_known
    for bad in ({"remaining_api_equivalent_usd": 80.5}, {"replayed_at": "yesterday"}, {"runs": [{}]}):
        with pytest.raises(RecordIntegrityError):
            control.ledger_from_replay(replay_json(**bad))
    with pytest.raises(RecordIntegrityError):
        control.ledger_from_replay([])
    missing = replay_json()
    del missing["usage_known"]
    with pytest.raises(RecordIntegrityError):
        control.ledger_from_replay(missing)


def test_the_command_reader_returns_a_held_ledger_and_refuses_garbage(tmp_path: Path) -> None:
    script = tmp_path / "held.py"
    script.write_text("import json, sys\nprint(json.dumps(" + repr(replay_json(state="held")) + "))\nsys.exit(1)\n")
    assert control.command_envelope([sys.executable, "-I", str(script)], tmp_path)().state == "held"
    garbage = tmp_path / "garbage.py"
    garbage.write_text("print('not json')\n")
    with pytest.raises(records.Refused) as error:
        control.command_envelope([sys.executable, "-I", str(garbage)], tmp_path)()
    assert error.value.reason is Refusal.ACCOUNTING_UNRESOLVED
    with pytest.raises(records.Refused):
        control.command_envelope([str(tmp_path / "missing")], tmp_path)()


def test_the_command_reader_runs_the_replay_with_an_allowlisted_environment(tmp_path: Path, monkeypatch) -> None:
    for name, value in (("ANTHROPIC_API_KEY", "sentinel-key"), ("MD_USAGE_LOG", "sentinel-log"), ("SOME_UNLISTED_NAME", "x")):
        monkeypatch.setenv(name, value)
    script = tmp_path / "env.py"
    script.write_text("import json, os, pathlib, sys\npathlib.Path(sys.argv[1]).write_text(json.dumps(sorted(os.environ)))\n"
                      "print(json.dumps(" + repr(replay_json()) + "))\n")
    seen = tmp_path / "seen.json"
    assert control.command_envelope([sys.executable, "-I", str(script), str(seen)], tmp_path)().state == "accounted"
    names = set(json.loads(seen.read_text()))
    assert names <= set(control.CHILD_ENVIRONMENT) | {"CARGO_BUILD_JOBS", "__CF_USER_TEXT_ENCODING", "LC_CTYPE"}
    assert not {"ANTHROPIC_API_KEY", "MD_USAGE_LOG", "SOME_UNLISTED_NAME"} & names


def test_the_command_reader_is_bounded_in_time_and_output_and_reaps_what_it_started(tmp_path: Path, monkeypatch) -> None:
    flood = tmp_path / "flood.py"
    flood.write_text(f"import json, sys\nprint(json.dumps({replay_json()!r}))\nsys.stdout.write(' ' * 5000)\n")  # a ledger, then a flood
    assert control.command_envelope([sys.executable, "-I", str(flood)], tmp_path)().state == "accounted"
    monkeypatch.setattr(control, "ENVELOPE_OUTPUT_LIMIT_BYTES", 1000)
    with pytest.raises(records.Refused) as error:
        control.command_envelope([sys.executable, "-I", str(flood)], tmp_path)()
    assert error.value.reason is Refusal.ACCOUNTING_UNRESOLVED
    pidfile = tmp_path / "pid"
    slow = tmp_path / "slow.py"
    slow.write_text(f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(120)\n")
    monkeypatch.setattr(control, "ENVELOPE_TIMEOUT_SECONDS", 2)
    started = time.monotonic()
    with pytest.raises(records.Refused) as error:
        control.command_envelope([sys.executable, "-I", str(slow)], tmp_path)()
    assert error.value.reason is Refusal.ACCOUNTING_UNRESOLVED and time.monotonic() - started < 60
    assert dead(int(pidfile.read_text())) and process_state(int(pidfile.read_text())) is None  # the replay did not outlive its deadline


def test_the_default_ports_read_the_inventory_of_the_executable_that_is_qualified(world: World) -> None:
    ports = control.default_ports(world.binding)
    assert ports.quota is None and ports.research.__class__ is control.BenchResearch and ports.end_owned is records.stop_owned
    configuration = ports.inventory()
    labels = {fact.label: fact for fact in configuration.facts}
    assert labels["codex-executable"].kind.value == "executable" and labels["codex-executable"].digest == sha256_file(world.binding.codex)
    assert labels["codex-config"].present and not labels["agents-override-md"].present
    brief = make_brief(world)
    result = control.admit(make_request(world, brief), brief, binding=world.binding,
                           ports=replace(ports, research=world.research, envelope=lambda: world.ledger, clock=lambda: world.now))
    assert result.reason == "quota_unavailable" and result.detail == ("no_observation",)  # no quota read is made without authority


def test_the_default_research_port_decodes_through_the_bench_constructors(world: World) -> None:
    port = control.BenchResearch()
    with pytest.raises(Exception):
        port.decode({"unexpected": 1}, {"also": 2})
    records_ = control.RunRecords(research_id=hexed("r"), grant_id=hexed("g"), route="resource", output_root=Path("/runs/x"),
                                  product_root=world.repo, baseline=world.incumbent, controller_source_commit=world.incumbent,
                                  corpus_commit=world.incumbent, max_usd=Decimal(10), max_attempts=100, expected={}, live=False, spec=None, grant=None)
    argv = port.advance_argv(records_, interpreter="/usr/bin/python3", grant=Path("/g.json"), goal_reading=Path("/r.json"))
    assert argv[:2] == ["/usr/bin/python3", "-I"] and argv[3] == "advance" and argv[-2:] == ["--stop-after", "1"]
    assert argv[argv.index("--grant") + 1] == "/g.json" and argv[argv.index("--goal-reading") + 1] == "/r.json"


def test_the_run_agent_profile_is_built_by_the_containment_module(world: World) -> None:
    brief = make_brief(world)
    work = world.work / "profile"
    export, scratch, view, manifest, config = control.build_run_agent(world.binding, brief, world.incumbent, work,
                                                                     profile=containment.PROFILE_NAME)
    assert manifest == containment.verify_export(export) and "src/protocol.rs" in manifest and ".git" not in str(list(manifest))
    assert f'"{export}" = "write"' in config and f'"{scratch}" = "write"' in config and f'"{view}" = "read"' in config
    assert 'approval_policy = "never"' in config and "CARGO_BUILD_JOBS" in config and "enabled = false" in config
    assert (view / "brief.json").read_bytes() == records.json_bytes(brief)
    assert not any(part in config for part in ("bench/expected", str(world.repo)))
    with pytest.raises(Exception):
        control.build_run_agent(world.binding, brief, world.incumbent, work, profile=containment.PROFILE_NAME)  # a fresh directory only


def test_the_run_agent_directories_are_private_whatever_the_umask(world: World) -> None:
    previous = os.umask(0)
    try:
        control.build_run_agent(world.binding, make_brief(world), world.incumbent, world.root / "fresh/deep/work",
                                profile=containment.PROFILE_NAME)
    finally:
        os.umask(previous)
    for name in ("fresh", "fresh/deep", "fresh/deep/work", "fresh/deep/work/scratch", "fresh/deep/work/view", "fresh/deep/work/export"):
        assert stat.S_IMODE((world.root / name).stat().st_mode) == 0o700, name


@needs_codex
def test_the_built_profile_qualifies_with_the_installed_codex(world: World) -> None:
    work = world.work / "real"
    export, scratch, view, manifest, config = control.build_run_agent(world.binding, make_brief(world), world.incumbent, work,
                                                                     profile=containment.PROFILE_NAME)
    observed = containment.qualify_run_agent_config(config, export=export, scratch=scratch,
                                                    protected_probe=world.binding.qualification_probe, codex=shutil.which("codex"))
    assert all(observed.values())


def test_the_command_line_reports_bounded_json_and_exit_codes(world: World, tmp_path: Path, capsys) -> None:
    binding = tmp_path / "binding.json"
    binding.write_text(canonical_json(records.jsonable(world.binding)))

    def factory(loaded_binding):
        return world.ports

    assert control.main(["status", "--binding", str(binding)], ports_factory=factory) == 0
    assert json.loads(capsys.readouterr().out) == {"runs": [], "slots": 10, "slots_used": 0, "study_id": "study-a"}

    def busy(loaded_binding):
        raise records.Refused(Refusal.RUN_BUSY, ["held"])

    assert control.main(["status", "--binding", str(binding)], ports_factory=busy) == 1
    assert json.loads(capsys.readouterr().out) == {"detail": ["held"], "refused": "run_busy"}
    brief, request = make_brief(world), make_request(world, make_brief(world))
    (tmp_path / "request.json").write_text(canonical_json(records.jsonable(request)))
    (tmp_path / "brief.json").write_text(canonical_json(records.jsonable(brief)))
    no_quota = replace(world.ports, quota=None)
    assert control.main(["admit", "--binding", str(binding), "--request", str(tmp_path / "request.json"),
                         "--brief", str(tmp_path / "brief.json")], ports_factory=lambda loaded: no_quota) == 1  # refused is not success
    assert json.loads(capsys.readouterr().out)["outcome"] == "refused_before_start"
    assert control.main(["admit", "--binding", str(binding), "--request", str(tmp_path / "request.json"),
                         "--brief", str(tmp_path / "brief.json")], ports_factory=factory) == 0
    admission = json.loads(capsys.readouterr().out)
    assert admission["outcome"] == "awaiting_goal" and admission["objective"]
    run = world.store().run(world.store().claims()[0])
    (tmp_path / "goal.json").write_text(canonical_json(reading(run)))
    (tmp_path / "trace.jsonl").write_text('{"line": 1}\n')
    assert control.main(["preflight-start", "--binding", str(binding), "--run", admission["run_id"],
                         "--goal-reading", str(tmp_path / "goal.json"), "--trace", str(tmp_path / "trace.jsonl")],
                        ports_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "awaiting_preflight"
    assert control.main(["preflight-finish", "--binding", str(binding), "--run", admission["run_id"],
                         "--goal-reading", str(tmp_path / "goal.json")], ports_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "active"
    (tmp_path / "bad.json").write_text("{not json")
    assert control.main(["request", "--binding", str(binding), "--from", str(tmp_path / "bad.json")], ports_factory=factory) == 2
    assert json.loads(capsys.readouterr().out)["invalid"] is True
    assert control.main(["stop", "--binding", str(binding), "--run", admission["run_id"], "--reason", "agent_stop", "--sequence", "1"],
                        ports_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "stopped"
    assert control.main(["stop", "--binding", str(binding), "--run", hexed("none"), "--reason", "agent_stop"], ports_factory=factory) == 1
    capsys.readouterr()
    assert control.main(["close", "--binding", str(binding), "--run", admission["run_id"]], ports_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)["detail"]["terminal"] == "stopped"
    assert control.main(["reconcile", "--binding", str(binding)], ports_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)["runs"][0]["outcome"] == "closed"
    assert control.main(["reconcile", "--binding", str(binding), "--supervisor-restarted"], ports_factory=factory) == 0


def test_the_command_line_stop_takes_only_the_reasons_an_agent_may_give(world: World, tmp_path: Path, capsys) -> None:
    binding = tmp_path / "binding.json"
    binding.write_text(canonical_json(records.jsonable(world.binding)))

    def factory(loaded_binding):
        return world.ports

    run = admitted(world)
    for reason in ("supervisor_restart", "identity_changed", "preparation_failed", "receipt_invalid", "hold:canary_failed",
                   "manager_restart"):
        with pytest.raises(SystemExit):
            control.main(["stop", "--binding", str(binding), "--run", run.id, "--reason", reason], ports_factory=factory)
    capsys.readouterr()
    assert not run.latch.exists()
    for arguments in (["--reason", "agent_stop"], ["--run", run.id, "--request", run.claim.request_sha256, "--reason", "agent_stop"]):
        assert control.main(["stop", "--binding", str(binding), *arguments], ports_factory=factory) == 2
        assert json.loads(capsys.readouterr().out)["invalid"] is True
    assert not run.latch.exists()
    assert control.main(["stop", "--binding", str(binding), "--request", run.claim.request_sha256, "--reason", "agent_stop"],
                        ports_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "stopped"


def test_the_command_table_is_the_only_list_of_commands() -> None:
    assert set(control.COMMANDS) == {"admit", "preflight-start", "preflight-finish", "request", "stop", "close", "reconcile", "status"}
    with pytest.raises(SystemExit):
        control.main(["nonsense", "--binding", "/x"])
    with pytest.raises(SystemExit):
        control.main(["reconcile", "--binding", "/x", "--manager-restarted"])  # the old word is gone


def test_the_stop_path_works_when_the_launch_controller_cannot_be_loaded(world: World) -> None:
    """The supervisor's stop needs only ``records.py``: here neither the harness nor the research controller can be imported."""
    run = preflight(world, admitted(world))
    code = ("import sys\nsys.modules['bench.harness'] = None\nsys.modules['bench.research'] = None\n"
            f"sys.path.insert(0, {str(REPO)!r})\nsys.path.insert(0, {str(REPO / 'loops/research-supervisor')!r})\n"
            "import records\nsys.exit(records.main(sys.argv[1:]))\n")
    done = subprocess.run([sys.executable, "-I", "-c", code, "stop", "--state-root", str(world.state), "--run", run.id,
                           "--reason", "agent_stop"], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0 and json.loads(done.stdout)["outcome"] == "stopped", done
    assert run.latch.exists() and run.current().outcome is Outcome.STOPPED
    broken = subprocess.run([sys.executable, "-I", "-c", code.replace("import records", "import control")], capture_output=True,
                            text=True, timeout=300)
    assert broken.returncode != 0  # the controller itself cannot be loaded in that state


def test_the_rules_each_owner_keeps_are_not_copied_here() -> None:
    for name in ("QuotaVerdict", "InventoryDigest", "ResearchPort", "decode_outcome", "METRIC_UNITS",
                 "end_identity", "INTERRUPT_GRACE_SECONDS", "SECRET_ENVIRONMENT", "MAX_TEXT_BYTES", "MAX_MATCH_IDENTIFIERS",
                 "load_scan_corpus_from_work_tree"):
        assert not hasattr(control, name), name
    assert not hasattr(records, "_UNAVAILABLE") and control.UNAVAILABLE is records.UNAVAILABLE
    assert subprocess.SubprocessError in records.UNAVAILABLE and ContainmentError in records.UNAVAILABLE


def test_a_controller_commit_that_does_not_hold_the_running_sources_spends_no_slot(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.research.source_fault = "controller_source_files_differ"
    result = refused(world, request, brief, Refusal.CONTROLLER_SOURCE_MISMATCH, detail="controller_source_files_differ")
    assert result.reason == "controller_source_mismatch"
    assert world.research.calls == ["check"]  # nothing was fetched, qualified or written
    assert world.qualified == [] and not world.store().claim_path(1).exists()
    world.research.source_fault = None
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL  # the slot the refusal left free
    assert world.store().claim_path(1).is_file()


def test_a_failed_dependency_fetch_spends_no_slot_and_no_export(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.research.prefetch_fault = True
    refused(world, request, brief, Refusal.CHECK_UNAVAILABLE)
    assert world.research.calls == ["check", "prefetch"] and world.qualified == []
    world.research.prefetch_fault = False
    world.research.calls.clear()
    assert admit(world, brief)[0].outcome is Outcome.AWAITING_GOAL and world.research.calls == ADMISSION


def test_the_checks_and_the_fetch_come_before_the_ownership_accounting_and_quota_reads(world: World) -> None:
    brief = make_brief(world)
    request = make_request(world, brief)
    world.research.source_fault = "controller_source_commit_unavailable"
    reads = []
    ports = replace(world.ports, envelope=lambda: reads.append("envelope") or world.ledger,
                    quota=lambda route: reads.append("quota") or world.observation)
    refused(world, request, brief, Refusal.CONTROLLER_SOURCE_MISMATCH, ports=ports)
    assert reads == []  # the quota observation is read only once nothing else can refuse


def test_admission_pins_the_controller_commit_so_a_replay_can_always_reach_it(world: World) -> None:
    run = admitted(world)
    pinned = git("rev-parse", "refs/mdtools-research/study-a/slot-01-controller", cwd=world.repo).strip()
    assert pinned == world.incumbent == run.claim.incumbent
    assert candidate_refs(world) == []  # and it is not mistaken for an imported candidate
    again, _, _ = admit(world)
    assert again.replayed and git("rev-parse", "refs/mdtools-research/study-a/slot-01-controller", cwd=world.repo).strip() == pinned


def test_a_reference_that_names_another_commit_stops_the_run_it_would_have_pinned(world: World) -> None:
    tree = git("rev-parse", "HEAD^{tree}", cwd=world.repo).strip()
    other = git("commit-tree", tree, "-m", "another controller commit", cwd=world.repo).strip()
    git("update-ref", "refs/mdtools-research/study-a/slot-01-controller", other, cwd=world.repo)
    result, _, _ = admit(world)
    assert result.outcome is Outcome.STOPPED and result.reason == "preparation_failed"  # the slot was spent, so the run ends
    assert "initialize" not in world.research.calls
    assert git("rev-parse", "refs/mdtools-research/study-a/slot-01-controller", cwd=world.repo).strip() == other  # never moved


def test_the_route_of_the_definition_must_be_the_route_of_the_request_and_the_brief(world: World) -> None:
    brief = make_brief(world)
    elsewhere = fake_spec(world, hexed("a research"), world.runs / "run-a", route="correctness")
    refused(world, make_request(world, brief, spec=elsewhere), brief, Refusal.BINDING_MISMATCH, detail="spec_route")
    wrong_brief = replace(brief, route="correctness", text_only=None, allowed_files=("src/protocol.rs",))
    refused(world, make_request(world, wrong_brief, route="resource"), wrong_brief, Refusal.BINDING_MISMATCH)
    assert world.research.calls == []  # a route that disagrees is found before the research port is asked anything


def test_a_changed_grant_stops_the_active_run_before_registration(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    altered = {**run.load("grant.json"), "max_usd": "11"}
    (run.dir / "grant.json").write_bytes(records.json_bytes(altered))
    response = advance(world, run, 2)
    assert response.reason is Refusal.IDENTITY_CHANGED and "grant.json" in response.detail["detail"]
    assert not world.spawner.argvs and run.current().outcome is Outcome.STOPPED
    assert "register" not in world.research.calls


def test_the_route_is_one_of_the_frozen_identities_and_a_changed_one_stops_the_run(world: World) -> None:
    run = preflight(world, admitted(world))
    assert loaded(run, "identities.json")["route"] == "resource"
    assert submit_exact(world, run).accepted
    spec = loaded(run, "spec.json")
    (run.dir / "spec.json").write_text(json.dumps({**spec, "route": "correctness"}))
    response = advance(world, run, 2)
    assert response.reason is Refusal.IDENTITY_CHANGED and "route" in response.detail["detail"]
    assert world.spawner.argvs == [] and run.current().outcome is Outcome.STOPPED


def test_a_close_refuses_a_report_scored_for_another_route(world: World) -> None:
    run, candidate = ready_to_close(world)
    report = world.research.report_value
    world.research.report_value = {**report, "assessment": {"route": "correctness", "verdict": "inconclusive"}}
    held = close(world, run)
    assert held.reason is Refusal.CLOSE_INCOMPLETE and "route" in held.detail["detail"] and not run.exists("close.json")
    world.research.report_value = {**report, "assessment": {"route": "resource", "verdict": "inconclusive"}}
    assert close(world, run).accepted
    assert run.current().scientific.route == "resource" and run.current().scientific.label == "inconclusive"


def test_a_stopped_run_records_the_route_and_no_label(world: World) -> None:
    run = preflight(world, admitted(world))
    stop(world, run, reason="scope_insufficient")
    assert close(world, run).accepted
    assert run.current().scientific == Scientific(None, "unknown", "unknown", "resource")


def test_a_run_that_registers_and_finishes_in_one_advance_shows_both_receipts_once(world: World) -> None:
    run, candidate = ready_to_close(world, open_brief(world))
    assert send(world, run, 1, "submit", files_payload({"src/protocol.rs": b"x\n", "src/cli/read.rs": b"pub fn read() {}\n// e\n"})).accepted
    world.spawner.prints("finished")
    shown = advance(world, run, 2)
    assert shown.accepted and set(shown.detail) >= {"registration", "terminal", "finished"} and shown.detail["finished"] is True
    assert shown.detail["registration"]["created"] is True
    again = advance(world, run, 2)  # the same request: answered, not repeated
    assert again.replayed and "registration" not in again.detail and "terminal" not in again.detail
    assert again.detail["finished"] is True and len(world.spawner.argvs) == 1
    later = advance(world, run, 3)  # a new request after the registration: no registration receipt, a terminal one
    assert later.accepted and "registration" not in later.detail and "terminal" in later.detail


def test_a_registration_that_was_not_new_shows_created_false(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    world.research.registered = True  # research already held the iteration
    assert advance(world, run, 2).detail["registration"]["created"] is False


# --- The run session's launch: built and checked before the claim, and the inventory it freezes ----------------------------------


def test_admission_builds_and_checks_the_launch_between_the_export_and_the_claim(world: World) -> None:
    seen: list[tuple[str, bool, bool, bool]] = []
    real = world.ports.prepare_launch
    claim = lambda: world.store().claim_path(1).exists()

    def watching(work, config, export):
        seen.append(("prepare", export.is_dir(), claim(), (work / "launch.json").exists()))
        plan = real(work, config, export)
        seen.append(("prepared", export.is_dir(), claim(), (work / "launch.json").exists()))
        return plan

    def qualify(config, *, export, scratch, protected_probe, codex, home=None, overrides=()):
        seen.append(("qualify", export.is_dir(), claim(), (control.work_directory(world.binding, request.identity) / "launch.json").exists()))
        return {"export_writable": True}

    ports = replace(world.ports, prepare_launch=watching, qualify=qualify)
    request = make_request(world, make_brief(world))
    result = control.admit(request, make_brief(world), binding=world.binding, ports=ports)
    assert result.outcome == ACCEPTED
    assert seen == [("prepare", True, False, False), ("prepared", True, False, True), ("qualify", True, False, True)]


def test_the_claim_freezes_the_inventory_of_the_launch_and_records_its_digests(world: World) -> None:
    run = admitted(world)
    stored = loaded(run, "inventory.json")
    labels = {entry["label"]: entry for entry in stored["entries"]}
    assert {"launch-effective", "launch-plan", "user-rules", "system-rules", "export-project-config",
            "managed-requirements", "codex-executable", "codex-config", "agents-md"} <= set(labels)
    assert not {"memories", "skills", "user-skills", "admin-skills"} & set(labels)  # none of these is an input of a session whose catalog is hidden and whose inputs name no skill
    assert labels["launch-effective"]["kind"] == "value" and labels["user-rules"]["kind"] == "rules"
    assert loaded(run, "identities.json")["inventory"] == stored["digest"] == control.stored_inventory(run).digest
    work = control.work_directory(world.binding, run.claim.request_sha256)
    plan = launch.load_plan(work)
    evidence = json.loads(world.store().evidence_path(run.claim.evidence_sha256).read_text())
    assert evidence["launch_sha256"] == plan.digest and evidence["effective_sha256"] == labels["launch-effective"]["digest"]
    assert evidence["inventory_sha256"] == stored["digest"] and "derived" not in json.dumps(evidence)


def test_the_permission_profile_of_a_run_is_named_by_its_request_and_its_paths_by_the_request_directory(world: World) -> None:
    first = admitted(world, label="a")
    plan = launch.load_plan(control.work_directory(world.binding, first.claim.request_sha256))
    assert plan.profile == containment.run_profile_name(first.claim.request_sha256)
    assert f'default_permissions = "{plan.profile}"' in (control.work_directory(world.binding, first.claim.request_sha256) / "config.toml").read_text()
    world.research.fingerprints = dict(world.research.fingerprints)
    stop(world, first)
    assert close(world, first).accepted
    world.ledger = make_ledger(first.claim.research_id)
    second = admitted(world, second_brief(world), label="b", slot=2)
    other = launch.load_plan(control.work_directory(world.binding, second.claim.request_sha256))
    assert other.profile != plan.profile and other.export != plan.export


def test_a_launch_that_is_refused_spends_no_slot_and_leaves_no_export_behind(world: World) -> None:
    world.machine.managed_config.parent.mkdir(parents=True)
    world.machine.managed_config.write_text('approval_policy = "on-request"\n')
    brief = make_brief(world)
    result = refused(world, make_request(world, brief), brief, Refusal.SANDBOX_UNQUALIFIED, detail="launch_managed_override")
    assert "approval_policy" in result.detail and world.research.calls == ["check", "prefetch"]
    world.machine.managed_config.unlink()
    assert admit(world, brief)[0].outcome == ACCEPTED


def test_policy_the_launch_does_not_evaluate_refuses_admission(world: World) -> None:
    world.machine.requirements.parent.mkdir(parents=True)
    world.machine.requirements.write_text("")
    brief = make_brief(world)
    refused(world, make_request(world, brief), brief, Refusal.SANDBOX_UNQUALIFIED, detail="launch_requirements_present")


def test_a_configuration_that_cannot_be_parsed_refuses_admission_as_an_unreadable_inventory(world: World) -> None:
    (world.codex_home / "config.toml").write_text('model = "model-x"\n')
    world.machine.managed_config.parent.mkdir(parents=True)
    world.machine.managed_config.write_text("not [valid")
    brief = make_brief(world)
    refused(world, make_request(world, brief), brief, Refusal.INVENTORY_UNAVAILABLE, detail="inventory_unparseable")


def test_admission_without_a_launch_port_refuses_before_it_builds_anything(world: World) -> None:
    brief = make_brief(world)
    refused(world, make_request(world, brief), brief, Refusal.INVENTORY_UNAVAILABLE, detail="launch_unavailable",
            ports=replace(world.ports, prepare_launch=None))
    assert world.qualified == []


@pytest.mark.parametrize("what, reason, detail", [("head", Refusal.SOURCE_MISMATCH, "tracked_changes"),
                                                   ("pin", Refusal.IDENTITY_CHANGED, "file.watcher")])
def test_the_checkout_and_pins_are_looked_at_again_after_the_launch_is_built(world: World, what: str, reason: Refusal, detail: str) -> None:
    real = world.ports.prepare_launch

    def moving(work, config, export):
        plan = real(work, config, export)
        if what == "head":
            (world.repo / "src" / "protocol.rs").write_text("changed while the launch was built\n")
        else:
            world.watcher.write_text("changed while the launch was built\n")
        return plan

    brief = make_brief(world)
    refused(world, make_request(world, brief), brief, reason, detail=detail, ports=replace(world.ports, prepare_launch=moving))


def test_the_early_checks_still_refuse_before_any_export_is_built(world: World) -> None:
    (world.repo / "src" / "protocol.rs").write_text("changed before admission\n")
    brief = make_brief(world)
    refused(world, make_request(world, brief), brief, Refusal.SOURCE_MISMATCH, detail="tracked_changes")
    assert world.qualified == []


RESTRICT = 'prefix_rule(pattern=["cargo"], decision="forbidden")\n'


def test_unrelated_churn_in_the_codex_home_does_not_stop_an_advance(world: World) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    (world.codex_home / "memories").mkdir()
    (world.codex_home / "memories" / "unused.md").write_text("a memory the run does not use\n")
    (world.codex_home / "skills" / "unused").mkdir(parents=True)  # the catalog is hidden and no input names a skill, so none is an input
    (world.codex_home / "skills" / "unused" / "SKILL.md").write_text("a skill the run cannot see\n")
    (world.codex_home / "config.toml").write_text(
        (world.codex_home / "config.toml").read_text() + '\n[projects."/another/project"]\ntrust_level = "trusted"\n'
        '\n[mcp_servers.unused]\ncommand = "x"\nenabled = false\n')
    response = advance(world, run, 2)
    assert response.accepted and response.reason is None


@pytest.mark.parametrize("edit, detail", [
    (lambda w: (w.codex_home / "AGENTS.md").write_text("changed instructions\n"), "inventory:agents-md"),
    (lambda w: ((w.codex_home / "rules").mkdir(), (w.codex_home / "rules" / "default.rules").write_text(RESTRICT)), "inventory:user-rules"),
    (lambda w: (w.codex_home / "config.toml").write_text('model = "model-x"\n[mcp_servers.fresh]\ncommand = "x"\n'), "inventory:launch-effective"),
    (lambda w: ((w.machine.system_config.parent / "rules").mkdir(parents=True), (w.machine.system_config.parent / "rules" / "x.rules").write_text(RESTRICT)),
     "inventory:system-rules"),
])
def test_drift_in_what_the_session_consumes_stops_the_next_advance_and_names_the_entry(world: World, edit, detail: str) -> None:
    run = preflight(world, admitted(world))
    assert submit_exact(world, run).accepted
    edit(world)
    response = advance(world, run, 2)
    assert response.reason is Refusal.IDENTITY_CHANGED and detail in response.detail["detail"] and world.spawner.argvs == []


@pytest.mark.parametrize("edit, clean, changed", [
    (lambda w: ((w.codex_home / "memories").mkdir(), (w.codex_home / "memories" / "unused.md").write_text("unused\n")), True, []),
    (lambda w: ((w.codex_home / "skills" / "s").mkdir(parents=True), (w.codex_home / "skills" / "s" / "SKILL.md").write_text("added\n")), True, []),
    (lambda w: ((w.codex_home / "rules").mkdir(), (w.codex_home / "rules" / "default.rules").write_text(RESTRICT)), False, ["user-rules"]),
])
def test_close_reports_unrelated_churn_as_clean_and_a_changed_rule_as_a_hold(world: World, edit, clean: bool, changed: list[str]) -> None:
    run, candidate = ready_to_close(world)
    edit(world)
    assert close(world, run).accepted
    record = loaded(run, "close.json")
    assert record["inventory"]["ok"] is clean and record["review_hold"] is (not clean)
    assert sorted(record["inventory"]["changed"] + record["inventory"]["appeared"]) == changed


def test_the_default_ports_prepare_and_read_the_launch_of_the_binding(world: World) -> None:
    ports = control.default_ports(world.binding)
    assert ports.prepare_launch is not None and ports.inventory is not None
    assert [fact.label for fact in ports.inventory().facts if fact.kind.value == "value"] == []  # the base read has no launch fact
