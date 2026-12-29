"""Generous hang guards stay finite and refuse expired operations."""
import inspect
import math
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bench import candidate_sandbox, claude_shell, command_policy, harness, research, research_replay
from bench.test_research import research_case
from bench.test_claude_containment import NATIVE, synthetic_native_runner
from bench.test_harness_run_artifacts import synthetic_task


@pytest.mark.parametrize("module,name,seconds", [
    (command_policy, "PRODUCER_INSPECTION_TIMEOUT_SECONDS", 1800),
    (command_policy, "RUNNER_METADATA_TIMEOUT_SECONDS", 1800),
    (command_policy, "RELEASE_BUILD_TIMEOUT_SECONDS", 14400),
    (command_policy, "PROCESS_REAP_TIMEOUT_SECONDS", 300),
    (command_policy, "NATIVE_WARMUP_TIMEOUT_SECONDS", 1800),
    (research, "PRODUCT_CHECK_TIMEOUT_SECONDS", 28800),
    (research_replay, "HISTORICAL_REPORT_TIMEOUT_SECONDS", 3600),
    (research_replay, "REPORT_EXPORT_TIMEOUT_SECONDS", 1800),
    (harness, "CLI_REPLAY_TIMEOUT_SECONDS", 1800),
    (harness, "SOURCE_GIT_TIMEOUT_SECONDS", 1800),
    (harness, "STARTUP_REAP_TIMEOUT_SECONDS", 300),
    (claude_shell, "OWNED_PROCESS_STOP_TIMEOUT_SECONDS", 300),
])
def test_hang_guard_is_explicit_positive_and_finite(module, name: str, seconds: int) -> None:
    value = getattr(module, name)
    assert type(value) is int and math.isfinite(value) and value == seconds > 0


def test_default_producer_deadline_expires_without_admitting_output(monkeypatch: pytest.MonkeyPatch) -> None:
    assert inspect.signature(command_policy.inspect_producer).parameters["timeout_seconds"].default == 1800
    clock = iter((0, 1801))
    monkeypatch.setattr(command_policy, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(ValueError, match="producer inspection deadline exceeded"):
        command_policy.inspect_producer([sys.executable, "-I", "-c", "import time; time.sleep(60)"])


@pytest.mark.parametrize("operation", ["version", "authentication"])
def test_runner_metadata_timeout_refuses_operation(operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = command_policy.ClaudeRunner(sys.executable, None, "claude-haiku-4-5-20251001", None, "disabled")
    monkeypatch.setattr(command_policy.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(command_policy, "build_runner_command", lambda *args, **kwargs: [])
    monkeypatch.setattr(command_policy, "sha256_file", lambda path: command_policy.CLAUDE_SHA256)
    monkeypatch.setattr(command_policy.ClaudeRunner, "provenance_locators", lambda self: {})
    observed = []
    def expired(argv, **kwargs):
        observed.append(kwargs["timeout_seconds"])
        assert kwargs["timeout_seconds"] == 1800
        raise subprocess.TimeoutExpired(argv, kwargs["timeout_seconds"])
    monkeypatch.setattr(command_policy, "_metadata_command", expired)
    if operation == "version":
        with pytest.raises(subprocess.TimeoutExpired):
            runner.verify()
    else:
        with pytest.raises(ValueError, match="authentication could not be verified"):
            runner.verify_subscription({})
    assert observed == [1800]


def test_release_build_deadline_refuses_pin(research_case: dict, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = research_case
    execute = candidate_sandbox.capture_command
    observed = []
    def expired(argv, **kwargs):
        if candidate_sandbox.inner_argv(argv)[1:2] == ["build"]:
            observed.append(kwargs["timeout_seconds"])
            assert kwargs["timeout_seconds"] == 14400
            raise subprocess.TimeoutExpired(argv, kwargs["timeout_seconds"])
        return execute(argv, **kwargs)
    monkeypatch.setattr(candidate_sandbox, "capture_command", expired)
    destination = tmp_path / "expired-pin"
    with pytest.raises(subprocess.TimeoutExpired):
        command_policy.build_pinned_condition(case["source"], command_policy.CliCondition.BASELINE,
            destination, cargo=Path(case["spec"].cargo), producer_commits=case["spec"].config.producer_commits)
    assert observed == [14400] and not (destination / "pin.json").exists()


def test_product_check_deadline_refuses_success_and_stops_child(tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    observed = []
    spawn, capture = subprocess.Popen, research.capture_command
    def tracked(*args, **kwargs):
        process = spawn(*args, **kwargs)
        observed.append(process)
        return process
    def expired(argv, **kwargs):
        assert kwargs["timeout_seconds"] == 28800
        return capture(argv, **{**kwargs, "timeout_seconds": 0.1})
    monkeypatch.setattr(subprocess, "Popen", tracked)
    monkeypatch.setattr(research, "capture_command", expired)
    with pytest.raises(subprocess.TimeoutExpired):
        research._run_product_check([sys.executable, "-I", "-c", "import time; time.sleep(60)"], tmp_path, {})
    assert len(observed) == 1 and observed[0].poll() is not None


@pytest.mark.parametrize("phase", ["warmup", "reap"])
def test_launcher_wait_deadlines_refuse_completion(phase: str, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    observed = []
    def wait(*, timeout):
        observed.append(timeout)
        assert timeout == (1800 if len(observed) == 1 else 300)
        if (phase == "warmup" and len(observed) == 1) or (phase == "reap" and len(observed) == 2):
            raise subprocess.TimeoutExpired(["synthetic-launcher"], timeout)
        return 78
    monkeypatch.setattr(command_policy.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(wait=wait))
    monkeypatch.setattr(command_policy, "wait_for_exit", lambda process, timeout_seconds: wait(timeout=timeout_seconds))
    monkeypatch.setattr(command_policy, "_stop_owned_group", lambda process: None)
    expected = command_policy.NativeWarmupError if phase == "warmup" else subprocess.TimeoutExpired
    with pytest.raises(expected):
        command_policy._warm_native_launcher(tmp_path / "launcher", tmp_path)
    assert observed == [1800, 300]


@pytest.mark.parametrize("operation", ["git", "cli"])
def test_local_inspection_deadlines_fail_closed(operation: str, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    observed = []
    binary = str(Path(sys.executable).resolve())
    patched = harness if operation == "git" else candidate_sandbox
    execute = patched.capture_command
    def expired(argv, **kwargs):
        if operation == "cli" and candidate_sandbox.inner_argv(argv)[:1] != [binary]:
            return execute(argv, **kwargs)  # the sandbox's own probes
        observed.append(kwargs["timeout_seconds"])
        assert kwargs["timeout_seconds"] == 1800
        raise subprocess.TimeoutExpired(argv, kwargs["timeout_seconds"])
    monkeypatch.setattr(patched, "capture_command", expired)
    monkeypatch.setattr(harness, "verify_condition", lambda *args, **kwargs: ())
    with pytest.raises(subprocess.TimeoutExpired):
        if operation == "git":
            harness._core_git(tmp_path, "status")
        else:
            harness._capture_cli(SimpleNamespace(executable=sys.executable), [], cwd=tmp_path,
                                 stdin=b"", output=tmp_path / "capture")
    assert observed == [1800]


def test_owned_process_stop_deadline_allows_slow_cleanup_but_refuses_hang(tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    owner = claude_shell.ProcessIdentity(2, 1, 0)
    state = claude_shell.ProcessState(owner, 1, 2, 2, 4)
    monkeypatch.setattr(claude_shell, "process_state", lambda pid: state)
    monkeypatch.setattr(claude_shell, "_signal_identity", lambda *args: None)
    observed = []
    def members(sessions):
        observed.append(sessions)
        return [state]
    monkeypatch.setattr(claude_shell, "_session_members", members)
    clock = iter((0, 4, 301))
    monkeypatch.setattr(claude_shell, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda value: None))
    (tmp_path / ".lock").write_bytes(b"")
    owned = claude_shell.OwnedShells(tmp_path, owner)
    with pytest.raises(claude_shell.ContainmentError, match="owned processes remain"):
        owned.stop()
    assert len(observed) == 4


@NATIVE
def test_startup_reap_timeout_cannot_publish_a_completed_attempt(synthetic_native_runner: dict,
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task, fixtures, expected = synthetic_task(tmp_path)
    spawn = subprocess.Popen
    provider_command = synthetic_native_runner["runner"].command()
    observed = []
    def capture(argv, **kwargs):
        process = spawn(argv, **kwargs)
        # Metadata probes and launcher warm-up have separate cleanup boundaries.
        if list(argv) == provider_command:
            wait = process.wait
            def expired(timeout=None):
                observed.append(timeout)
                wait(timeout=300)
                assert timeout == 300
                raise subprocess.TimeoutExpired(process.args, timeout)
            process.wait = expired
        return process
    monkeypatch.setattr(subprocess, "Popen", capture)
    monkeypatch.setattr(harness, "process_state", lambda pid: None)
    directory = tmp_path / "receipt"
    with pytest.raises(subprocess.TimeoutExpired):
        harness.run_agent(task, fixture_root=fixtures, expected_root=expected, command=(),
                          results_dir=directory, claude=synthetic_native_runner["runner"])
    assert observed == [300] and not (directory / "result.json").exists()
