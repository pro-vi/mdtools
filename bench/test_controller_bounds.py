"""Offline expiry proof for controller metadata and process ownership."""
from pathlib import Path
import json
import ctypes
import errno
import fcntl
import math
import os
import subprocess
import signal
import sys
import time
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Optional

import pytest

from bench import claude_shell, command_policy, harness, process_lifecycle, research
from bench import research_replay
from bench.test_research import candidate, research_case
from bench.test_research_failures import register


@pytest.mark.parametrize("module,name,seconds", [
    (command_policy, "METADATA_TIMEOUT_SECONDS", 1800),
    (harness, "PUBLIC_TASK_TIMEOUT_SECONDS", 1800),
    (claude_shell, "REGISTRY_LOCK_TIMEOUT_SECONDS", 1800),
    (claude_shell, "PROCESS_ENUMERATION_TIMEOUT_SECONDS", 1800),
    (process_lifecycle, "METADATA_TIMEOUT_SECONDS", 1800),
    (process_lifecycle, "PROCESS_REAP_TIMEOUT_SECONDS", 300),
    (harness, "PIPE_DRAIN_TIMEOUT_SECONDS", 300),
    (research, "CONTROLLER_STEP_TIMEOUT_SECONDS", 172800),
])
def test_controller_waits_are_finite(module, name: str, seconds: int) -> None:
    value = getattr(module, name)
    assert type(value) is int and math.isfinite(value) and value == seconds > 0


def test_capture_returns_exact_streams_and_reaps() -> None:
    result = process_lifecycle.capture_command([sys.executable, "-I", "-c",
        "import sys; print('out'); print('err', file=sys.stderr); raise SystemExit(7)"],
        timeout_seconds=30, env={"PATH": "/usr/bin:/bin"})
    assert (result.returncode, result.stdout, result.stderr) == (7, b"out\n", b"err\n")


@pytest.mark.parametrize("capture", ["command", "agent"])
@pytest.mark.parametrize("stall", ["none", "write", "read"])
def test_capture_retries_a_temporarily_full_pipe_without_losing_bytes(monkeypatch, capture: str, stall: str) -> None:
    data = bytes(range(256)) * 512
    argv = [sys.executable, "-I", "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
    write, read = os.write, os.read
    stalled = []

    def write_some(fd, content):
        if stall == "write" and not stalled and content.startswith(data[:256]):
            stalled.append("write")
            raise BlockingIOError(errno.EAGAIN, "try again")
        return write(fd, content)

    def read_some(fd, amount):
        if stall == "read" and not stalled and amount == 65536:
            stalled.append("read")
            raise BlockingIOError(errno.EAGAIN, "try again")
        return read(fd, amount)

    monkeypatch.setattr(os, "write", write_some)
    monkeypatch.setattr(os, "read", read_some)
    if capture == "command":
        result = process_lifecycle.capture_command(argv, timeout_seconds=30, env=None, input=data)
        assert result.returncode == 0
    else:
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        result = harness.capture_process(child, prompt=data, timeout_seconds=30)
        assert result.exit_code == 0 and child.returncode == 0
    assert stalled == ([] if stall == "none" else [stall])
    assert result.stdout == data and result.stderr == b""


@pytest.mark.parametrize("capture", ["command", "agent"])
def test_a_child_ignoring_input_is_still_stopped_on_deadline(capture: str) -> None:
    data = b"x" * (2 * 1024 * 1024)
    argv = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
    if capture == "command":
        with pytest.raises(process_lifecycle.ProcessDeadline):
            process_lifecycle.capture_command(argv, timeout_seconds=0.5, env=None, input=data)
    else:
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        result = harness.capture_process(child, prompt=data, timeout_seconds=0.5)
        assert result.execution.kind == "timed_out" and child.returncode is not None


def test_capture_timeout_has_safe_timings_and_no_context_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    original = subprocess.Popen
    children = []
    def spawn(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(process_lifecycle.subprocess, "Popen", spawn)
    with pytest.raises(process_lifecycle.ProcessDeadline) as caught:
        process_lifecycle.capture_command([sys.executable, "-I", "-c",
            "import time; print('private-payload', flush=True); time.sleep(60)"],
            timeout_seconds=3, env={"PATH": "/usr/bin:/bin"})
    assert len(children) == 1 and children[0].poll() is not None
    assert all(pipe.closed for pipe in (children[0].stdout, children[0].stderr))
    error = caught.value
    assert error.phase == "capture" and "private-payload" not in str(error)
    timings = error.timings.snapshot()
    assert set(timings) == {"spawn_seconds", "first_byte_seconds", "drain_seconds", "cleanup_seconds"}
    assert timings["drain_seconds"] is None, "the root was still running at expiry"
    assert all(timings[key] is not None and timings[key] >= 0
               for key in ("spawn_seconds", "first_byte_seconds", "cleanup_seconds"))


def test_reap_expiry_cannot_fall_into_an_unbounded_context_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    waits = []
    def wait(*, timeout=None):
        assert timeout == 300, "reap must remain explicitly bounded"
        waits.append(timeout)
        raise subprocess.TimeoutExpired([], timeout)
    pipes = [SimpleNamespace(closed=False) for _ in range(3)]
    for pipe in pipes:
        pipe.close = lambda pipe=pipe: setattr(pipe, "closed", True)
    child = SimpleNamespace(wait=wait, stdin=pipes[0], stdout=pipes[1], stderr=pipes[2])
    monkeypatch.setattr(process_lifecycle, "stop_group", lambda process: None)
    with pytest.raises(process_lifecycle.ProcessDeadline, match="process_reap_timeout"):
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())
    assert waits == [300] and all(pipe.closed for pipe in pipes)


@pytest.mark.parametrize("operation", ["resolve", "archive", "cargo", "rustc"])
def test_producer_metadata_expiry_refuses_pin(research_case: dict, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    original = command_policy.capture_command
    seen = []
    def checked(argv, **kwargs):
        selected = (operation == "resolve" and argv[:2] == ["git", "rev-parse"] or
                    operation == "archive" and argv[:2] == ["git", "archive"] or
                    operation == "cargo" and argv[1:] == ["--version"] or
                    operation == "rustc" and argv[1:] == ["-vV"])
        if selected:
            seen.append(kwargs.get("timeout_seconds"))
            assert kwargs.get("timeout_seconds") == 1800
            raise subprocess.TimeoutExpired([], kwargs["timeout_seconds"])
        return original(argv, **kwargs)
    monkeypatch.setattr(command_policy, "capture_command", checked)
    output = tmp_path / "expired"
    with pytest.raises(subprocess.TimeoutExpired):
        command_policy.build_pinned_condition(research_case["source"], command_policy.CliCondition.BASELINE,
            output, cargo=Path(research_case["spec"].cargo),
            producer_commits=research_case["spec"].config.producer_commits)
    assert seen == [1800] and not (output / "pin.json").exists()


def test_public_projection_timeout_returns_no_task(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    def expired(argv, **kwargs):
        calls.append(kwargs.get("timeout_seconds"))
        assert kwargs.get("timeout_seconds") == 1800
        raise subprocess.TimeoutExpired([], kwargs["timeout_seconds"])
    monkeypatch.setattr(harness, "capture_command", expired)
    with pytest.raises(subprocess.TimeoutExpired):
        harness.public_task("T1")
    assert calls == [1800]


def test_registry_lock_expiry_does_not_grant_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    modes = []
    def locked(handle, mode):
        modes.append(mode)
        raise BlockingIOError()
    clock = iter((0, 1801))
    monkeypatch.setattr(claude_shell.fcntl, "flock", locked)
    monkeypatch.setattr(claude_shell, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(claude_shell.ContainmentError, match="registry lock timeout"):
        claude_shell.acquire_registry_lock(object())
    assert modes == [claude_shell.fcntl.LOCK_EX | claude_shell.fcntl.LOCK_NB]


def test_enumeration_timeout_is_not_an_empty_process_list(monkeypatch: pytest.MonkeyPatch) -> None:
    assert str(os.getpid()).encode() in claude_shell._process_ids().split()
    children = []
    spawn = subprocess.Popen
    def stall(argv, **kwargs):
        if argv == ['/bin/ps', '-axo', 'pid=']:
            argv = [sys.executable, '-I', '-c', "import time; print('2', flush=True); time.sleep(60)"]
            child = spawn(argv, **kwargs)
            children.append(child)
            return child
        return spawn(argv, **kwargs)
    # The outer timer is a safety net, not another inventory operation under test.
    monkeypatch.setattr(process_lifecycle, "_descendants", lambda parent: set())
    monkeypatch.setattr(claude_shell.subprocess, "Popen", stall)
    monkeypatch.setattr(claude_shell, "PROCESS_ENUMERATION_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(subprocess.TimeoutExpired):
        with process_lifecycle.operation_deadline("validation", 20):
            claude_shell._session_members({2})
    assert len(children) == 1 and children[0].poll() is not None


def test_platform_capture_uses_the_bounded_producer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    def inspect(argv, **kwargs):
        seen.append(kwargs["timeout_seconds"])
        raise command_policy.ProducerInspectionTimeout(process_lifecycle.PhaseTimings())
    monkeypatch.setattr(command_policy, "inspect_producer", inspect)
    with pytest.raises(command_policy.ProducerInspectionTimeout):
        command_policy.bounded_platform()
    assert seen == [1800]


def test_outer_deadline_is_finite_and_restores_the_signal_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    assert research.CONTROLLER_STEP_TIMEOUT_SECONDS == 172800
    assert math.isfinite(research.CONTROLLER_STEP_TIMEOUT_SECONDS)
    before = signal.getsignal(signal.SIGALRM)
    monkeypatch.setattr(process_lifecycle, "_descendants", lambda parent: set())
    with pytest.raises(process_lifecycle.ControllerStepTimeout) as caught:
        with process_lifecycle.operation_deadline("preparation", 0.2):
            assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= 0.2
            time.sleep(1)
    assert caught.value.phase == "preparation"
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)
    assert signal.getsignal(signal.SIGALRM) == before


def test_outer_deadline_stops_a_child_without_a_returned_spawn_handle() -> None:
    children = []
    try:
        with pytest.raises(process_lifecycle.ControllerStepTimeout):
            with process_lifecycle.operation_deadline("advance", 120):
                assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
                child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                    start_new_session=True, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                children.append(child)
                signal.setitimer(signal.ITIMER_REAL, 0.05)
                time.sleep(0.1)  # Model a spawn wrapper that never returned its handle.
        assert len(children) == 1 and process_lifecycle.child_exited(children[0])
    finally:
        for child in children:
            process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())


def test_preparation_fault_stays_held_and_cannot_dispatch_again(research_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    changed = candidate(case, "new guide")
    proposal = {"baseline": case["spec"].initial_baseline, "candidate": changed, "hypothesis": "Local timeout probe."}
    research.register_proposal(case["root"], proposal, grant=case["grant"])
    calls = []
    def expire(*args):
        calls.append(True)
        raise process_lifecycle.ProcessDeadline("capture", 1800,
            process_lifecycle.PhaseTimings(0.1, None, 1800, 0.1))
    monkeypatch.setattr(research, "_prepare", expire)
    held = research.advance_research(case["root"], grant=case["grant"])
    assert held["state"] == "held" and held["error"] == "process_timeout"
    assert held["failed_phase"] == "preparation" and held["started_attempts"] == 0
    assert research.report_research(case["root"]) == held
    assert research.advance_research(case["root"], grant=case["grant"]) == held
    assert calls == [True]
    with pytest.raises(research.RecordIntegrityError, match="controller hold"):
        research.register_proposal(case["root"], proposal, grant=case["grant"])
    saved = json.loads((case["root"] / "controller-steps/0001/finished.json").read_bytes())
    assert saved["reason_code"] == "process_timeout"
    assert saved["timings"]["first_byte_seconds"] is None


def test_unfinished_iteration_refuses_new_proposal_without_a_saved_hold(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    baseline = case["spec"].initial_baseline
    first = candidate(case, "first proposed guide")
    item, created = research.register_proposal(case["root"],
        {"baseline": baseline, "candidate": first, "hypothesis": "First scoped proposal."},
        grant=case["grant"])
    assert created and item.number == 1
    before = (case["root"] / "iterations/0001/iteration.json").read_bytes()
    report = research.report_research(case["root"])
    assert report["state"] == "ready" and report["hold"] is None
    assert report["decisions"] == [] and report["started_attempts"] == 0
    assert not (case["root"] / "controller-steps").exists()
    second = candidate(case, "second proposed guide")
    with pytest.raises(research.RecordIntegrityError, match="^unfinished iteration forbids a new proposal$"):
        research.register_proposal(case["root"],
            {"baseline": baseline, "candidate": second, "hypothesis": "A different scoped proposal."},
            grant=case["grant"])
    assert (case["root"] / "iterations/0001/iteration.json").read_bytes() == before
    assert not (case["root"] / "iterations/0002").exists()
    assert research.report_research(case["root"]) == report


def test_real_registry_contention_expires_without_acquiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with (tmp_path / "lock").open("w+b") as holder, (tmp_path / "lock").open("r+b") as waiter:
        claude_shell.acquire_registry_lock(waiter)
        fcntl.flock(waiter, fcntl.LOCK_UN)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release = threading.Timer(0.5, lambda: fcntl.flock(holder, fcntl.LOCK_UN))
        release.start()
        monkeypatch.setattr(claude_shell, "REGISTRY_LOCK_TIMEOUT_SECONDS", 0.05)
        try:
            with pytest.raises(claude_shell.ContainmentError, match="^registry lock timeout$"):
                claude_shell.acquire_registry_lock(waiter)
        finally:
            release.join(timeout=5)
            assert not release.is_alive()


def test_enumeration_processing_shares_the_finite_metadata_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_shell, "_process_ids", lambda: b"2\n")
    clock = iter((0, 1801))
    monkeypatch.setattr(claude_shell, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(claude_shell.ContainmentError, match="process enumeration timeout"):
        claude_shell._session_members({2})


def test_producer_reap_expiry_never_calls_unbounded_popen_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = subprocess.Popen
    waits = []
    def no_context_exit(*args):
        pytest.fail("Popen context exit adds an unbounded wait")
    def wrapped(*args, **kwargs):
        child = spawn(*args, **kwargs)
        original_wait = child.wait
        def wait(timeout=None):
            waits.append(timeout)
            if timeout == 300:
                original_wait(timeout=30)
                raise subprocess.TimeoutExpired([], timeout)
            return original_wait(timeout=timeout)
        child.wait = wait
        return child
    monkeypatch.setattr(subprocess.Popen, "__exit__", no_context_exit)
    monkeypatch.setattr(command_policy.subprocess, "Popen", wrapped)
    with pytest.raises(subprocess.TimeoutExpired):
        command_policy.inspect_producer([sys.executable, "-I", "-c", "print('safe')"])
    assert waits[-1] == 300 and None not in waits


def test_post_deadline_drain_is_finite_without_more_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read_fd, write_fd = os.pipe()
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    child.stdout.close()
    child.stdout = os.fdopen(read_fd, "rb", buffering=0)
    monkeypatch.setattr(harness, "PIPE_DRAIN_TIMEOUT_SECONDS", 0.1)
    # The unrelated writer keeps EOF unavailable after the owned child is killed.
    release = threading.Timer(0.7, lambda: os.close(write_fd))
    release.start()
    try:
        with pytest.raises(process_lifecycle.ProcessDeadline, match="process_drain_timeout") as caught:
            harness.capture_process(child, prompt=b"", timeout_seconds=0.05)
        assert caught.value.phase == "drain"
        assert caught.value.timings.drain_seconds >= 0.1
        assert caught.value.timings.cleanup_seconds is not None
        assert child.poll() is not None
    finally:
        release.join(timeout=5)
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())
        assert not release.is_alive()


def test_execution_expiry_keeps_terminal_usage_unavailable(tmp_path: Path) -> None:
    from bench.test_harness_run_artifacts import synthetic_task
    task, fixtures, expected = synthetic_task(tmp_path)
    directory = tmp_path / "attempt"
    result = harness.run_agent(task, fixture_root=fixtures, expected_root=expected,
        command=(str(Path(sys.executable).resolve()), "-I", "-c", "import time; print('synthetic-body', flush=True); time.sleep(60)"),
        results_dir=directory, timeout_seconds=0.2)
    assert result.execution.kind == "timed_out" and result.grade.kind == "not_run"
    assert result.usage.estimated_usd is None and not result.evidence_complete
    timing = json.loads((directory / "artifacts/timeout-timings.json").read_bytes())
    assert set(timing) == {"phase", "timings"} and timing["phase"] == "execution"
    assert set(timing["timings"]) == set(process_lifecycle.PhaseTimings().snapshot())
    assert timing["timings"]["spawn_seconds"] is not None
    assert timing["timings"]["cleanup_seconds"] is not None
    assert "synthetic-body" not in json.dumps(timing)


@pytest.mark.parametrize("phase", ["advance", "preparation"])
def test_controller_dispatch_uses_outer_allowance_and_persists_expiry(research_case: dict,
        monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    revision = candidate(case, "controller timeout candidate")
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": revision, "hypothesis": "Finite controller operation."}, grant=case["grant"])
    seen = []
    @contextmanager
    def expire(name, seconds):
        seen.append((name, seconds))
        assert seconds == 172800
        if name == phase:
            raise process_lifecycle.ControllerStepTimeout(name, seconds)
        yield
    with monkeypatch.context() as patch:
        patch.setattr(research, "operation_deadline", expire)
        held = research.advance_research(case["root"], grant=case["grant"])
    assert held["state"] == "held" and held["hold"] == "controller_step_timeout"
    replayed = research.report_research(case["root"])
    assert replayed["state"] == "held" and replayed["started_attempts"] == 0
    assert replayed["failed_phase"] == ("preparation" if phase == "preparation" else "validation")
    assert seen == ([("advance", 172800)] if phase == "advance" else
                    [("advance", 172800), ("preparation", 172800)])
    assert research.advance_research(case["root"], grant=case["grant"]) == replayed


def test_nested_deadline_cannot_extend_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_lifecycle, "_descendants", lambda parent: set())
    with pytest.raises(process_lifecycle.ControllerStepTimeout):
        with process_lifecycle.operation_deadline("advance", 0.15):
            first = signal.getitimer(signal.ITIMER_REAL)[0]
            with process_lifecycle.operation_deadline("preparation", 10):
                assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= first
                time.sleep(0.3)
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_report_deadline_covers_same_identity_replay(monkeypatch: pytest.MonkeyPatch, research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    assert research_replay.replay_research(case["root"]) == research.report_research(case["root"])
    seen = []
    @contextmanager
    def expired(phase, seconds):
        seen.append((phase, seconds))
        assert seconds == 3600
        raise process_lifecycle.ControllerStepTimeout(phase, seconds)
        yield
    monkeypatch.setattr(research_replay, "operation_deadline", expired)
    with pytest.raises(research_replay.ReporterTimeoutError, match="^report_replay_timeout$"):
        research_replay.replay_research(case["root"])
    assert seen == [("report", 3600)]


def test_trial_reap_has_a_separate_finite_cleanup_allowance() -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    wait = child.wait
    waits = []
    def bounded_wait(timeout=None):
        waits.append(timeout)
        assert timeout == 300, "post-deadline reap must use its finite cleanup allowance"
        return wait(timeout=timeout)
    child.wait = bounded_wait
    try:
        captured = harness.capture_process(child, prompt=b"", timeout_seconds=0.05)
        assert captured.execution.kind == "timed_out"
        assert waits and child.poll() is not None
    finally:
        child.wait = wait
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())


def test_saved_hold_contains_no_raw_exception_text(research_case: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    revision = candidate(case, "candidate for fixed error labels")
    research.register_proposal(case["root"], {"baseline": case["spec"].initial_baseline,
        "candidate": revision, "hypothesis": "Do not publish exception payloads."}, grant=case["grant"])
    def fail(*args):
        raise ValueError("private-synthetic-exception-payload")
    monkeypatch.setattr(research, "_prepare", fail)
    report = research.advance_research(case["root"], grant=case["grant"])
    assert report["state"] == "held" and report["error"] == "controller_fault"
    assert report["failed_phase"] == "preparation"
    recorded = (case["root"] / "controller-steps/0001/finished.json").read_text()
    assert "private-synthetic-exception-payload" not in recorded
    assert "private-synthetic-exception-payload" not in json.dumps(report)
    assert research.report_research(case["root"]) == report


def test_empty_advance_still_allows_the_first_proposal(research_case: dict) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    advanced = research.advance_research(case["root"], grant=case["grant"])
    assert advanced["state"] == "ready" and advanced["hold"] is None
    assert advanced["started_attempts"] == advanced["completed_attempts"] == 0
    assert advanced["next_action"] == "register the next scoped hypothesis with the supplied grant"
    assert register(case, "first proposal after an empty advance").number == 1
    assert research.report_research(case["root"])["state"] == "ready"


def test_child_exit_observation_keeps_the_pid_waitable() -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c", "raise SystemExit(7)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    try:
        process_lifecycle.wait_for_exit(child, timeout_seconds=120)
        assert child.returncode is None
        assert process_lifecycle.child_exited(child)
        assert process_lifecycle.child_exited(child), "observing exit must not consume waitability"
        process_lifecycle.stop_group(child)
        assert child.wait(timeout=120) == 7
    finally:
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())


def test_reaped_owner_cannot_signal_a_reused_group(monkeypatch: pytest.MonkeyPatch) -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c", "pass"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    assert child.wait(timeout=120) == 0
    signals = []
    monkeypatch.setattr(process_lifecycle.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    with pytest.raises(process_lifecycle.ContainmentError, match="reaped before group cleanup"):
        process_lifecycle.stop_group(child)
    assert signals == [], "a released PID cannot authorize any group signal"


def test_capture_stops_the_group_before_reaping_and_never_signals_it_again(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = process_lifecycle.stop_group
    stopped = []
    def check_unreaped(child):
        assert child.returncode is None
        stopped.append(child)
        stop(child)
    monkeypatch.setattr(process_lifecycle, "stop_group", check_unreaped)
    result = process_lifecycle.capture_command([sys.executable, "-I", "-c", "print('safe')"],
        env=None, timeout_seconds=120)
    assert result.returncode == 0 and result.stdout == b"safe\n"
    assert len(stopped) == 1 and stopped[0].returncode == 0
    def forbidden(*args):
        pytest.fail("completed cleanup signaled a potentially reused process group")
    monkeypatch.setattr(process_lifecycle.os, "killpg", forbidden)
    stop(stopped[0])


def test_nonreaping_wait_has_a_finite_deadline() -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(0.3)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            process_lifecycle.wait_for_exit(child, timeout_seconds=0)
        assert child.returncode is None
    finally:
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())


def test_abrupt_controller_exit_leaves_a_permanent_interrupted_hold(research_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, "pending proposal before controller loss")
    program = """import os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from bench import research
with research._locked(Path(sys.argv[2])) as root:
    with research._controller_step(root,research.load_research(root)):
        os._exit(23)
"""
    exited = process_lifecycle.capture_command([sys.executable, "-I", "-B", "-c", program,
        str(Path(research.__file__).resolve().parent.parent), str(case["root"])],
        env={"PATH": "/usr/bin:/bin"}, timeout_seconds=120)
    assert exited.returncode == 23
    step = case["root"] / "controller-steps/0001"
    assert (step / "started.json").is_file() and not (step / "finished.json").exists()
    replayed = research.report_research(case["root"])
    assert replayed["state"] == "held" and replayed["hold"] == "controller_step_interrupted"
    assert replayed["started_attempts"] == replayed["completed_attempts"] == 0
    def forbidden(*args, **kwargs):
        pytest.fail("an interrupted step dispatched another attempt")
    monkeypatch.setattr(harness, "configured_campaign", forbidden)
    assert research.advance_research(case["root"], grant=case["grant"]) == replayed
    with pytest.raises(research.RecordIntegrityError, match="controller hold forbids"):
        register(case, "proposal after controller loss")
    assert [path.name for path in step.parent.iterdir()] == ["0001"]


def test_outer_timeout_survives_a_cleanup_error_and_replays_uncertainty(research_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    register(case, "candidate for combined timeout and cleanup failure")
    original_stop = process_lifecycle.stop_and_reap
    children = []
    def stop_then_fail(child, timings):
        children.append(child)
        original_stop(child, timings)
        raise process_lifecycle.ProcessDeadline("reap", 300, timings)
    def expire_during_preparation(*args):
        with process_lifecycle.operation_deadline("preparation", 0.3):
            with monkeypatch.context() as scoped:
                scoped.setattr(process_lifecycle, "stop_and_reap", stop_then_fail)
                process_lifecycle.capture_command([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                    env=None, timeout_seconds=120)
    monkeypatch.setattr(research, "_prepare", expire_during_preparation)
    observed = research.advance_research(case["root"], grant=case["grant"])
    assert observed["hold"] == "controller_step_timeout"
    assert len(children) == 1 and children[0].returncode is not None
    replayed = research.report_research(case["root"])
    assert replayed["state"] == "held" and replayed["hold"] == "controller_step_timeout"
    assert replayed["failed_phase"] == "preparation"
    assert replayed["cleanup_fault"] == "step_cleanup_unverified"
    assert replayed["timeout_timings"]["cleanup_seconds"] >= 0
    assert replayed["started_attempts"] == 0 and not replayed["decisions"]
    assert research.advance_research(case["root"], grant=case["grant"]) == replayed


def test_outer_deadline_finishes_bounded_cleanup_once_before_unwinding() -> None:
    timings = process_lifecycle.PhaseTimings()
    completed = []
    with pytest.raises(process_lifecycle.ControllerStepTimeout):
        with process_lifecycle.operation_deadline("advance", 120):
            with process_lifecycle.finish_cleanup(timings):
                signal.setitimer(signal.ITIMER_REAL, 0.05)
                time.sleep(0.1)
                completed.append(True)
    assert completed == [True]
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


def test_deferred_deadline_preserves_cleanup_failure() -> None:
    timings = process_lifecycle.PhaseTimings()
    with pytest.raises(process_lifecycle.ControllerStepTimeout) as caught:
        with process_lifecycle.operation_deadline("advance", 120):
            with process_lifecycle.finish_cleanup(timings):
                signal.setitimer(signal.ITIMER_REAL, 0.05)
                time.sleep(0.1)
                raise ValueError("synthetic private cleanup detail")
    assert caught.value.cleanup_fault == "step_cleanup_unverified"
    assert caught.value.timings is timings
    assert "synthetic private cleanup detail" not in str(caught.value)
    assert signal.getitimer(signal.ITIMER_REAL) == (0, 0)


@pytest.mark.parametrize("deadline", [False, True])
def test_primary_group_stops_before_cleanup_can_wait(deadline: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c",
        "import time; time.sleep(60)" if deadline else "pass"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    stop = harness._stop_owned_group
    stopped = []
    def stop_primary(process):
        stop(process)
        stopped.append(process.pid)
    def check_callback():
        assert stopped == [child.pid], "primary group must stop before a cleanup callback can wait"
    monkeypatch.setattr(harness, "_stop_owned_group", stop_primary)
    try:
        result = harness.capture_process(child, prompt=b"", timeout_seconds=0.1 if deadline else 120,
                                         stop_owned=check_callback)
        assert result.execution.kind == ("timed_out" if deadline else "completed")
        assert stopped == [child.pid]
    finally:
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())


@pytest.mark.skipif(sys.platform != "darwin", reason="native shell ownership uses macOS process identities")
def test_outer_deadline_cleans_a_registered_orphan_session_without_stopping_sentinel(tmp_path: Path) -> None:
    registry = tmp_path / "registry"
    registry.mkdir(mode=0o700)
    (registry / ".lock").touch()
    repo = Path(research.__file__).resolve().parent.parent
    child_program = """import os,sys,time
from dataclasses import asdict
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from bench.claude_shell import process_state,_private_json,acquire_registry_lock
registry=Path(sys.argv[2])
own,parent=process_state(os.getpid()),process_state(os.getppid())
with (registry/'.lock').open('r+b') as lock:
    acquire_registry_lock(lock)
    _private_json(registry/f'shell-{own.identity.pid}-{own.identity.seconds}-{own.identity.microseconds}.json',
        {'identity':asdict(own.identity),'parent':asdict(parent.identity),'argv':['-c','synthetic'],
         'cwd':str(registry),'profile_sha256':'0'*64})
    os.setsid()
_private_json(registry/'ready',asdict(own.identity))
time.sleep(60)
"""
    parent_program = f"""import os,sys,time,subprocess
from dataclasses import asdict
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from bench.claude_shell import process_state,_private_json
registry=Path(sys.argv[2])
_private_json(registry/'owner',asdict(process_state(os.getpid()).identity))
subprocess.Popen([sys.executable,'-I','-B','-c',{child_program!r},sys.argv[1],sys.argv[2]],
    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
deadline=time.monotonic()+120
while not (registry/'ready').exists():
    if time.monotonic()>=deadline: raise SystemExit(2)
    time.sleep(0.01)
"""
    sentinel = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    parent = subprocess.Popen([sys.executable, "-I", "-B", "-c", parent_program, str(repo), str(registry)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    owner = None
    try:
        process_lifecycle.wait_for_exit(parent, timeout_seconds=120)
        owner = claude_shell.OwnedShells(registry,
            claude_shell.ProcessIdentity(**json.loads((registry / "owner").read_bytes())))
        orphan = claude_shell.ProcessIdentity(**json.loads((registry / "ready").read_bytes()))
        orphan_state = claude_shell.process_state(orphan.pid)
        assert orphan_state is not None and orphan_state.session_id == orphan.pid
        assert orphan_state.parent_pid != parent.pid
        calls = []
        def interrupted_cleanup():
            calls.append(True)
            signal.setitimer(signal.ITIMER_REAL, 0.05)
            time.sleep(0.1)
            owner.stop()
        with pytest.raises(process_lifecycle.ControllerStepTimeout):
            with process_lifecycle.operation_deadline("advance", 120):
                harness.capture_process(parent, prompt=b"", timeout_seconds=120, stop_owned=interrupted_cleanup)
        state = claude_shell.process_state(orphan.pid)
        assert state is None or state.status == 5
        assert calls == [True], "shutdown must finish once, not retry the callback"
        assert not process_lifecycle.child_exited(sentinel)
    finally:
        if owner is None and (registry / "owner").exists():
            owner = claude_shell.OwnedShells(registry,
                claude_shell.ProcessIdentity(**json.loads((registry / "owner").read_bytes())))
        if owner is not None:
            owner.stop()
        process_lifecycle.stop_and_reap(parent, process_lifecycle.PhaseTimings())
        process_lifecycle.stop_and_reap(sentinel, process_lifecycle.PhaseTimings())


@pytest.mark.parametrize("inventory", ["live", "unavailable", "zombie"])
def test_denied_group_signal_requires_verified_dead_members(inventory: str,
        monkeypatch: pytest.MonkeyPatch) -> None:
    class SyntheticChild:
        pid = 123456
    child = SyntheticChild()
    observed = []
    monkeypatch.setattr(process_lifecycle, "child_exited", lambda process: observed.append(process) or True)
    def denied(pid, sig):
        assert pid == child.pid and sig == signal.SIGKILL
        raise PermissionError("synthetic denied signal")
    def list_members():
        if inventory == "unavailable":
            raise claude_shell.ContainmentError("synthetic inventory unavailable")
        return b"123456\n"
    def native_members(group, deadline):
        assert group == child.pid and math.isfinite(deadline)
        return tuple(map(int, list_members().split()))
    monkeypatch.setattr(process_lifecycle.os, "killpg", denied)
    monkeypatch.setattr(process_lifecycle, "_process_ids", list_members)
    monkeypatch.setattr(process_lifecycle, "_darwin_group_pids", native_members)
    monkeypatch.setattr(process_lifecycle.os, "getpgid", lambda pid: child.pid)
    monkeypatch.setattr(process_lifecycle, "_step_process_state",
        lambda pid: SimpleNamespace(status=5 if inventory == "zombie" else 1))
    if inventory == "zombie":
        process_lifecycle.stop_group(child)
        assert child in process_lifecycle._stopped_groups
    else:
        reason = "owned group could not be stopped" if inventory == "live" else "synthetic inventory unavailable"
        with pytest.raises(claude_shell.ContainmentError, match=reason):
            process_lifecycle.stop_group(child)
        assert child not in process_lifecycle._stopped_groups
    assert observed == [child]


@pytest.mark.parametrize("damage,reason", [
    ("sequence", "invalid controller step sequence"),
    ("identity", "controller step identity changed"),
    ("binding", "invalid controller step outcome"),
    ("phase", "invalid controller step outcome"),
    ("timing", "invalid controller timeout timing"),
    ("after_fault", "controller advanced past a fault"),
])
def test_corrupt_controller_steps_refuse_report_and_advance(research_case: dict,
        monkeypatch: pytest.MonkeyPatch, damage: str, reason: str) -> None:
    case = research_case
    research.initialize_research(case["spec"], case["grant"])
    positive = research.advance_research(case["root"], grant=case["grant"])
    assert positive["state"] == "ready" and positive["started_attempts"] == 0
    assert research.report_research(case["root"]) == positive
    directory = case["root"] / "controller-steps/0001"
    start_path, finish_path = directory / "started.json", directory / "finished.json"
    start, finished = json.loads(start_path.read_bytes()), json.loads(finish_path.read_bytes())
    if damage == "sequence":
        directory.rename(directory.with_name("0002"))
    elif damage == "identity":
        start["research_id"] = "0" * 64
        start_path.write_text(json.dumps(start))
        finished["start_sha256"] = research.sha256_file(start_path)
        finish_path.write_text(json.dumps(finished))
    elif damage == "after_fault":
        finished.update(hold="controller_fault", reason_code="controller_fault")
        finish_path.write_text(json.dumps(finished))
        next_directory = directory.with_name("0002")
        next_directory.mkdir()
        next_start = next_directory / "started.json"
        next_start.write_text(json.dumps(dict(start, number=2)))
        (next_directory / "finished.json").write_text(json.dumps(dict(finished,
            start_sha256=research.sha256_file(next_start), hold=None, reason_code=None)))
    else:
        if damage == "binding":
            finished["start_sha256"] = "0" * 64
        elif damage == "phase":
            finished["phase"] = "unrecognised"
        else:
            finished["timings"] = dict(process_lifecycle.PhaseTimings().snapshot(), cleanup_seconds=-1)
        finish_path.write_text(json.dumps(finished))
    before = {path.relative_to(case["root"]): path.read_bytes()
              for path in case["root"].rglob("*") if path.is_file()}
    def forbidden(*args, **kwargs):
        pytest.fail("corrupt controller records dispatched an attempt")
    monkeypatch.setattr(harness, "configured_campaign", forbidden)
    with pytest.raises(research.RecordIntegrityError, match=reason):
        research.report_research(case["root"])
    with pytest.raises(research.RecordIntegrityError, match=reason):
        research.advance_research(case["root"], grant=case["grant"])
    assert before == {path.relative_to(case["root"]): path.read_bytes()
                      for path in case["root"].rglob("*") if path.is_file()}


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native group inventory")
def test_dead_group_cleanup_starts_no_inventory_process(monkeypatch: pytest.MonkeyPatch) -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c", "pass"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    try:
        process_lifecycle.wait_for_exit(child, timeout_seconds=120)
        with monkeypatch.context() as scoped:
            def forbidden(*args, **kwargs):
                pytest.fail("group cleanup must not start a whole-host inventory process")
            scoped.setattr(subprocess, "Popen", forbidden)
            process_lifecycle.stop_group(child)
        assert child.returncode is None
        assert child.wait(timeout=300) == 0
    finally:
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())


def test_nonchild_group_is_refused_before_any_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    class ForeignGroup:
        pid = os.getpgrp()
        returncode = None
    signals = []
    monkeypatch.setattr(process_lifecycle.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    with pytest.raises(claude_shell.ContainmentError, match="child ownership was released"):
        process_lifecycle.stop_group(ForeignGroup())
    assert signals == [], "a foreign group must never receive a signal"


@pytest.mark.parametrize("fault", [None, "size_error", "size_zero", "size_alignment", "size_limit",
    "size_errno", "read_error", "read_zero", "read_alignment", "read_full", "read_overflow",
    "read_errno", "foreign", "duplicate", "invalid_pid", "load_error", "symbol_missing"])
def test_native_group_query_requires_complete_usable_inventory(fault: Optional[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    group = 123456
    width = ctypes.sizeof(ctypes.c_int)
    calls = []
    class Query:
        def __call__(self, kind, target, buffer, size):
            assert kind == 2 and target == group
            assert ctypes.get_errno() == 0
            calls.append("size" if buffer is None else "read")
            if buffer is None:
                if fault == "size_errno":
                    ctypes.set_errno(errno.EIO)
                return {"size_error": -1, "size_zero": 0, "size_alignment": width - 1,
                        "size_limit": 1024 * 1024}.get(fault, width * 2)
            assert size == width * 3
            if fault == "read_errno":
                ctypes.set_errno(errno.EIO)
            buffer[0] = group + 1 if fault == "foreign" else group
            buffer[1] = group if fault == "duplicate" else -1 if fault == "invalid_pid" else group + 1
            buffer[2] = group + 2
            return {"read_error": -1, "read_zero": 0, "read_alignment": width - 1,
                    "read_full": size, "read_overflow": size + width,
                    "duplicate": width * 2, "invalid_pid": width * 2}.get(fault, width)
    def library(*args, **kwargs):
        if fault == "load_error":
            raise OSError("synthetic library detail")
        return SimpleNamespace() if fault == "symbol_missing" else SimpleNamespace(proc_listpids=Query())
    monkeypatch.setattr(process_lifecycle.ctypes, "CDLL", library)
    ctypes.set_errno(errno.EPERM)
    deadline = time.monotonic() + process_lifecycle.METADATA_TIMEOUT_SECONDS
    if fault is None:
        assert process_lifecycle._darwin_group_pids(group, deadline) == (group,)
        assert calls == ["size", "read"]
    else:
        with pytest.raises(claude_shell.ContainmentError, match="^native group inventory unavailable$"):
            process_lifecycle._darwin_group_pids(group, deadline)
        expected = [] if fault in ("load_error", "symbol_missing") else ["size"] if fault.startswith("size_") else ["size", "read"]
        assert calls == expected, "native query failures must not retry"


@pytest.mark.parametrize("clock,expected_calls", [([2], 0), ([0, 2], 1), ([0, 0, 2], 2)])
def test_native_group_query_keeps_the_enclosing_deadline(clock: list,
        expected_calls: int, monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter(clock)
    calls = []
    class Query:
        def __call__(self, kind, group, buffer, size):
            calls.append(True)
            if buffer is None:
                return ctypes.sizeof(ctypes.c_int)
            buffer[0] = group
            return ctypes.sizeof(ctypes.c_int)
    monkeypatch.setattr(process_lifecycle.ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace(proc_listpids=Query()))
    monkeypatch.setattr(process_lifecycle, "monotonic", lambda: next(ticks))
    with pytest.raises(claude_shell.ContainmentError, match="process enumeration timeout"):
        process_lifecycle._darwin_group_pids(123456, 1)
    assert len(calls) == expected_calls


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native group inventory")
def test_native_query_failure_does_not_complete_group_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    child = subprocess.Popen([sys.executable, "-I", "-c", "pass"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    try:
        process_lifecycle.wait_for_exit(child, timeout_seconds=120)
        calls, signals = [], []
        original_library = ctypes.CDLL
        class Query:
            def __call__(self, *args):
                calls.append(True)
                ctypes.set_errno(errno.EIO)
                return -1
        def library(name, *args, **kwargs):
            return (SimpleNamespace(proc_listpids=Query()) if name == "/usr/lib/libproc.dylib"
                    else original_library(name, *args, **kwargs))
        def denied(pid, sig):
            signals.append((pid, sig))
            raise PermissionError("synthetic denied signal")
        with monkeypatch.context() as scoped:
            scoped.setattr(process_lifecycle.ctypes, "CDLL", library)
            scoped.setattr(process_lifecycle.os, "killpg", denied)
            with pytest.raises(claude_shell.ContainmentError, match="native group inventory unavailable"):
                process_lifecycle.stop_group(child)
            assert calls == [True] and signals == [(child.pid, signal.SIGKILL)]
            assert child.returncode is None and child not in process_lifecycle._stopped_groups
    finally:
        process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native group inventory")
def test_native_inventory_keeps_waitable_leader_and_excludes_other_groups() -> None:
    children = []
    try:
        for script in ("import time; time.sleep(60)", "pass"):
            children.append(subprocess.Popen([sys.executable, "-I", "-c", script],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True))
        live, dead = children
        process_lifecycle.wait_for_exit(dead, timeout_seconds=120)
        for child in children:
            members = process_lifecycle._darwin_group_pids(child.pid,
                time.monotonic() + process_lifecycle.METADATA_TIMEOUT_SECONDS)
            assert members == (child.pid,)
            assert child.returncode is None
        assert not process_lifecycle.child_exited(live)
        assert process_lifecycle.child_exited(dead)
    finally:
        for child in reversed(children):
            process_lifecycle.stop_and_reap(child, process_lifecycle.PhaseTimings())
