"""Finite controller-owned process capture and payload-free timeout evidence."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes
import errno
import math
import os
import selectors
import signal
import subprocess
import sys
import threading
from pathlib import Path
from time import monotonic
import time
from typing import Iterator, Mapping, Sequence
from weakref import WeakSet

from bench.claude_shell import ContainmentError, ProcessIdentity, ProcessState, process_state, _process_ids

# Half an hour allows cold metadata executables to run on a heavily loaded host.
METADATA_TIMEOUT_SECONDS = 1800
# Five minutes is shutdown allowance, never permission for more trial work.
PROCESS_REAP_TIMEOUT_SECONDS = 300


class ControllerStepTimeout(BaseException):
    """Unwind through owned-child cleanup even across ordinary exception catches."""

    def __init__(self, phase: str, elapsed_seconds: float) -> None:
        self.phase = phase
        self.elapsed_seconds = elapsed_seconds
        super().__init__("controller_step_timeout")


@dataclass
class _ActiveDeadline:
    phase: str
    started: float
    expired: bool = False
    cleanup_depth: int = 0


_active_deadline: ContextVar[_ActiveDeadline | None] = ContextVar("controller_deadline", default=None)


def _step_process_state(pid: int) -> ProcessState | None:
    if sys.platform == "darwin":
        return process_state(pid)
    if sys.platform != "linux":
        raise ContainmentError("controller process ownership is unavailable")
    try:
        # proc(5) stat fields after the parenthesized name: state, ppid, pgrp,
        # session, ... starttime (field 22). Never return the process name.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    except FileNotFoundError:
        return None
    ticks = int(fields[19])
    rate = os.sysconf("SC_CLK_TCK")
    identity = ProcessIdentity(pid, ticks // rate, ticks % rate * 1000000 // rate)
    state = 5 if fields[0] == "Z" else 4 if fields[0] in ("T", "t") else 1
    return ProcessState(identity, int(fields[1]), int(fields[2]), int(fields[3]), state)


def _signal_step_child(identity: ProcessIdentity, sig: int) -> None:
    state = _step_process_state(identity.pid)
    if state is None or state.status == 5:
        return
    if state.identity != identity:
        raise ContainmentError("step child identity changed")
    try:
        os.kill(identity.pid, sig)
    except ProcessLookupError:
        return


def _descendants(parent: int) -> set[ProcessIdentity]:
    """Read parent links only; never collect command lines or environments."""
    listed = capture_command(["/bin/ps", "-axo", "pid=,ppid="],
        env={"PATH": "/usr/bin:/bin"}, timeout_seconds=METADATA_TIMEOUT_SECONDS)
    if listed.returncode:
        raise ContainmentError("process tree unavailable")
    links = [tuple(map(int, line.split())) for line in listed.stdout.splitlines()]
    children, frontier = set(), {parent}
    while frontier:
        frontier = {pid for pid, ppid in links if ppid in frontier and pid not in children}
        children.update(frontier)
    identities = set()
    for pid in children:
        observed = _step_process_state(pid)
        if observed is not None and observed.status != 5:
            identities.add(observed.identity)
    return identities


def _stop_step_children(before: set[ProcessIdentity]) -> None:
    """Stop new descendants even when a deadline interrupts spawn before return."""
    deadline = monotonic() + PROCESS_REAP_TIMEOUT_SECONDS
    observed = set()
    while True:
        observed.update(_descendants(os.getpid()) - before)
        live = []
        for identity in observed:
            current = _step_process_state(identity.pid)
            if current is None or current.status == 5:
                continue
            if current.identity != identity:
                raise ContainmentError("step child identity changed")
            live.append(identity)
            _signal_step_child(identity, signal.SIGSTOP)
        if monotonic() >= deadline:
            raise ContainmentError("step cleanup timeout")
        if not live:
            return
        # Keep identities across scans: a stopped parent's exit cannot hide an
        # already observed child. Existing descendants from before the step stay.
        extra = _descendants(os.getpid()) - before - observed
        observed.update(extra)
        stopped = [_step_process_state(identity.pid) for identity in live]
        if not extra and all(state is None or state.status in (4, 5) for state in stopped):
            for identity in live:
                _signal_step_child(identity, signal.SIGKILL)
        time.sleep(0.01)


@contextmanager
def operation_deadline(phase: str, seconds: float) -> Iterator[None]:
    """A native main-thread deadline; nested phases cannot extend their parent.

Expiry unwinds process owners, whose finally blocks stop and finitely reap
their children. This is an operating bound, not a cure for a stuck kernel.
"""
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid controller deadline")
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("controller deadline requires the main thread")
    active = _active_deadline.get()
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    previous_handler = signal.getsignal(signal.SIGALRM)
    if active is None and any(previous_timer):
        raise RuntimeError("controller cannot replace a foreign deadline")
    began = monotonic()
    children_before = _descendants(os.getpid())
    previous_phase = active.phase if active else None
    state = active or _ActiveDeadline(phase, began)
    state.phase = phase
    token = _active_deadline.set(state)
    def expire(signum, frame):
        state.expired = True
        if not state.cleanup_depth:
            raise ControllerStepTimeout(state.phase, monotonic() - state.started)
    signal.signal(signal.SIGALRM, expire)
    allowance = min(seconds, previous_timer[0]) if previous_timer[0] else seconds
    allowance -= monotonic() - began
    if allowance <= 0:
        state.expired = True
        signal.setitimer(signal.ITIMER_REAL, 0)
        _active_deadline.reset(token)
        signal.signal(signal.SIGALRM, previous_handler)
        if active is not None:
            state.phase = previous_phase
        raise ControllerStepTimeout(phase, monotonic() - began)
    signal.setitimer(signal.ITIMER_REAL, allowance)
    try:
        yield
    except ControllerStepTimeout as error:
        signal.setitimer(signal.ITIMER_REAL, 0)
        cleanup_started = monotonic()
        try:
            _stop_step_children(children_before)
        except (ContainmentError, OSError, subprocess.SubprocessError, ValueError):
            error.cleanup_fault = "step_cleanup_unverified"
        finally:
            if not isinstance(getattr(error, "timings", None), PhaseTimings):
                error.timings = PhaseTimings()
            error.timings.cleanup_seconds = (error.timings.cleanup_seconds or 0) + monotonic() - cleanup_started
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        _active_deadline.reset(token)
        if active is not None:
            state.phase = previous_phase
            if not state.expired and previous_timer[0]:
                remaining = previous_timer[0] - (monotonic() - began)
                if remaining <= 0:
                    state.expired = True
                    raise ControllerStepTimeout(state.phase, monotonic() - state.started)
                signal.setitimer(signal.ITIMER_REAL, remaining)


@dataclass
class PhaseTimings:
    spawn_seconds: float | None = None
    first_byte_seconds: float | None = None
    drain_seconds: float | None = None
    cleanup_seconds: float | None = None

    def snapshot(self) -> dict[str, float | None]:
        values = asdict(self)
        if any(value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0)
               for value in values.values()):
            raise ValueError("invalid process phase timing")
        return values

    @classmethod
    def from_dict(cls, raw: object) -> PhaseTimings:
        if type(raw) is not dict or set(raw) != set(cls().snapshot()):
            raise ValueError("invalid process phase timing fields")
        timing = cls(**raw)
        timing.snapshot()
        return timing


@contextmanager
def finish_cleanup(timings: PhaseTimings) -> Iterator[None]:
    """Finish bounded shutdown once before delivering an enclosing deadline."""
    active = _active_deadline.get()
    if active is None:
        yield
        return
    already_expired = active.expired
    active.cleanup_depth += 1
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        active.cleanup_depth -= 1
        if active.expired and not already_expired and not active.cleanup_depth:
            error = ControllerStepTimeout(active.phase, monotonic() - active.started)
            error.timings = timings
            if failed:
                error.cleanup_fault = "step_cleanup_unverified"
            raise error from None


class ProcessDeadline(subprocess.TimeoutExpired):
    """A timeout with fixed labels, never argv, environment or child payloads."""

    def __init__(self, phase: str, timeout: float, timings: PhaseTimings) -> None:
        if phase not in ("spawn", "capture", "drain", "reap", "cleanup"):
            raise ValueError("invalid process timeout phase")
        super().__init__([], timeout)
        self.phase, self.timings = phase, timings

    def __str__(self) -> str:
        return "process_" + self.phase + "_timeout"


class _SignalValue(ctypes.Union):
    _fields_ = [("integer", ctypes.c_int), ("pointer", ctypes.c_void_p)]


class _DarwinSignalInfo(ctypes.Structure):
    # macOS SDK 26.5 sys/signal.h; exercised on macOS 26.7.1 with CPython 3.9.6.
    _fields_ = [(name, ctypes.c_int) for name in ("signo", "error", "code", "pid")] + [
        ("uid", ctypes.c_uint), ("status", ctypes.c_int), ("address", ctypes.c_void_p),
        ("value", _SignalValue), ("band", ctypes.c_long), ("pad", ctypes.c_ulong * 7)]


def child_exited(process: subprocess.Popen[bytes]) -> bool:
    """Observe our child's exit without releasing its PID for reuse."""
    if process.returncode is not None:
        raise ContainmentError("child was reaped before group cleanup")
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    try:
        if hasattr(os, "waitid"):
            event = os.waitid(os.P_PID, process.pid, flags)
            return event is not None
        if sys.platform != "darwin":
            raise ContainmentError("non-reaping child observation is unavailable")
        library = ctypes.CDLL(None, use_errno=True)
        library.waitid.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(_DarwinSignalInfo), ctypes.c_int]
        library.waitid.restype = ctypes.c_int
        event = _DarwinSignalInfo()
        if library.waitid(os.P_PID, process.pid, ctypes.byref(event), flags):
            code = ctypes.get_errno()
            if code == errno.ECHILD:
                raise ChildProcessError(code, "child ownership unavailable")
            raise OSError(code, "non-reaping child observation failed")
        if event.pid not in (0, process.pid) or (event.pid and event.signo != signal.SIGCHLD):
            raise ContainmentError("invalid native child observation")
        return event.pid == process.pid
    except ChildProcessError:
        raise ContainmentError("child ownership was released before group cleanup") from None


def wait_for_exit(process: subprocess.Popen[bytes], *, timeout_seconds: float) -> None:
    """Wait finitely without reaping; group cleanup must precede Popen.wait."""
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("invalid child observation deadline")
    deadline = monotonic() + timeout_seconds
    while not child_exited(process):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired([], timeout_seconds)
        time.sleep(min(0.01, remaining))


_stopped_groups: WeakSet[subprocess.Popen[bytes]] = WeakSet()


def _darwin_group_pids(group_id: int, deadline: float) -> tuple[int, ...]:
    """Read one complete group inventory without starting another process."""
    if monotonic() >= deadline:
        raise ContainmentError("process enumeration timeout")
    try:
        # macOS SDK 26.5 libproc.h/proc_info.h; exercised on macOS 26.7.1.
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        query = library.proc_listpids
        query.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        query.restype = ctypes.c_int
        width = ctypes.sizeof(ctypes.c_int)
        ctypes.set_errno(0)
        required = query(2, group_id, None, 0)  # PROC_PGRP_ONLY; sizes are bytes.
        # Retain the existing one-MiB metadata inspection ceiling. One spare
        # slot distinguishes a complete result from a possibly truncated one.
        if required <= 0 or required % width or required + width > 1024 * 1024 or ctypes.get_errno():
            raise ContainmentError("native group inventory unavailable")
        if monotonic() >= deadline:
            raise ContainmentError("process enumeration timeout")
        buffer = (ctypes.c_int * (required // width + 1))()
        ctypes.set_errno(0)
        size = query(2, group_id, buffer, ctypes.sizeof(buffer))
        if size <= 0 or size % width or size >= ctypes.sizeof(buffer) or ctypes.get_errno():
            raise ContainmentError("native group inventory unavailable")
        if monotonic() >= deadline:
            raise ContainmentError("process enumeration timeout")
        pids = tuple(buffer[:size // width])
        if group_id not in pids or any(pid < 2 for pid in pids) or len(set(pids)) != len(pids):
            raise ContainmentError("native group inventory unavailable")
        return pids
    except (OSError, AttributeError, ValueError):
        raise ContainmentError("native group inventory unavailable") from None


def stop_group(process: subprocess.Popen[bytes]) -> None:
    """Stop the new-session group before reaping can release its leader PID."""
    if process in _stopped_groups:
        return
    child_exited(process)  # Waitability establishes ownership, even after exit.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS 26.7.1 can refuse a signal to a zombie-only group. Keep its
        # leader unreaped while proving that no executable member remains.
        deadline = monotonic() + METADATA_TIMEOUT_SECONDS
        members = (_darwin_group_pids(process.pid, deadline) if sys.platform == "darwin"
                   else (int(token) for token in _process_ids().split()))
        for pid in members:
            if monotonic() >= deadline:
                raise ContainmentError("process enumeration timeout")
            if pid < 2:
                continue
            try:
                if os.getpgid(pid) != process.pid:
                    continue
            except ProcessLookupError:
                continue
            observed = _step_process_state(pid)
            if observed is not None and observed.status != 5:
                raise ContainmentError("owned group could not be stopped") from None
    _stopped_groups.add(process)


def close_pipes(process: subprocess.Popen[bytes]) -> None:
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()


def stop_and_reap(process: subprocess.Popen[bytes], timings: PhaseTimings) -> None:
    began = monotonic()
    with finish_cleanup(timings):
        try:
            try:
                stop_group(process)
            finally:
                try:
                    process.wait(timeout=PROCESS_REAP_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    raise ProcessDeadline("reap", PROCESS_REAP_TIMEOUT_SECONDS, timings) from None
        except BaseException as error:
            error.cleanup_fault = "step_cleanup_unverified"
            error.timings = timings
            raise
        finally:
            try:
                close_pipes(process)
            finally:
                timings.cleanup_seconds = monotonic() - began


def write_input(fd: int, data: bytes, offset: int) -> int:
    """Return the next offset to try. A closed reader ends delivery even if some bytes were never sent."""
    try:
        return offset + os.write(fd, data[offset:offset + 65536])
    except BlockingIOError:
        # The selector can keep reporting this pipe as writable. Yield between
        # attempts, then return to the deadline and both output streams.
        time.sleep(0.001)
        return offset
    except BrokenPipeError:
        return len(data)


def capture_command(argv: Sequence[str], *, timeout_seconds: float,
                    env: Mapping[str, str] | None, cwd: str | os.PathLike[str] | None = None,
                    input: bytes | None = None, output_limit: int | None = None) -> subprocess.CompletedProcess[bytes]:
    """Capture both streams under one deadline and reap without Popen.__exit__."""
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("invalid process deadline")
    if output_limit is not None and (type(output_limit) is not int or output_limit < 0):
        raise ValueError("invalid process output limit")
    if input is not None and type(input) is not bytes:
        raise ValueError("process input must be bytes")
    timings = PhaseTimings()
    began = monotonic()
    deadline = began + timeout_seconds
    output: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    timings.spawn_seconds = monotonic() - began
    drain_started = None
    phase = "capture"
    offset = 0
    outer_timeout = None
    try:
        if process.stdout is None or process.stderr is None:
            raise ValueError("capture requires output pipes")
        with selectors.DefaultSelector() as selector:
            for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, name)
            if process.stdin is not None:
                os.set_blocking(process.stdin.fileno(), False)
                if input:
                    selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
                else:
                    process.stdin.close()
            while selector.get_map():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ProcessDeadline(phase, timeout_seconds, timings)
                for selected, _ in selector.select(min(0.05, remaining)):
                    if selected.data == "stdin":
                        offset = write_input(selected.fd, input, offset)
                        if offset == len(input):
                            selector.unregister(selected.fileobj)
                            process.stdin.close()
                        continue
                    captured = output[selected.data]
                    size = 65536 if output_limit is None else min(65536, output_limit + 1 - len(captured))
                    try:
                        chunk = os.read(selected.fd, size)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(selected.fileobj)
                        continue
                    if timings.first_byte_seconds is None:
                        timings.first_byte_seconds = monotonic() - began
                    captured.extend(chunk)
                    if output_limit is not None and len(captured) > output_limit:
                        raise ValueError(f"process {selected.data} exceeds {output_limit} bytes")
                if child_exited(process):
                    phase = "drain"
                    if drain_started is None:
                        drain_started = monotonic()
            timings.drain_seconds = None if drain_started is None else monotonic() - drain_started
            try:
                wait_for_exit(process, timeout_seconds=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                raise ProcessDeadline("capture", timeout_seconds, timings) from None
    except ControllerStepTimeout as error:
        outer_timeout = error
        error.timings = timings
        raise
    finally:
        if timings.drain_seconds is None:
            timings.drain_seconds = None if drain_started is None else monotonic() - drain_started
        try:
            stop_and_reap(process, timings)
        except BaseException:
            if outer_timeout is not None:
                outer_timeout.cleanup_fault = "step_cleanup_unverified"
                raise outer_timeout from None
            raise
    return subprocess.CompletedProcess(argv, process.returncode, bytes(output["stdout"]), bytes(output["stderr"]))
