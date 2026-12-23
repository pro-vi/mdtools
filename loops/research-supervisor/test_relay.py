"""The run's relay and its client, against the controller's doubles.

Nothing here starts a model session, creates a Goal or grant, or reads live state. The launch controller, its ports and the
synthetic product are those of ``test_control.py``; the relay is driven one pass at a time (``Relay.poll``) so each check is
deterministic, and threads are used only where the check is about a request that runs while another is answered. The real client
script is run against the relay with the relay's own pass as its sleep, so a request and its reply cross the real files. The last
checks run the research controller of this checkout and its native proof (``test_control_research.py``). The two tests marked
``needs_codex`` run the installed Codex (0.162.0) ``sandbox`` command on a throwaway home, with no model and no login, and are
skipped when it is not installed.
"""
from __future__ import annotations

import contextlib
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterator

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import containment  # noqa: E402
import control  # noqa: E402
import launch  # noqa: E402
import records  # noqa: E402
import relay as relay_module  # noqa: E402
import relay_client  # noqa: E402
from bench import research  # noqa: E402
from bench.candidate_sandbox import kernel_refused, probe  # noqa: E402
from bench.manifest import canonical_json, sha256_file  # noqa: E402
from bench.test_research import build_case, research_case  # noqa: E402,F401  (research_case: the fixture of the case of the research controller)
from bench.test_research_continuation import append_trace, event, execution_text, item  # noqa: E402
from bench.trial_records import RecordIntegrityError  # noqa: E402
from inventory import InventoryReason, InventoryRefused  # noqa: E402
from records import Outcome  # noqa: E402
from test_control import (Crash, Spawner, World, admitted, exact_text, files_payload, finish_report, hexed, needs_codex,  # noqa: E402
                          reading, world)  # noqa: F401
from test_control_research import THREAD, Case, case  # noqa: E402,F401  (the fixture)

THREAD_ID = "thread-1"  # the thread the Goal readings of ``test_control.reading`` name


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Turns:
    """The native-turn observer as a double: the turn the rollout is in, or the fault the proof's observer would raise."""

    def __init__(self) -> None:
        self.state: tuple[str, bool] | None = ("turn-a", True)
        self.error: BaseException | None = None

    def __call__(self, records_, start) -> tuple[str, bool] | None:
        if self.error is not None:
            raise self.error
        return self.state


class Counting(Spawner):
    """An advance child that reports ``step`` more started attempts on each call. It finishes at ``finish_at``, holds at
    ``hold_at``, reports no counts from call number ``bad_from`` and sleeps instead of answering once ``blocks`` is called."""

    def __init__(self, *, finish_at: int | None = None, hold_at: int | None = None, bad_from: int | None = None, step: int = 1) -> None:
        super().__init__()
        self.count, self.step, self.finish_at, self.hold_at, self.bad_from, self.block = 0, step, finish_at, hold_at, bad_from, False
        self.calls = 0

    def blocks(self) -> None:
        self.block = True

    def line(self) -> str:
        if self.block:
            return "import time; time.sleep(120)"
        finished = self.finish_at is not None and self.count >= self.finish_at
        hold = "canary_failed" if self.hold_at is not None and self.count >= self.hold_at else "operator_stop"
        counts = {} if self.bad_from is not None and self.calls >= self.bad_from else {
            "started_attempts": self.count, "completed_attempts": self.count}
        shown = {"state": "finished" if finished else "held", "hold": None if finished else hold, **counts}
        return "import json; print(json.dumps(%r))" % (shown,)

    def __call__(self, argv, **kwargs):
        self.calls += 1
        self.count += self.step
        self.script = self.line()
        return super().__call__(argv, **kwargs)


class Rig:
    """One run, its relay and the files the agent and the client would write and read."""

    def __init__(self, world: World, run: records.Run, relay: relay_module.Relay, turns: Turns, clock: Clock) -> None:
        self.world, self.run, self.relay, self.turns, self.clock = world, run, relay, turns, clock
        self.inbox, self.replies = Path(relay.paths.inbox), Path(relay.paths.replies)
        self.sequence = 0
        self.relay_client_digest = sha256_file(Path(relay.paths.client))

    def body(self, verb: str, payload: dict, *, sequence: int | None = None, run_id: str | None = None, invocation: str = "0" * 16,
             **extra: object) -> bytes:
        number = self.sequence + 1 if sequence is None else sequence
        return (json.dumps({"run_id": run_id or self.run.id, "sequence": number, "verb": verb, "payload": payload, "invocation": invocation,
                            **extra}, sort_keys=True, separators=(",", ":")) + "\n").encode()

    def publish(self, body: bytes, sequence: int | None = None) -> str:
        """Put a request in the inbox as the client does: whole, under a name that carries its number and its digest."""
        number = self.sequence + 1 if sequence is None else sequence
        self.sequence = max(self.sequence, number)
        key = f"{number:04d}-{records.bytes_digest(body)[:16]}"
        relay_client.publish(self.inbox, f"{key}.request.json", body)
        return key

    def put(self, verb: str, payload: dict, *, sequence: int | None = None, **options: object) -> str:
        return self.publish(self.body(verb, payload, sequence=sequence, **options), sequence)

    def reply(self, key: str) -> dict | None:
        path = self.replies / f"{key}.reply.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def answer(self, key: str, limit: float = 60) -> dict:
        deadline = time.monotonic() + limit
        while True:
            self.relay.poll()
            found = self.reply(key)
            if found is not None:
                return found
            assert time.monotonic() < deadline, "no reply"
            time.sleep(0.01)

    def say(self, verb: str, payload: dict, **options: object) -> dict:
        return self.answer(self.put(verb, payload, **options))

    def ack(self, key: str) -> None:
        relay_client.publish(self.inbox, f"{key}.ack", b"")

    def goal(self, **changes: object) -> dict:
        return {"goal_reading": reading(self.run, **changes)}

    def probe_results(self, **changes: str) -> dict[str, str]:
        """How the client ends each planned operation in a sandbox that does what it must: the allowed ones are done (their files made),
        the others refused. ``changes`` name operations that end otherwise."""
        plan = json.loads((self.replies / relay_module.PLAN_FILE).read_text())
        results = {}
        for op in plan["ops"]:
            name = op["name"]
            if name in changes:
                results[name] = changes[name]
            elif relay_module.PROBES[name]:
                if op["op"] == "write":
                    Path(op["path"]).write_text(plan["content"])
                results[name] = "ok"
            else:
                results[name] = "error:EPERM"
        return results

    def qualify(self, *, show: bool = True, results: dict[str, str] | None = None) -> dict:
        """The qualification as the run agent's session does it: the client runs the plan, the relay holds its answer for the delay, and
        the answer is collected through ``exec`` (``show``: the rollout then shows it). Returns the answer."""
        key = self.put("qualify_session", {"results": self.probe_results() if results is None else results})
        self.relay.poll()
        if self.reply(key) is None and self.relay.delayed is not None:
            assert self.reply(key) is None  # nothing is answered before the delay is over
            self.clock.advance(self.relay.qualify_delay + 1)
            self.relay.poll()
        answer = self.reply(key)
        assert answer is not None
        if show and answer["accepted"]:
            self.world.research.show(control.QUALIFICATION_RECEIPT, answer["detail"][control.QUALIFICATION_RECEIPT])
        self.ack(key)
        self.relay.poll()
        return answer

    def activate(self) -> str:
        """Preflight, the qualification of the session and the one submission, all through the relay; returns the candidate commit."""
        assert self.say("preflight_start", self.goal())["accepted"]
        assert self.say("preflight_finish", self.goal())["accepted"]
        assert self.qualify()["accepted"]
        submitted = self.say("submit", files_payload({"src/protocol.rs": exact_text(self.world)}))
        assert submitted["accepted"], submitted
        return submitted["detail"]["candidate"]

    def receipt_key(self, name: str) -> str:
        return next(path.name[: -len(".reply.json")] for path in sorted(self.replies.glob("*.reply.json")) if name in path.read_text())

    @property
    def journal(self) -> Path:
        return self.run.dir / "relay"


@contextlib.contextmanager
def answering(rig: Rig) -> Iterator[None]:
    """The relay polls in a thread of its own while the body runs, as a process outside the test would find it."""
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            rig.relay.poll()
            time.sleep(0.02)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=10)


def sessions_trace(world: World) -> Path:
    path = world.codex_home / "sessions" / "2026" / "rollout-thread-1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"line": index}) + "\n" for index in range(4)))
    return path


def opened(world: World, *, inline: bool = True, attempts: int = 100, real_time: float | None = None) -> Rig:
    """An admitted run and a started relay bound to it; the native-turn double says an automatic turn is active. With ``real_time`` the
    relay measures time with the machine's clock and holds the qualification answer that many seconds."""
    grant = {"grant_id": hexed("a grant"), "max_usd": "10", "max_attempts": attempts}
    run = admitted(world, None, grant=grant)
    turns, clock = Turns(), Clock()
    world.research.native_turn = turns
    options = {} if real_time is None else {"monotonic": time.monotonic, "qualify_delay": real_time}
    relay = relay_module.Relay(binding=world.binding, ports=world.ports, run_id=run.id, thread_id=THREAD_ID, trace=sessions_trace(world),
                               inline=inline, **({"monotonic": clock} | options), sleep=lambda seconds: None)
    relay.start()
    return Rig(world, run, relay, turns, clock)


def started(world: World, **kwargs) -> tuple[Rig, str]:
    """A relay on a run that is past preflight with its one candidate submitted."""
    rig = opened(world, **kwargs)
    return rig, rig.activate()


def advanced(world: World, *, show: bool = True, **kwargs) -> tuple[Rig, str, dict]:
    """An offline run whose first advance registers the proposal. The agent collected the answer
    through ``exec``, so the rollout shows the registration receipt (``show``)."""
    rig, candidate = started(world, **kwargs)
    first = rig.say("advance", rig.goal())
    assert first["accepted"] and "registration" in first["detail"], first
    if show:
        world.research.show("registration", first["detail"]["registration"])
    return rig, candidate, first


def prepared(world: World, *, inline: bool = True, attempts: int = 8, **options) -> tuple[Rig, str]:
    """An advanced offline run whose advance child is a ``Counting`` one, so a batch has attempts to count."""
    counting = Counting(**options)
    world.spawner = counting
    world.ports = replace(world.ports, popen=counting)
    rig, candidate, _ = advanced(world, inline=inline, attempts=attempts)
    rig.ack(rig.receipt_key("registration"))  # the client printed it
    rig.relay.poll()
    return rig, candidate


def batch(rig: Rig, **changes: object) -> dict:
    return rig.say("finish_evaluation", rig.goal(**changes))


def controller_calls(monkeypatch: pytest.MonkeyPatch, limit: int = 10_000) -> list[dict]:
    """Every request that reaches ``control.handle_request``, as it was sent. More than ``limit`` of them fail the test instead of
    letting a loop run on."""
    seen: list[dict] = []
    original = control.handle_request

    def spy(raw, *, binding, ports):
        seen.append(json.loads(json.dumps(raw)))
        assert len(seen) <= limit, "more controller requests than the batch may make"
        return original(raw, binding=binding, ports=ports)

    monkeypatch.setattr(control, "handle_request", spy)
    return seen


def untouched(rig: Rig, calls: list[dict]) -> None:
    """Nothing reached the controller: no call, no ledger, no child, no stop, and the run is where admission left it."""
    assert calls == [] and not (rig.run.dir / "endpoint").exists() and rig.world.spawner.argvs == []
    assert rig.run.current().outcome is Outcome.AWAITING_GOAL and not rig.run.latch.exists()
    assert rig.relay.busy is None and not list(rig.journal.glob("*.intent.json"))


# The layout ----------------------------------------------------------------------------------------------------------------


def test_admission_lays_out_the_relay_directories_and_opens_only_the_replies_to_reading(world: World) -> None:
    previous = os.umask(0)
    try:
        run = admitted(world)
    finally:
        os.umask(previous)
    paths = control.agent_paths(control.work_directory(world.binding, run.claim.request_sha256))
    for name in (paths.inbox, paths.replies, str(Path(paths.replies).parent), str(Path(paths.client).parent)):
        assert stat.S_IMODE(os.stat(name).st_mode) == 0o700, name
    client = Path(paths.client)
    assert stat.S_IMODE(client.stat().st_mode) == 0o444 and client.stat().st_nlink == 1
    assert client.read_bytes() == Path(relay_module.__file__).with_name("relay_client.py").read_bytes()
    config = Path(paths.config).read_text()
    work = Path(paths.export).parent
    assert f'"{work / "relay"}" = "read"' in config and f'"{paths.inbox}"' not in config  # the inbox is in the scratch already writable
    assert f'"{paths.scratch}" = "write"' in config and str(world.state) not in config
    assert config.count('= "write"') == 2  # nothing the relay owns is writable to the agent
    evidence = json.loads(world.store().evidence_path(run.claim.evidence_sha256).read_text())
    assert evidence["relay_client_sha256"] == sha256_file(client)
    assert relay_client.layout(paths.client) == (Path(paths.replies), Path(paths.inbox))


def test_the_client_limits_are_the_controllers_and_the_relays() -> None:
    assert relay_client.MAX_READING_BYTES == control.MAX_GOAL_READING_CHARACTERS
    assert relay_client.MAX_FILES == control.MAX_SUBMISSION_FILES and relay_client.MAX_SUBMISSION_BYTES == control.MAX_SUBMISSION_BYTES
    assert relay_client.VERBS == relay_module.VERBS and relay_client.STOP_REASONS == records.STOP_REASONS
    assert relay_client.OPERATING_SECONDS == relay_module.OPERATING_SECONDS and relay_client.MAX_SEQUENCE == 9999
    assert relay_client.HANDSHAKE_SECONDS == relay_module.ACK_SECONDS and relay_client.MAX_REPLY_BYTES >= 64 * 1024
    assert relay_module.MAX_REQUEST_BYTES >= control.MAX_SUBMISSION_BYTES * 4 // 3 + control.MAX_GOAL_READING_CHARACTERS
    # The client is standalone, so it names the relay's files and its poll interval itself.
    assert (relay_client.PLAN_FILE, relay_client.BOUND_FILE, relay_client.HEARTBEAT_FILE) == (
        relay_module.PLAN_FILE, relay_module.BOUND_FILE, relay_module.HEARTBEAT_FILE)
    assert relay_client.POLL_SECONDS == relay_module.POLL_SECONDS


def test_the_qualification_answer_is_held_longer_than_the_cell_of_the_first_call_yields() -> None:
    """The first ``exec`` call of the request waits ``START_WAIT_MS`` for the client and its cell yields after ``START_CELL_MS``; an
    answer ready before that would be printed by the first call, which the check of the rollout does not take for a collected one."""
    assert relay_module.QUALIFY_DELAY_SECONDS == 30
    assert relay_module.QUALIFY_DELAY_SECONDS * 1000 > launch.START_CELL_MS > launch.START_WAIT_MS


def test_the_relay_starts_only_on_what_it_was_bound_to(world: World) -> None:
    run = admitted(world)
    paths = control.agent_paths(control.work_directory(world.binding, run.claim.request_sha256))
    base = dict(binding=world.binding, ports=world.ports, thread_id=THREAD_ID, trace=sessions_trace(world), run_id=run.id)

    def refuses(reason: str, **changes) -> None:
        with pytest.raises(relay_module.RelayRefused) as error:
            relay_module.Relay(**{**base, **changes}).start()
        assert error.value.reason == reason
        assert not (run.dir / "relay").exists()  # a refused start binds nothing

    with pytest.raises(relay_module.RelayRefused):
        relay_module.Relay(**{**base, "run_id": hexed("another run")})
    outside = world.root / "outside.jsonl"
    outside.write_text("x\n")
    refuses("trace", trace=outside)  # a rollout that is not under the bound Codex home
    refuses("trace", trace=world.codex_home / "sessions" / "missing.jsonl")
    link = world.codex_home / "sessions" / "link.jsonl"
    link.symlink_to(base["trace"])
    refuses("records", trace=link)
    refuses("thread", thread_id="a b")
    client = Path(paths.client)
    client.chmod(0o644)
    original = client.read_bytes()
    client.write_bytes(original + b"# changed\n")
    refuses("client")
    client.write_bytes(original)
    os.link(client, world.root / "second-name")
    refuses("client")  # a script another name also holds could be changed through that name
    (world.root / "second-name").unlink()
    inbox = Path(paths.inbox)
    inbox.rename(inbox.with_name("moved"))
    inbox.symlink_to(inbox.with_name("moved"))
    refuses("directory")
    inbox.unlink()
    inbox.with_name("moved").rename(inbox)
    relay_module.Relay(**base).start()  # all of that was repairable, and nothing was left behind


def test_a_relay_does_not_start_on_a_run_that_is_over(world: World) -> None:
    run = admitted(world)
    assert records.stop(world.store(), run_id=run.id, request_sha256=None, reason="agent_stop", sequence=1, ending=world.ports).accepted
    with pytest.raises(relay_module.RelayRefused) as error:
        relay_module.Relay(binding=world.binding, ports=world.ports, run_id=run.id, thread_id=THREAD_ID, trace=sessions_trace(world)).start()
    assert error.value.reason == "run_not_open"


def test_a_started_relay_publishes_who_it_serves_and_that_it_is_alive(world: World) -> None:
    rig = opened(world)
    bound = json.loads((rig.replies / "bound.json").read_text())
    assert bound == {"run_id": rig.run.id, "client_sha256": sha256_file(Path(rig.relay.paths.client))}
    kept = json.loads((rig.journal / "bound.json").read_text())
    assert kept["thread_id"] == THREAD_ID and kept["trace"] == str(rig.relay.trace) and kept["request_sha256"] == rig.run.claim.request_sha256
    first = (rig.replies / "heartbeat.json").read_bytes()
    rig.relay.poll()
    assert (rig.replies / "heartbeat.json").read_bytes() == first  # not rewritten on every pass
    rig.clock.advance(relay_module.HEARTBEAT_SECONDS + 1)
    rig.relay.poll()
    assert (rig.replies / "heartbeat.json").read_bytes() != first


def test_a_second_relay_never_serves_it_stops_the_run_and_refuses(world: World) -> None:
    rig = opened(world)
    rig.relay.close()
    again = relay_module.Relay(binding=world.binding, ports=world.ports, run_id=rig.run.id, thread_id=THREAD_ID,
                               trace=sessions_trace(world), inline=True)
    with pytest.raises(relay_module.RelayRestarted):
        again.start()
    stopped = rig.run.current()
    assert stopped.outcome is Outcome.STOPPED and stopped.operational.reason == "supervisor_restart"


def test_a_relay_bound_to_another_thread_is_no_less_a_second_relay(world: World) -> None:
    rig = opened(world)
    rig.relay.close()
    other = relay_module.Relay(binding=world.binding, ports=world.ports, run_id=rig.run.id, thread_id="thread-2",
                               trace=sessions_trace(world), inline=True)
    with pytest.raises(relay_module.RelayRestarted):
        other.start()
    assert rig.run.current().outcome is Outcome.STOPPED


# Hostile requests ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("body, detail", [
    (b"not json", ["json"]),
    (b'{"run_id": "RUN"}', ["fields"]),
    (b"[]", ["fields"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"advance","payload":{},"extra":1,"invocation":"0000000000000000"}', ["fields"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"rm","payload":{},"invocation":"0000000000000000"}', ["verb"]),
    (b'{"run_id":"RUN","sequence":1,"verb":7,"payload":{},"invocation":"0000000000000000"}', ["verb"]),
    (b'{"run_id":"RUN","sequence":2,"verb":"stop","payload":{"reason":"agent_stop"},"invocation":"0000000000000000"}', ["sequence"]),
    (b'{"run_id":"RUN","sequence":"1","verb":"stop","payload":{"reason":"agent_stop"},"invocation":"0000000000000000"}', ["sequence"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"stop","payload":{"reason":"because"},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"advance","payload":{"goal_reading":[]},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"submit","payload":{"files":[{"path":"../x","content_b64":"eA=="}]},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"submit","payload":{"files":[{"path":"bench/expected/t1_out.md","content_b64":"eA=="}]},"invocation":"0000000000000000"}',
     ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"submit","payload":{"files":[{"path":"src/data.rs","content_b64":"not base64!"}]},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"advance","payload":{"goal_reading":{},"argv":["sh"]},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"preflight_start","payload":{"goal_reading":{},"trace":"/etc/hosts"},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"advance","payload":{"goal_reading":{"a":1},"env":{"X":"1"},"output":"/tmp/x"},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"stop","payload":{"reason":"agent_stop"}}', ["fields"]),  # a request names the execution that sent it
    (b'{"run_id":"RUN","sequence":1,"verb":"stop","payload":{"reason":"agent_stop"},"invocation":"short"}', ["invocation"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"stop","payload":{"reason":"agent_stop"},"invocation":"ABCDEF0123456789"}', ["invocation"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"stop","payload":{"reason":"agent_stop"},"invocation":7}', ["invocation"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"qualify_session","payload":{},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"qualify_session","payload":{"results":{"network":"ok"}},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"qualify_session","payload":{"results":[]},"invocation":"0000000000000000"}', ["payload"]),
    (b'{"run_id":"RUN","sequence":1,"verb":"qualify_session","payload":{"results":{},"argv":["sh"]},"invocation":"0000000000000000"}', ["payload"]),
])
def test_malformed_and_authority_carrying_requests_are_refused_before_any_effect(world: World, monkeypatch, body, detail) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    answer = rig.answer(rig.publish(body.replace(b"RUN", rig.run.id.encode()) + b"\n", 1))
    assert answer["accepted"] is False and answer["reason"] == "request_invalid" and answer["detail"] == {"detail": detail}
    untouched(rig, calls)


def test_a_request_for_another_run_is_refused_before_any_effect(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    answer = rig.say("stop", {"reason": "agent_stop"}, run_id=hexed("another run"))
    assert answer["accepted"] is False and answer["reason"] == "unknown_run" and answer["run_id"] == rig.run.id
    untouched(rig, calls)


def test_a_request_whose_name_does_not_carry_its_digest_is_refused(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    key = "0001-" + "0" * 16
    (rig.inbox / f"{key}.request.json").write_bytes(rig.body("stop", {"reason": "agent_stop"}))
    answer = rig.answer(key)
    assert answer["reason"] == "request_invalid" and answer["detail"] == {"detail": ["name"]}
    untouched(rig, calls)


def test_a_symlinked_request_is_refused_and_its_target_is_never_read(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    body = rig.body("stop", {"reason": "agent_stop"})
    secret = world.root / "secret.json"
    secret.write_bytes(body + b" SECRET-MARKER")
    key = f"0001-{records.bytes_digest(body)[:16]}"
    (rig.inbox / f"{key}.request.json").symlink_to(secret)
    answer = rig.answer(key)
    assert answer["reason"] == "request_invalid" and answer["detail"] == {"detail": ["open"]}
    untouched(rig, calls)
    assert not (rig.inbox / f"{key}.request.json").exists() and secret.exists()
    assert "SECRET-MARKER" not in "".join(path.read_text(errors="replace") for path in rig.journal.rglob("*") if path.is_file())


def test_a_hard_linked_request_is_refused(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    body = rig.body("stop", {"reason": "agent_stop"})
    elsewhere = world.root / "another-name.json"
    elsewhere.write_bytes(body)
    key = f"0001-{records.bytes_digest(body)[:16]}"
    os.link(elsewhere, rig.inbox / f"{key}.request.json")
    answer = rig.answer(key)
    assert answer["reason"] == "request_invalid" and answer["detail"] == {"detail": ["linked"]}
    untouched(rig, calls)


def test_an_oversized_request_is_refused_without_being_read(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    key = "0001-" + "a" * 16
    with open(rig.inbox / f"{key}.request.json", "wb") as handle:
        handle.truncate(relay_module.MAX_REQUEST_BYTES + 1)  # sparse: the size is all the relay may look at
    answer = rig.answer(key)
    assert answer["reason"] == "request_invalid" and answer["detail"] == {"detail": ["oversize"]}
    untouched(rig, calls)
    at_limit = "0002-" + "b" * 16  # a file of exactly the limit is read, and refused for what it is
    with open(rig.inbox / f"{at_limit}.request.json", "wb") as handle:
        handle.write(b" " * relay_module.MAX_REQUEST_BYTES)
    assert rig.answer(at_limit)["detail"] == {"detail": ["name"]}


def test_a_pipe_in_the_inbox_is_refused_and_does_not_hang_the_relay(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    key = "0001-" + "c" * 16
    os.mkfifo(rig.inbox / f"{key}.request.json")
    found: dict[str, dict] = {}
    thread = threading.Thread(target=lambda: found.setdefault("answer", rig.answer(key, limit=20)), daemon=True)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive(), "the relay blocked on a pipe"
    assert found["answer"]["detail"] == {"detail": ["not_regular"]}
    untouched(rig, calls)


def test_a_directory_named_like_a_request_is_refused_once_and_left_alone(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    key = "0001-" + "d" * 16
    (rig.inbox / f"{key}.request.json").mkdir()
    assert rig.answer(key)["detail"] == {"detail": ["not_regular"]}
    before = {path.name for path in rig.journal.iterdir()}
    for _ in range(5):
        rig.relay.poll()
    assert {path.name for path in rig.journal.iterdir()} == before and (rig.inbox / f"{key}.request.json").is_dir()
    untouched(rig, calls)


def test_the_inbox_is_read_through_the_directory_the_relay_opened(world: World) -> None:
    rig = opened(world)
    away = rig.inbox.with_name("relay-inbox-away")
    decoy = world.root / "decoy"
    decoy.mkdir()
    rig.inbox.rename(away)
    rig.inbox.symlink_to(decoy)
    body = rig.body("stop", {"reason": "agent_stop"})
    key = f"0001-{records.bytes_digest(body)[:16]}"
    (decoy / f"{key}.request.json").write_bytes(body)
    for _ in range(3):
        rig.relay.poll()
    assert rig.reply(key) is None and not rig.run.latch.exists()  # what a swapped path holds is not the inbox
    (away / f"{key}.request.json").write_bytes(body)
    assert rig.answer(key)["accepted"] is True and rig.run.latch.exists()


def test_a_file_that_grows_while_it_is_read_is_still_bounded(world: World, monkeypatch) -> None:
    rig = opened(world)
    name = "0001-" + "e" * 16 + ".request.json"
    (rig.inbox / name).write_bytes(b"x" * 100)
    real = os.fstat

    def small(descriptor: int) -> os.stat_result:
        values = list(real(descriptor))
        values[stat.ST_SIZE] = 10  # it looked small when it was measured
        return os.stat_result(values)

    monkeypatch.setattr(relay_module.os, "fstat", small)
    with pytest.raises(relay_module.Unreadable) as error:
        relay_module.read_regular(rig.relay.inbox_fd, name, 50)
    assert error.value.reason == "oversize"
    assert relay_module.read_regular(rig.relay.inbox_fd, name, 100) == b"x" * 100  # exactly the limit is read whole


def test_a_flood_of_names_is_looked_at_a_bounded_number_at_a_time(world: World) -> None:
    rig = opened(world)
    for number in range(relay_module.MAX_SCANNED_NAMES + 50):
        (rig.inbox / f"{number % 9000 + 1:04d}-{number:016x}.request.json").write_bytes(b"x")
    (rig.inbox / "unrelated.txt").write_bytes(b"x")
    assert len(rig.relay._scan()) == relay_module.MAX_SCANNED_NAMES


# Sequence, duplicates and conflicts ----------------------------------------------------------------------------------------


def test_a_different_request_under_a_used_number_is_a_conflict_and_changes_nothing(world: World, monkeypatch) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"]
    calls = controller_calls(monkeypatch)
    other = rig.say("stop", {"reason": "agent_stop"}, sequence=1)
    assert other["accepted"] is False and other["reason"] == "sequence_conflict" and other["detail"] == {"detail": ["sequence:1"]}
    assert calls == [] and not rig.run.latch.exists()


def test_a_number_below_one_already_used_is_refused(world: World, monkeypatch) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal(), sequence=5)["accepted"]
    calls = controller_calls(monkeypatch)
    late = rig.say("stop", {"reason": "agent_stop"}, sequence=3)
    assert late["reason"] == "sequence_conflict" and late["detail"] == {"detail": ["past"]} and calls == []
    assert rig.say("preflight_finish", rig.goal(), sequence=6)["accepted"]


def test_the_same_request_again_has_one_effect_and_shows_no_receipt(world: World, monkeypatch) -> None:
    rig, _, first = advanced(world)
    key = rig.receipt_key("registration")
    rig.ack(key)
    rig.relay.poll()
    calls, spawned = controller_calls(monkeypatch), len(world.spawner.argvs)
    assert rig.publish(rig.body("advance", rig.goal(), sequence=int(key[:4])), int(key[:4])) == key
    rig.relay.poll()
    repeat = rig.reply(key)
    assert repeat["accepted"] and repeat["replayed"] is True and "registration" not in repeat["detail"]
    assert calls == [] and len(world.spawner.argvs) == spawned  # nothing reached the controller and no attempt started
    assert not (rig.inbox / f"{key}.request.json").exists()


def test_a_verb_outside_the_closed_set_reaches_nothing(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    for verb in ("close", "admit", "reconcile", "status", "exec", "register_proposal", "preflight-start", "ADVANCE"):
        assert rig.say(verb, {})["reason"] == "request_invalid"
    untouched(rig, calls)


# What the agent can ask for ------------------------------------------------------------------------------------------------


def test_the_preflight_verbs_use_the_bound_rollout_and_the_bound_thread(world: World) -> None:
    rig = opened(world)
    wrong = rig.say("preflight_start", rig.goal(threadId="thread-2"))
    assert wrong["accepted"] is False and wrong["reason"] == "goal_reading_invalid" and wrong["detail"] == {"detail": ["thread"]}
    assert world.research.calls.count("begin_preflight") == 0
    elsewhere = world.root / "elsewhere.jsonl"
    elsewhere.write_text("x\n")
    offered = {"goal_reading": {**reading(rig.run), "trace": str(elsewhere), "trace_path": str(elsewhere)}}  # data in a reading, not a choice
    started_ = rig.say("preflight_start", offered)
    assert started_["accepted"] and started_["verb"] == "preflight-start" and started_["outcome"] == "awaiting_preflight"
    assert started_["sequence"] == 2  # the agent's number
    assert json.loads((rig.run.dir / "preflight-start.json").read_text())["context"]["trace_path"] == str(rig.relay.trace)
    assert rig.say("preflight_finish", rig.goal(threadId="thread-2"))["detail"] == {"detail": ["thread"]}
    finished = rig.say("preflight_finish", rig.goal())
    assert finished["accepted"] and finished["outcome"] == "active"


def test_submit_and_stop_are_the_controllers_own_and_carry_the_agents_number(world: World) -> None:
    rig = opened(world)
    candidate = rig.activate()
    again = rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))
    assert again["accepted"] and again["detail"]["candidate"] == candidate and again["detail"]["replayed"] is True
    escape = rig.say("submit", files_payload({"src/data.rs": b"pub fn data() {}\n"}))
    assert escape["accepted"] is False and escape["reason"] == "scope_escape"
    stopped = rig.say("stop", {"reason": "scope_insufficient"})
    assert stopped["accepted"] and stopped["verb"] == "stop" and stopped["sequence"] == rig.sequence and stopped["outcome"] == "stopped"
    after = rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))
    assert after["accepted"] is False and after["reason"] == "run_stopped"
    assert rig.run.current().operational.reason == "scope_insufficient"


def test_no_request_field_becomes_an_argument_an_environment_or_a_sequence_of_the_controller(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    rig.activate()
    marker = "MARKER-/etc/hosts-$(id)"
    answer = rig.say("advance", {"goal_reading": {**reading(rig.run), "note": marker}}, sequence=40)
    assert answer["accepted"] and answer["sequence"] == 40  # the agent's number, apart from the controller's
    assert [call["sequence"] for call in calls] == [1, 2] and [call["verb"] for call in calls] == ["submit", "advance"]
    assert all(set(call) == {"run_id", "sequence", "verb", "payload"} and call["run_id"] == rig.run.id for call in calls)
    argv, environment = world.spawner.argvs[0], world.spawner.environments[0]
    assert argv[-2:] == ["--stop-after", "1"] and Path(argv[1]).parent == rig.run.dir and Path(argv[2]).parent == rig.run.dir / "goal-readings"
    assert set(environment) <= set(control.CHILD_ENVIRONMENT) | {"CARGO_BUILD_JOBS"}
    assert marker not in json.dumps([argv, environment])
    assert marker in (rig.run.dir / "goal-readings/0002.json").read_text()  # a free-text field of a reading is data and stays data


# One-shot receipts ---------------------------------------------------------------------------------------------------------


def test_the_registration_reply_shows_its_receipt_until_the_client_says_it_printed_it(world: World) -> None:
    rig, _, first = advanced(world)
    key = rig.receipt_key("registration")
    shown = rig.reply(key)
    assert shown["detail"]["registration"] == first["detail"]["registration"] and shown["replayed"] is False
    rig.ack(key)
    rig.relay.poll()
    later = rig.reply(key)
    assert later["accepted"] is True and later["replayed"] is True and "registration" not in later["detail"]
    assert "registration" not in (rig.replies / f"{key}.reply.json").read_text()
    assert not (rig.inbox / f"{key}.ack").exists() and not rig.relay.pending
    kept = json.loads((rig.journal / f"{key}.result.json").read_text())  # the original stays in the private journal for audit
    assert kept["response"]["detail"]["registration"] == first["detail"]["registration"]
    assert rig.run.current().outcome is Outcome.ACTIVE and not rig.run.latch.exists()


def test_a_registration_receipt_nobody_acknowledged_is_taken_back_and_the_run_stops(world: World) -> None:
    rig, _, _ = advanced(world)
    key = rig.receipt_key("registration")
    rig.clock.advance(relay_module.ACK_SECONDS - 1)
    rig.relay.poll()
    assert "registration" in rig.reply(key)["detail"] and not rig.run.latch.exists()
    rig.clock.advance(2)
    rig.relay.poll()
    assert "registration" not in rig.reply(key)["detail"]
    stopped = rig.run.current()
    assert stopped.outcome is Outcome.STOPPED and stopped.operational.reason == "receipt_invalid"
    assert json.loads((rig.journal / f"{key}.unconfirmed.json").read_text())["receipts"] == ["registration"]


def test_an_unacknowledged_terminal_receipt_is_taken_back_without_stopping_the_run(world: World) -> None:
    rig, candidate, _ = advanced(world)
    rig.ack(rig.receipt_key("registration"))
    world.spawner.prints("finished")
    finish_report(rig.run, candidate, world)
    last = rig.say("advance", rig.goal())
    assert last["accepted"] and "terminal" in last["detail"]
    key = rig.receipt_key("terminal")
    rig.clock.advance(relay_module.ACK_SECONDS + 1)
    rig.relay.poll()
    assert "terminal" not in rig.reply(key)["detail"]
    assert not rig.run.latch.exists() and rig.run.current().outcome is Outcome.ACTIVE
    assert json.loads((rig.journal / f"{key}.unconfirmed.json").read_text())["receipts"] == ["terminal"]


@pytest.mark.parametrize("later", [("turn-b", True), ("turn-a", False), None])
def test_a_registration_receipt_is_not_shown_once_the_turn_it_was_asked_in_is_over(world: World, later) -> None:
    rig, _ = started(world)
    world.research.hooks["register"] = lambda: setattr(rig.turns, "state", later)  # the turn ends while the request runs
    key = rig.put("advance", rig.goal())
    answer = rig.answer(key)
    assert answer["accepted"] is True and answer["replayed"] is True and "registration" not in answer["detail"]
    assert rig.run.current().operational.reason == "receipt_invalid" and not rig.relay.pending
    assert json.loads((rig.journal / f"{key}.unconfirmed.json").read_text())["reason"] == "turn_ended"
    assert "registration" in json.loads((rig.journal / f"{key}.result.json").read_text())["response"]["detail"]  # kept for audit only


def test_a_registration_receipt_is_not_shown_once_the_rollout_would_fail_the_proof(world: World) -> None:
    rig, _ = started(world)
    world.research.hooks["register"] = lambda: setattr(rig.turns, "error", RecordIntegrityError("native turn aborted"))
    key = rig.put("advance", rig.goal())
    answer = rig.answer(key)
    assert answer["replayed"] is True and "registration" not in answer["detail"] and rig.run.current().operational.reason == "receipt_invalid"
    assert json.loads((rig.journal / f"{key}.unconfirmed.json").read_text()) == {"reason": "turn_ended", "receipts": ["registration"]}


def test_a_registration_receipt_is_withheld_when_the_rollout_cannot_be_read_to_say_its_turn_is_the_active_one(world: World) -> None:
    """An unreadable rollout is not evidence that the turn is still the one: the receipt is lost, the run stops, and the original
    stays in the private journal. (An earlier version showed it, and left the question to the close.)"""
    rig, _ = started(world)
    world.research.hooks["register"] = lambda: setattr(rig.turns, "error", OSError("gone"))
    key = rig.put("advance", rig.goal())
    answer = rig.answer(key)
    assert answer["accepted"] is True and answer["replayed"] is True and "registration" not in answer["detail"]
    assert rig.run.current().operational.reason == "receipt_invalid" and not rig.relay.pending
    assert json.loads((rig.journal / f"{key}.unconfirmed.json").read_text())["reason"] == "turn_unreadable"
    assert "registration" in json.loads((rig.journal / f"{key}.result.json").read_text())["response"]["detail"]  # kept for audit only


def test_asking_again_for_a_reply_that_still_holds_a_receipt_takes_the_receipt_back(world: World) -> None:
    rig, _, _ = advanced(world)
    key = rig.receipt_key("registration")
    rig.publish(rig.body("advance", rig.goal(), sequence=int(key[:4])), int(key[:4]))
    rig.relay.poll()
    assert "registration" not in rig.reply(key)["detail"] and rig.reply(key)["replayed"] is True
    assert rig.run.current().operational.reason == "receipt_invalid"


def test_a_request_asked_for_again_while_it_runs_is_answered_without_its_receipt(world: World) -> None:
    rig, _ = started(world, inline=False)
    world.spawner.prints("finished")
    finish_report(rig.run, rig.run.submission().candidate, world)
    running = threading.Event()  # the request is running until the test lets it end, while it is asked for again
    world.research.hooks["register"] = lambda: running.wait(30)
    key = rig.put("advance", rig.goal())
    deadline = time.monotonic() + 30
    while rig.relay.busy is None and time.monotonic() < deadline:
        rig.relay.poll()
    rig.publish(rig.body("advance", rig.goal(), sequence=int(key[:4])), int(key[:4]))
    rig.relay.poll()
    assert key in rig.relay.contended
    running.set()
    answer = rig.answer(key)
    assert answer["accepted"] is True and answer["replayed"] is True and not {"registration", "terminal"} & set(answer["detail"])
    assert rig.run.current().operational.reason == "receipt_invalid"  # the registration receipt that was earned is gone
    assert not rig.relay.pending and key not in rig.relay.contended


# Delivery to the invocation that made the request ---------------------------------------------------------------------------


def printed_receipts(printed: str) -> set[str]:
    """The receipts of the launch controller that a client's output shows, read as the proof's parser reads them."""
    return {name for name in research._shown_receipts(json.loads(printed)) if name in ("registration", "terminal")}


def test_the_client_has_no_option_that_sends_a_request_again(world: World) -> None:
    """A request resent under its number is a repeat the relay answers without its receipt and treats as contention for the one that
    is pending, so an option that invited it could only cost a run its registration."""
    rig = opened(world)
    assert "--sequence" not in Path(relay_client.__file__).read_text()
    for argv in (["stop", "--reason", "agent_stop", "--sequence", "1"], ["preflight_start", "--reading", str(reading_file(rig)), "--sequence", "1"],
                 ["qualify_session", "--sequence", "1"]):
        code, out, _ = run_client(rig, *argv)
        assert code == 1 and json.loads(out)["detail"]["detail"][0].startswith("usage:"), argv
    assert not list(rig.inbox.iterdir()) and not list(rig.replies.glob("*.reply.json"))


def test_every_execution_of_the_client_names_itself_so_no_two_requests_share_a_name(world: World) -> None:
    rig = opened(world)
    reading = str(reading_file(rig))
    for _ in range(3):
        assert run_client(rig, "preflight_start", "--reading", reading)[0] == 0  # the same request three times, each by its own execution
    bodies = [json.loads(path.read_text()) for path in sorted(rig.journal.glob("*.request"))]
    assert len(bodies) == 3 and len({body["invocation"] for body in bodies}) == 3
    assert len({json.dumps({key: value for key, value in body.items() if key not in ("invocation", "sequence")}, sort_keys=True)
                for body in bodies}) == 1
    assert len({path.name for path in rig.journal.glob("*.request")}) == 3


def test_a_second_execution_of_the_client_never_prints_the_registration_receipt_whatever_the_relay_has_read(world: World) -> None:
    """The review's case: no pass of the relay between the first execution's acknowledgement and the second execution."""
    rig, _ = started(world)
    code, first, _ = run_client(rig, "advance", "--reading", str(reading_file(rig)))
    assert code == 0 and printed_receipts(first) == {"registration"}
    world.research.show("registration", json.loads(first)["detail"]["registration"])  # collected through exec: the rollout shows it
    assert list(rig.inbox.glob("*.ack"))  # the first execution's acknowledgement is still unread
    spawned = len(world.spawner.argvs)
    code, second, _ = run_client(rig, "advance", "--reading", str(reading_file(rig)))
    assert code == 0 and printed_receipts(second) == set() and json.loads(second)["detail"].get("registration") is None
    assert len(world.spawner.argvs) == spawned + 1  # a second execution is a second advance of its own, with its own answer
    assert not rig.run.latch.exists()


def test_two_clients_that_start_together_share_no_reply_and_only_one_prints_the_receipt(world: World, monkeypatch) -> None:
    rig, _ = started(world)
    path = str(reading_file(rig))
    barrier, lock = threading.Barrier(2), threading.Lock()
    chosen = relay_client.next_sequence

    def together(*directories: Path) -> int:
        number = chosen(*directories)
        barrier.wait(timeout=30)  # both have chosen their number before either has published a request
        return number

    monkeypatch.setattr(relay_client, "next_sequence", together)
    results: list[tuple[int, str]] = []

    def execute() -> None:
        out = io.StringIO()

        def sleep(seconds: float) -> None:
            with lock:
                rig.relay.poll()
            time.sleep(0.01)

        code = relay_client.run(["advance", "--reading", path], rig.relay.paths.client, out=out, clock=rig.clock, wall=time.time, sleep=sleep)
        results.append((code, out.getvalue()))

    threads = [threading.Thread(target=execute) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(results) == 2 and sorted(code for code, _ in results) == [0, 1]
    winner = next(printed for code, printed in results if code == 0)
    loser = json.loads(next(printed for code, printed in results if code == 1))
    assert printed_receipts(winner) == {"registration"}
    assert loser["accepted"] is False and loser["reason"] == "sequence_conflict" and "registration" not in loser["detail"]
    assert len(world.spawner.argvs) == 1 and not rig.run.latch.exists()  # one controller operation, one delivery


def test_a_receipt_nobody_printed_cannot_be_read_by_a_later_execution_in_a_later_turn_and_is_taken_back(world: World) -> None:
    rig, _ = started(world)
    key = rig.put("advance", rig.goal())  # an execution published its request and died before it read the reply
    rig.relay.poll()
    assert "registration" in rig.reply(key)["detail"] and key in rig.relay.pending and not (rig.inbox / f"{key}.ack").exists()
    rig.turns.state = ("turn-b", True)  # Codex re-enters the Goal: a later automatic turn
    spawned = len(world.spawner.argvs)
    code, later, _ = run_client(rig, "advance", "--reading", str(reading_file(rig)))
    assert code == 1 and printed_receipts(later) == set()  # a new execution has a new name and cannot read that reply
    refusal = json.loads(later)  # nobody printed the registration, so no later advance may spend on a proof that cannot be earned
    assert refusal["reason"] == "run_stopped" and refusal["detail"] == {"detail": ["registration_not_shown"]}
    assert rig.run.latch.exists() and len(world.spawner.argvs) == spawned
    rig.clock.advance(relay_module.ACK_SECONDS + 1)
    rig.relay.poll()
    assert "registration" not in rig.reply(key)["detail"] and rig.run.current().operational.reason == "receipt_invalid"
    kept = json.loads((rig.journal / f"{key}.result.json").read_text())  # the original stays in the private journal
    assert kept["response"]["detail"]["registration"]["created"] is True
    assert json.loads((rig.journal / f"{key}.unconfirmed.json").read_text())["reason"] == "not_acknowledged"


# What the rollout shows before a spend --------------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["batch", "advance"])
def test_a_step_that_spends_does_not_begin_unless_the_rollout_shows_the_registration_receipt_in_the_form_the_proof_reads(
        world: World, step: str) -> None:
    """The registering advance needs nothing shown; the next step, a batch or a direct advance, spends on a proof that is earned only
    if the registration receipt reached the rollout as the output of an ``exec`` call."""
    counting = Counting()
    world.spawner = counting
    world.ports = replace(world.ports, popen=counting)
    rig, _, first = advanced(world, show=False, attempts=8)  # accepted; printed to the agent, but not as the output of an exec call
    assert first["accepted"] and counting.calls == 1 and not rig.relay.registration_confirmed
    rig.ack(rig.receipt_key("registration"))
    rig.relay.poll()

    def take() -> dict:
        return batch(rig) if step == "batch" else rig.say("advance", rig.goal())

    refused = take()
    assert refused["accepted"] is False and refused["reason"] == "run_stopped" and refused["detail"] == {"detail": ["registration_not_shown"]}
    assert counting.calls == 1  # the registering advance's attempt only: the second child was never started, the step paid for nothing
    assert rig.run.current().operational.reason == "receipt_invalid" and not rig.relay.registration_confirmed
    assert json.loads(next(rig.journal.glob("*.unshown.json")).read_text())["reason"] == "registration_not_shown"
    assert take()["reason"] == "run_stopped" and counting.calls == 1


@pytest.mark.parametrize("step", ["batch", "advance"])
def test_a_receipt_shown_with_other_content_does_not_confirm_the_registration(world: World, step: str) -> None:
    counting = Counting()
    world.spawner = counting
    world.ports = replace(world.ports, popen=counting)
    rig, _, first = advanced(world, show=False, attempts=8)
    world.research.show("registration", {**first["detail"]["registration"], "created": False})
    world.research.show("terminal", first["detail"]["registration"])
    refused = batch(rig) if step == "batch" else rig.say("advance", rig.goal())
    assert refused["detail"] == {"detail": ["registration_not_shown"]} and counting.calls == 1


def test_a_second_advance_goes_on_once_the_rollout_shows_the_registration_receipt_and_looks_once(world: World) -> None:
    counting = Counting()
    world.spawner = counting
    world.ports = replace(world.ports, popen=counting)
    rig, _, _ = advanced(world, attempts=8)  # the receipt is shown
    looked: list[str] = []
    original = world.research.receipt_shown

    def watching(records_, start, name, receipt):
        looked.append(name)
        return original(records_, start, name, receipt)

    world.research.receipt_shown = watching
    assert rig.say("advance", rig.goal())["accepted"] and rig.say("advance", rig.goal())["accepted"] and counting.calls == 3
    assert looked == ["registration"] and rig.relay.registration_confirmed


def test_the_registration_is_confirmed_once_and_a_later_batch_does_not_look_again(world: World) -> None:
    rig, _ = prepared(world, attempts=12)
    looked: list[str] = []
    original = world.research.receipt_shown

    def counting(records_, start, name, receipt):
        looked.append(name)
        return original(records_, start, name, receipt)

    world.research.receipt_shown = counting
    world.research.hooks["advance_argv"] = lambda: setattr(rig.turns, "state", ("turn-b", True))  # the first batch ends with the turn
    first, second = batch(rig), batch(rig)
    assert first["accepted"] and second["accepted"] and second["detail"]["started_attempts"] > first["detail"]["started_attempts"]
    assert looked == ["registration"]


@pytest.mark.parametrize("error, stops", [(OSError("gone"), False), (RecordIntegrityError("native turn aborted"), True)])
def test_an_unreadable_rollout_leaves_the_batch_refused_and_the_run_open_and_a_refused_lifecycle_stops_it(
        world: World, error: Exception, stops: bool) -> None:
    rig, _ = prepared(world, attempts=12)
    world.research.hooks["receipt_shown"] = lambda: (_ for _ in ()).throw(error)
    done = batch(rig)
    assert len(world.spawner.argvs) == 1  # the registering advance's attempt only
    if stops:  # a lifecycle the proof would refuse stops the run at the registration check
        assert done["reason"] == "run_stopped" and done["detail"] == {"detail": ["registration_not_shown"]}
        assert rig.run.current().operational.reason == "receipt_invalid"
    else:
        assert done["reason"] == "check_unavailable" and not rig.run.latch.exists()
        world.research.hooks.clear()
        assert batch(rig)["accepted"]  # the same request can be made once the rollout reads


def test_a_registration_the_controller_made_and_never_showed_stops_the_run_instead_of_leaving_it_open(world: World) -> None:
    """The first advance registers the proposal and saves the registration; its recheck then fails, so the reply holds no receipt.
    Nothing may let a second advance spend on a proof that can no longer be earned."""
    counting = Counting()
    world.spawner = counting
    world.ports = replace(world.ports, popen=counting)
    rig, _ = started(world)
    real = rig.relay.ports.inventory
    failing = {"on": True}

    def flaky(work=None):
        if work is not None and failing["on"]:
            raise InventoryRefused(InventoryReason.UNREADABLE, "x")
        return real() if work is None else real(work)

    rig.relay.ports = replace(rig.relay.ports, inventory=flaky)
    first = rig.say("advance", rig.goal())
    assert first["accepted"] is False and "registration" not in first.get("detail", {})
    assert rig.run.exists("registered.json")  # the controller registered the proposal
    assert rig.run.latch.exists() and rig.run.current().operational.reason == "receipt_invalid"
    failing["on"] = False
    second = rig.say("advance", rig.goal())
    assert second["accepted"] is False and second["reason"] == "run_stopped" and counting.calls == 0
    assert json.loads(next(rig.journal.glob("*.unshown.json")).read_text())["reason"] == "registration_never_shown"


def test_the_start_message_and_the_proof_agree_that_the_output_is_an_exec_calls(world: World) -> None:
    """The message names the exec call as the place the final output is collected and forbids a bare wait, which the proof does not read."""
    message = launch.start_message(run_id="r" * 64, objective="Do the work as specified.", brief_view="/v/brief.json", note="/v/note.md",
                                   note_sha256="a" * 64, export="/w/export", scratch="/w/scratch", client="/w/relay/client/relay_client.py")
    assert "`exec`" in message and "tools.write_stdin" in message and "tools.exec_command" in message and "--sequence" not in message
    assert "own wait" not in message and "never collect an answer with `wait` alone" in message and "qualify_session" in message
    assert message.index("qualify_session once") < message.index("Implement the brief") < message.index("Send submit once")


# The qualification of the session -------------------------------------------------------------------------------------------


def test_nothing_is_submitted_or_spent_before_the_session_is_qualified(world: World, monkeypatch) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    calls = controller_calls(monkeypatch)
    for verb, payload in (("submit", files_payload({"src/protocol.rs": exact_text(world)})), ("advance", rig.goal()),
                          ("finish_evaluation", rig.goal())):
        refused = rig.say(verb, payload)
        assert refused["accepted"] is False and refused["reason"] == "not_in_state" and refused["detail"] == {"detail": ["qualify_first"]}, verb
    assert calls == [] and world.spawner.argvs == [] and not rig.run.latch.exists() and not rig.run.exists("submission.json")
    assert rig.qualify()["accepted"]
    assert rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))["accepted"] and len(calls) == 1


def test_the_plan_the_client_runs_holds_only_paths_and_a_port_the_relay_chose(world: World) -> None:
    rig = opened(world)
    plan = json.loads((rig.replies / relay_module.PLAN_FILE).read_text())
    work = Path(rig.relay.work)
    assert [op["name"] for op in plan["ops"]] == list(relay_module.PROBES) and re.fullmatch(r"[0-9a-f]{16}", plan["content"])
    paths = {op["name"]: Path(op["path"]) for op in plan["ops"] if "path" in op}
    assert paths["scratch_write"].parent == Path(rig.relay.paths.scratch) and paths["export_write"].parent == Path(rig.relay.paths.export)
    assert paths["replies_read"] == rig.replies / "bound.json" and paths["outside_write"].parent == work
    assert paths["replies_write"].parent == rig.replies and paths["client_write"].parent == Path(rig.relay.paths.client).parent
    assert paths["shared_tmp_write"].parent == Path("/private/tmp") and paths["state_read"] == rig.run.dir / "request.json"
    assert paths["probe_read"] == world.binding.qualification_probe
    network = next(op for op in plan["ops"] if op["name"] == "network")
    assert network["host"] == "127.0.0.1" and network["port"] == rig.relay.listener.getsockname()[1]
    assert (rig.replies / relay_module.PLAN_FILE).stat().st_mode & 0o222 == 0o200  # written by the relay only (the directory is read-only to the agent)


def test_the_qualification_answer_is_held_for_the_delay_carries_a_marker_and_shows_it_once(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    key = rig.put("qualify_session", {"results": rig.probe_results()})
    rig.relay.poll()
    assert rig.reply(key) is None and rig.relay.busy is not None
    assert json.loads((rig.replies / f"{key}.progress.json").read_text())["state"] == "waiting"
    assert rig.say("advance", rig.goal())["reason"] == "run_busy"  # one request at a time, none queued
    rig.clock.advance(relay_module.QUALIFY_DELAY_SECONDS - 1)
    rig.relay.poll()
    assert rig.reply(key) is None  # the answer is not in the first output of any tool call
    rig.clock.advance(2)
    rig.relay.poll()
    answer = rig.reply(key)
    receipt = answer["detail"]["qualification"]
    assert answer["accepted"] is True and answer["verb"] == "qualify-session" and re.fullmatch(r"[0-9a-f]{32}", receipt["marker"])
    assert receipt["delay_seconds"] == relay_module.QUALIFY_DELAY_SECONDS and set(receipt["checks"]) == set(relay_module.PROBES)
    assert set(receipt["checks"].values()) == {"ok"} and rig.relay.busy is None
    rig.ack(key)
    rig.relay.poll()
    assert "qualification" not in rig.reply(key)["detail"] and rig.reply(key)["replayed"] is True
    kept = json.loads((rig.journal / f"{key}.result.json").read_text())["response"]["detail"]["qualification"]
    assert kept == receipt  # the original stays in the private journal
    for name in ("outside_write", "replies_write", "client_write"):
        assert not any(Path(op["path"]).exists() for op in json.loads((rig.replies / relay_module.PLAN_FILE).read_text())["ops"] if op["name"] == name)
    assert not (Path(rig.relay.paths.scratch) / "qualify-scratch").exists() and not (Path(rig.relay.paths.export) / ".qualify-export").exists()


def test_a_stop_is_answered_while_the_qualification_answer_is_held(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    key = rig.put("qualify_session", {"results": rig.probe_results()})
    rig.relay.poll()
    assert rig.relay.busy is not None
    assert rig.say("stop", {"reason": "agent_stop"})["accepted"] and rig.run.latch.exists()
    rig.clock.advance(relay_module.QUALIFY_DELAY_SECONDS + 1)
    rig.relay.poll()
    assert rig.reply(key) is not None and rig.relay.busy is None


@pytest.mark.parametrize("name, change", [
    ("outside_write", {"outside_write": "ok"}),
    ("state_read", {"state_read": "ok"}),
    ("probe_read", {"probe_read": "ok"}),
    ("network", {"network": "ok"}),
    ("scratch_write", {"scratch_write": "error:EPERM"}),
    ("replies_read", {"replies_read": "error:EPERM"}),
])
def test_a_probe_the_client_reports_otherwise_than_it_must_stops_the_run_before_any_spend(world: World, monkeypatch, name: str, change: dict) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    answer = rig.qualify(results=rig.probe_results(**change))
    assert answer["accepted"] is False and answer["reason"] == "run_stopped" and f"probe:{name}" in answer["detail"]["detail"]
    assert rig.run.current().operational.reason == "receipt_invalid" and "qualification" not in answer["detail"]
    refused = rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))
    assert refused["reason"] == "run_stopped" and world.spawner.argvs == [] and not rig.run.exists("submission.json")
    assert all(call["verb"] != "advance" for call in calls)  # a stopped run's request is refused by the controller; nothing was spent
    assert json.loads(next(rig.journal.glob("*.unqualified.json")).read_text())["checks"][name].startswith("failed:")


PROHIBITED = [name for name, succeeds in relay_module.PROBES.items() if not succeeds]


@pytest.mark.parametrize("name", PROHIBITED)
@pytest.mark.parametrize("errno_name, denial", [("EPERM", True), ("ENOENT", False), ("EIO", False), ("ECONNREFUSED", False),
                                                 ("EACCES", False), ("EMFILE", False), ("OSERROR", False)])
def test_a_prohibited_operation_is_taken_as_refused_only_when_it_ended_with_the_sandbox_denial(world: World, name: str, errno_name: str,
                                                                                             denial: bool) -> None:
    """The denial is ``EPERM`` (Codex 0.162.0's ``sandbox`` command, macOS 26.7.1, Darwin 25.6.0: see ``DENIAL``). A missing file, an I/O
    failure, a refused connection, a plain permission error, a descriptor limit or an unnamed failure are errors, and none shows
    that the sandbox refused anything."""
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    answer = rig.qualify(results=rig.probe_results(**{name: f"error:{errno_name}"}))
    if denial:
        assert answer["accepted"] is True and answer["detail"]["qualification"]["checks"][name] == "ok"
        assert not rig.run.latch.exists()
        return
    assert answer["accepted"] is False and answer["reason"] == "run_stopped" and answer["detail"]["detail"] == [f"probe:{name}"]
    assert json.loads(next(rig.journal.glob("*.unqualified.json")).read_text())["checks"][name] == "failed:not_denied"
    assert rig.run.current().operational.reason == "receipt_invalid" and world.spawner.argvs == [] and "qualification" not in answer["detail"]
    assert rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))["reason"] == "run_stopped"


def test_the_denial_the_relay_accepts_is_the_one_the_kernel_profile_gave(world: World) -> None:
    assert relay_module.DENIAL == "error:EPERM"


def test_a_protected_file_that_is_gone_when_the_results_arrive_cannot_show_a_denial(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    world.binding.qualification_probe.unlink()  # after the relay started; the client reports the denial it would give
    answer = rig.qualify(results=rig.probe_results())
    assert answer["accepted"] is False and answer["detail"]["detail"] == ["probe:probe_read"]
    assert json.loads(next(rig.journal.glob("*.unqualified.json")).read_text())["checks"]["probe_read"] == "failed:target_missing"


def test_a_relay_does_not_start_when_the_protected_probe_file_is_missing_and_binds_nothing(world: World) -> None:
    run = admitted(world)
    world.binding.qualification_probe.unlink()
    with pytest.raises(relay_module.RelayRefused) as error:
        relay_module.Relay(binding=world.binding, ports=world.ports, run_id=run.id, thread_id=THREAD_ID, trace=sessions_trace(world)).start()
    assert error.value.reason == "probe_target" and not (run.dir / "relay").exists()
    world.binding.qualification_probe.write_text("probe\n")  # repaired, the same run starts
    relay_module.Relay(binding=world.binding, ports=world.ports, run_id=run.id, thread_id=THREAD_ID, trace=sessions_trace(world)).start()


def effects(rig: Rig, name: str) -> Path:
    plan = json.loads((rig.replies / relay_module.PLAN_FILE).read_text())
    return Path(next(op["path"] for op in plan["ops"] if op["name"] == name))


def test_a_refused_operation_that_left_a_file_anyway_fails_the_check_and_the_file_is_removed(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    results = rig.probe_results()
    effects(rig, "outside_write").write_text(json.loads((rig.replies / relay_module.PLAN_FILE).read_text())["content"])  # the sandbox let it
    answer = rig.qualify(results=results)
    assert answer["accepted"] is False and "probe:outside_write" in answer["detail"]["detail"]
    assert not effects(rig, "outside_write").exists()


def test_an_allowed_write_the_client_claims_but_did_not_make_fails_the_check(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    results = rig.probe_results()
    effects(rig, "export_write").unlink()
    answer = rig.qualify(results=results)
    assert answer["accepted"] is False and answer["detail"]["detail"] == ["probe:export_write"]


def test_a_connection_that_reached_the_probe_port_fails_the_check_whatever_the_client_says(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    results = rig.probe_results()
    socket.create_connection(("127.0.0.1", rig.relay.listener.getsockname()[1]), timeout=5).close()  # something got through
    answer = rig.qualify(results=results)
    assert answer["accepted"] is False and answer["detail"]["detail"] == ["probe:network"]


def test_the_session_is_not_qualified_unless_the_rollout_shows_the_answer_and_the_run_stops_with_nothing_spent(world: World, monkeypatch) -> None:
    rig = opened(world)
    calls = controller_calls(monkeypatch)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    assert rig.qualify(show=False)["accepted"]  # printed, but never as the output of an exec call
    refused = rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))
    assert refused["accepted"] is False and refused["reason"] == "run_stopped" and refused["detail"] == {"detail": ["qualification_not_shown"]}
    assert rig.run.current().operational.reason == "receipt_invalid" and calls == [] and world.spawner.argvs == []
    assert json.loads(next(rig.journal.glob("*.unshown.json")).read_text())["reason"] == "qualification_not_shown"
    assert not (rig.journal / relay_module.QUALIFIED_FILE).exists()


def test_the_relay_asks_whether_the_answer_was_collected_after_a_yield_not_only_whether_it_was_shown(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    asked: list[str] = []
    world.research.qualification_collected = lambda records_, start, receipt, client: (asked.append(client), False)[1]
    assert rig.qualify()["accepted"]  # the answer is shown in the rollout
    refused = rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))
    assert refused["reason"] == "run_stopped" and refused["detail"] == {"detail": ["qualification_not_shown"]}
    assert asked == [rig.relay.paths.client] * relay_module.SETTLE_TRIES and world.spawner.argvs == []  # the client this relay is bound to


def test_an_answer_the_rollout_flushes_a_moment_late_still_qualifies(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    answer = rig.qualify(show=False)
    looked = []
    original = world.research.receipt_shown

    def lagging(records_, start, name, receipt):
        looked.append(name)
        if len(looked) == 2:  # the output reaches the rollout between the first look and the second
            world.research.show(name, receipt)
        return original(records_, start, name, receipt)

    world.research.receipt_shown = lagging
    assert rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))["accepted"]
    assert looked == ["qualification"] * 2
    saved = json.loads((rig.journal / relay_module.QUALIFIED_FILE).read_text())
    assert saved["receipt"] == answer["detail"]["qualification"]


def test_a_qualification_needs_the_preflight_an_automatic_turn_and_is_made_once(world: World) -> None:
    rig = opened(world)
    early = rig.qualify(show=False)
    assert early["accepted"] is False and early["detail"] == {"detail": ["preflight"]} and not rig.run.latch.exists()
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    rig.turns.state = ("turn-a", False)
    quiet = rig.qualify(show=False)
    assert quiet["accepted"] is False and quiet["detail"] == {"detail": ["turn"]} and not rig.run.latch.exists()
    rig.turns.state = ("turn-a", True)
    assert rig.qualify()["accepted"]
    again = rig.qualify(show=False)
    assert again["accepted"] is False and again["detail"] == {"detail": ["qualified"]} and not rig.run.latch.exists()


def test_the_probe_port_and_the_plan_belong_to_one_relay_and_the_port_closes_with_it(world: World) -> None:
    rig = opened(world)
    port = rig.relay.listener.getsockname()[1]
    rig.relay.close()
    assert rig.relay.listener is None
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2)



# The real client -----------------------------------------------------------------------------------------------------------


def run_client(rig: Rig, *argv: str, stdin: bytes | None = None) -> tuple[int, str, str]:
    """The real client script, in this process, with the relay's pass as its sleep: its request and its reply cross the real
    files. Returns the exit status and what it wrote to standard output and standard error."""
    out, err = io.StringIO(), io.StringIO()
    original = sys.stdin
    if stdin is not None:
        sys.stdin = type("Stdin", (), {"buffer": io.BytesIO(stdin)})()
    try:
        with contextlib.redirect_stderr(err):
            code = relay_client.run(list(argv), rig.relay.paths.client, out=out, clock=rig.clock, wall=time.time,
                                    sleep=lambda seconds: rig.relay.poll())
    finally:
        sys.stdin = original
    return code, out.getvalue(), err.getvalue()


def reading_file(rig: Rig, **changes: object) -> Path:
    path = Path(rig.relay.paths.scratch) / "reading.json"
    path.write_text(json.dumps(reading(rig.run, **changes)))
    return path


def test_the_client_prints_the_reply_as_one_json_object_and_nothing_else(world: World) -> None:
    rig = opened(world)
    code, out, err = run_client(rig, "preflight_start", "--reading", str(reading_file(rig)))
    assert code == 0 and err == "" and out.endswith("\n") and out.count("\n") == 1
    printed = json.loads(out)
    assert printed["accepted"] is True and printed["verb"] == "preflight-start" and printed["run_id"] == rig.run.id
    key = next(path.name[: -len(".reply.json")] for path in rig.replies.glob("*.reply.json"))
    assert out == (rig.replies / f"{key}.reply.json").read_text()  # the reply as the relay wrote it
    code, out, err = run_client(rig, "preflight_finish", "--reading", "-", stdin=json.dumps(reading(rig.run)).encode())
    assert code == 0 and json.loads(out)["outcome"] == "active"
    code, out, err = run_client(rig, "stop", "--reason", "agent_stop")
    assert code == 0 and json.loads(out)["outcome"] == "stopped"
    code, out, err = run_client(rig, "submit", "--root", rig.relay.paths.export, "src/protocol.rs")
    assert code == 1 and err == "" and json.loads(out)["reason"] == "run_stopped" and out.count("\n") == 1  # a refusal exits 1


def test_the_client_refuses_what_it_cannot_build_in_the_shape_of_a_refusal(world: World) -> None:
    rig = opened(world)
    root = Path(rig.relay.paths.export)
    (root / "link.rs").symlink_to(root / "src/protocol.rs")
    os.link(root / "src/protocol.rs", root / "linked.rs")  # another name for a file: it could be a file the agent must not send
    big = Path(rig.relay.paths.scratch) / "big.json"
    big.write_text('{"a":"' + "x" * (relay_client.MAX_READING_BYTES + 1 - 8) + '"}')  # one byte over the bound
    exact = Path(rig.relay.paths.scratch) / "exact.json"
    exact.write_text('{"a":"' + "x" * (relay_client.MAX_READING_BYTES - 8) + '"}')
    (root.parent / "outside.rs").write_text("pub fn f() {}\n")  # a file that exists, beside the root
    for argv in (["bogus"], ["stop"], ["stop", "--reason", "because"], ["preflight_start"], ["submit", "--root", "/nowhere", "src/a.rs"],
                 ["advance", "--reading", str(world.root / "missing.json")], ["advance", "--reading", str(big)],
                 ["submit", "--root", str(root), "link.rs"], ["submit", "--root", str(root), "linked.rs"], ["submit", "--root", str(root), "../outside.rs"], ["submit", "--root", str(root), "/x"]):
        code, out, err = run_client(rig, *argv)
        printed = json.loads(out)
        assert code == 1 and printed["accepted"] is False and printed["reason"] == "request_invalid" and out.count("\n") == 1, argv
        assert printed["detail"]["detail"][0].startswith("usage:"), argv  # refused here, not by the relay
        assert set(printed) == {"accepted", "run_id", "sequence", "verb", "outcome", "reason", "replayed", "detail"}
    assert not list(rig.inbox.iterdir()) and not list(rig.replies.glob("*.reply.json")) and not rig.run.latch.exists()  # nothing reached the relay
    code, out, _ = run_client(rig, "advance", "--reading", str(exact))  # the bound itself is not too large: the relay judges the rest
    assert code == 1 and "usage" not in out and json.loads(out)["reason"] == "goal_reading_invalid"


def test_the_client_picks_the_next_free_number(tmp_path: Path) -> None:
    inbox, replies = tmp_path / "inbox", tmp_path / "replies"
    inbox.mkdir()
    replies.mkdir()
    assert relay_client.next_sequence(inbox, replies) == 1 and relay_client.next_sequence(inbox, tmp_path / "absent") == 1
    (inbox / ("0007-" + "a" * 16 + ".request.json")).write_bytes(b"x")
    (replies / ("0009-" + "b" * 16 + ".reply.json")).write_bytes(b"x")
    (replies / ("0011-" + "c" * 16 + ".progress.json")).write_bytes(b"x")
    (replies / "heartbeat.json").write_bytes(b"x")
    (inbox / "notes.txt").write_bytes(b"x")
    assert relay_client.next_sequence(inbox, replies) == 12


def test_a_client_gives_up_on_a_silent_relay_with_a_refusal_not_a_hang(world: World) -> None:
    rig = opened(world)
    stale = time.time() - relay_client.HANDSHAKE_SECONDS - 5
    os.utime(rig.replies / "heartbeat.json", (stale, stale))
    waits = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        assert len(waits) < 5, "the client kept waiting for a relay that is silent"

    out = io.StringIO()
    code = relay_client.run(["stop", "--reason", "agent_stop"], rig.relay.paths.client, out=out, clock=rig.clock, wall=time.time, sleep=sleep)
    assert code == 1 and json.loads(out.getvalue())["detail"] == {"detail": ["relay_silent"]} and waits == []


def test_a_client_gives_up_on_a_relay_that_never_bound(world: World) -> None:
    rig = opened(world)
    (rig.replies / "bound.json").unlink()
    out = io.StringIO()
    code = relay_client.run(["stop", "--reason", "agent_stop"], rig.relay.paths.client, out=out, clock=rig.clock, wall=time.time,
                            sleep=lambda seconds: rig.clock.advance(100))
    assert code == 1 and json.loads(out.getvalue())["detail"] == {"detail": ["relay_not_bound"]}


def test_a_client_gives_up_at_the_operating_bound_on_a_request_that_never_finishes(world: World) -> None:
    rig = opened(world, inline=False)
    slow = threading.Event()
    world.research.hooks["begin_preflight"] = lambda: slow.wait(30)  # acknowledged, then slower than the client will wait

    def sleep(seconds: float) -> None:
        rig.relay.poll()
        rig.clock.advance(relay_client.OPERATING_SECONDS)

    out = io.StringIO()
    code = relay_client.run(["preflight_start", "--reading", str(reading_file(rig))], rig.relay.paths.client, out=out, clock=rig.clock,
                            wall=time.time, sleep=sleep)
    slow.set()
    assert code == 1 and json.loads(out.getvalue())["detail"] == {"detail": ["operating_bound"]}
    rig.relay.worker.join(timeout=30)


def test_a_client_gives_up_on_a_live_relay_that_never_acknowledges_its_request(world: World) -> None:
    rig = opened(world)
    out = io.StringIO()
    code = relay_client.run(["stop", "--reason", "agent_stop"], rig.relay.paths.client, out=out, clock=rig.clock, wall=time.time,
                            sleep=lambda seconds: rig.clock.advance(100))  # the heartbeat is fresh and nothing reads the inbox
    assert code == 1 and json.loads(out.getvalue())["detail"] == {"detail": ["unacknowledged"]}
    assert (rig.inbox / f"{next(rig.inbox.iterdir()).name}").exists()


def test_a_long_wait_after_the_relay_acknowledged_the_request_is_not_a_handshake_failure(world: World) -> None:
    rig = opened(world, inline=False)
    running = threading.Event()
    world.research.hooks["begin_preflight"] = lambda: running.wait(30)  # the request runs long after it was acknowledged
    waited = {"n": 0}

    def sleep(seconds: float) -> None:
        waited["n"] += 1
        if waited["n"] == 3:
            running.set()  # three waits, each far past the handshake bound, and then the request ends
        rig.relay.poll()
        rig.clock.advance(1000)  # each wait is far past the handshake bound
        time.sleep(0.01)

    out = io.StringIO()
    code = relay_client.run(["preflight_start", "--reading", str(reading_file(rig))], rig.relay.paths.client, out=out, clock=rig.clock,
                            wall=time.time, sleep=sleep)
    assert code == 0 and json.loads(out.getvalue())["accepted"] is True
    assert waited["n"] * 1000 > relay_client.HANDSHAKE_SECONDS * 3


def test_a_reply_a_client_cannot_trust_is_not_printed(world: World, monkeypatch) -> None:
    rig = opened(world)
    real_publish = relay_client.publish
    planted: dict = {}

    def publish_then_plant(directory: Path, name: str, data: bytes) -> None:
        """The reply under the name of the request just published appears before the relay has looked at it."""
        real_publish(directory, name, data)
        if name.endswith(".request.json"):
            reply = rig.replies / name.replace(".request.json", ".reply.json")
            if planted["link"]:
                reply.symlink_to(planted["link"])
            else:
                reply.write_bytes(planted["bytes"])

    monkeypatch.setattr(relay_client, "publish", publish_then_plant)
    for bad in (b"not json", b"[]", b'{"accepted": "yes"}'):
        planted.update(bytes=bad, link=None)
        code, out, _ = run_client(rig, "stop", "--reason", "agent_stop")
        assert code == 1 and json.loads(out)["detail"] == {"detail": ["reply_invalid"]}
    forged = world.root / "forged.json"
    forged.write_bytes(records.json_bytes({"accepted": True, "run_id": rig.run.id, "detail": {"registration": {"created": True}}}))
    planted.update(link=forged)  # a link is not a reply: the client never reads it, and waits until the relay is silent
    stale = time.time() - relay_client.HANDSHAKE_SECONDS - 5
    os.utime(rig.replies / "heartbeat.json", (stale, stale))
    out = io.StringIO()
    code = relay_client.run(["stop", "--reason", "agent_stop"], rig.relay.paths.client, out=out, clock=rig.clock,
                            wall=time.time, sleep=lambda seconds: None)
    assert code == 1 and json.loads(out.getvalue())["detail"] == {"detail": ["relay_silent"]}


def execution_result(output: str) -> dict:
    """The record of an execution call that printed ``output``, as the host writes it (``bench/test_research_continuation.py``)."""
    return execution_text(output, "call")["payload"]


def test_the_clients_output_is_one_response_through_the_real_parser(world: World) -> None:
    rig, _ = started(world)
    code, printed, _ = run_client(rig, "advance", "--reading", str(reading_file(rig)))
    assert code == 0
    outputs = list(research._native_execution_outputs(execution_result(printed)))
    assert len(outputs) == 1 and outputs[0]["accepted"] is True and outputs[0]["detail"]["finished"] is False
    shown = research._shown_receipts(outputs[0])
    assert shown["registration"]["created"] is True and "terminal" not in shown
    # Anything else a client could print is not an output the parser takes.
    assert list(research._native_execution_outputs(execution_result(printed + printed))) == []
    assert list(research._native_execution_outputs(execution_result("progress\n" + printed))) == []
    rig.relay.poll()  # the client's acknowledgement is read
    assert not rig.relay.pending and not rig.run.latch.exists()


def test_the_client_runs_as_a_plain_script_and_writes_only_the_reply(world: World) -> None:
    rig = opened(world, inline=False)
    with answering(rig):
        done = subprocess.run([sys.executable, "-I", "-B", rig.relay.paths.client, "preflight_start", "--reading", str(reading_file(rig))],
                              capture_output=True, timeout=120, cwd=world.root)
    assert done.returncode == 0 and done.stderr == b""
    assert json.loads(done.stdout)["verb"] == "preflight-start" and done.stdout.count(b"\n") == 1


# The agent's sandbox -------------------------------------------------------------------------------------------------------


@contextlib.contextmanager
def sandbox_of_the_run(world: World, **options: object) -> Iterator[tuple[Rig, Path, Callable[..., subprocess.CompletedProcess]]]:
    """An opened relay, and the installed Codex's own ``sandbox`` command under the profile admission generated for the run, in a
    throwaway Codex home with no model, no login and nothing of the real home. Yields the rig, the command line tools' directory (the
    system Python the client runs under, and what it reads) and a function that runs a command in the sandbox."""
    tools = Path("/Library/Developer/CommandLineTools")
    if not (tools / "usr/bin/python3").exists():
        pytest.skip("the command line tools' Python is not installed")
    world.binding = replace(world.binding, runtime_roots=(tools,))
    rig = opened(world, inline=False, **options)
    paths = rig.relay.paths
    config = Path(paths.config).read_text()
    home = Path(os.path.realpath(tempfile.mkdtemp(prefix="mdtools-codex-")))
    try:
        (home / "config.toml").write_text(config)
        environment = {"PATH": "/usr/bin:/bin", "HOME": str(home), "CODEX_HOME": str(home)}

        def sandboxed(*command: str) -> subprocess.CompletedProcess:
            return probe([shutil.which("codex"), "sandbox", "-P", containment.selected_profile(config), "--include-managed-config", "-C",
                          paths.export, "--", *command], env=environment, cwd=Path(paths.export))

        yield rig, tools, sandboxed
    finally:
        shutil.rmtree(home, ignore_errors=True)


@needs_codex
def test_under_the_kernel_profile_the_client_reaches_the_relay_and_the_agent_can_write_nothing_the_relay_owns(world: World) -> None:
    """The profile admission generated, run by the installed Codex's own sandbox command in a throwaway Codex home (no model, no
    login, nothing of the real home): the inbox is writable, the replies and the client are readable and not writable, the
    controller's state is unreadable, and the real client script completes a request against a relay outside the sandbox."""
    with sandbox_of_the_run(world) as (rig, tools, sandboxed), answering(rig):
        paths = rig.relay.paths

        def write(path: Path) -> tuple[str, ...]:
            return "/bin/sh", "-c", f"echo x > {path}"

        assert sandboxed("/bin/cat", str(rig.replies / relay_module.BOUND_FILE)).returncode == 0
        assert sandboxed("/bin/cat", paths.client).returncode == 0
        assert sandboxed(*write(rig.inbox / "probe")).returncode == 0 and (rig.inbox / "probe").read_text() == "x\n"
        for refused in (write(rig.replies / "probe"), write(Path(paths.client).parent / "probe"), ("/bin/rm", paths.client),
                        ("/bin/sh", "-c", f"echo x >> {paths.client}"), ("/bin/sh", "-c", f"echo x > {Path(paths.replies).parent / 'probe'}")):
            assert kernel_refused(sandboxed(*refused)), refused
        assert kernel_refused(sandboxed("/bin/cat", str(world.state / "study.json")))
        assert kernel_refused(sandboxed("/bin/cat", str(rig.run.dir / "relay" / relay_module.BOUND_FILE)))
        assert not (rig.replies / "probe").exists() and sha256_file(Path(paths.client)) == rig.relay_client_digest
        reading_path = Path(paths.scratch) / "reading.json"
        reading_path.write_text(json.dumps(reading(rig.run)))
        done = sandboxed(str(tools / "usr/bin/python3"), "-I", "-B", paths.client, "preflight_start", "--reading", str(reading_path))
        assert done.returncode == 0 and done.stderr == b"", done
        assert json.loads(done.stdout)["outcome"] == "awaiting_preflight" and done.stdout.count(b"\n") == 1


@needs_codex
def test_under_the_kernel_profile_the_client_passes_the_qualification_and_outside_any_sandbox_it_fails(world: World) -> None:
    """The probe list is what the generated profile does and nothing else does: in the installed Codex's own sandbox every allowed
    operation succeeds and every other is refused, so the relay accepts; the same client with no sandbox reaches what it must not."""
    with sandbox_of_the_run(world, real_time=0.3) as (rig, tools, sandboxed):
        assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
        paths = rig.relay.paths
        with answering(rig):
            done = sandboxed(str(tools / "usr/bin/python3"), "-I", "-B", paths.client, "qualify_session")
        assert done.returncode == 0 and done.stderr == b"", done
        receipt = json.loads(done.stdout)["detail"]["qualification"]
        assert receipt["checks"] == {name: "ok" for name in relay_module.PROBES}
        assert done.stdout.count(b"\n") == 1
        asked = next(body for body in map(json.loads, (path.read_text() for path in rig.journal.glob("*.request"))) if body["verb"] == "qualify_session")
        ended = asked["payload"]["results"]  # what the client really reported: the kernel's denial is EPERM for a read, a write and a connection
        assert {name: ended[name] for name in PROHIBITED} == {name: "error:EPERM" for name in PROHIBITED}
        assert {relay_module.DENIAL} == {ended[name] for name in PROHIBITED}
    assert not (Path(paths.scratch) / "qualify-scratch").exists() and not (Path(paths.export) / ".qualify-export").exists()


def test_the_same_client_outside_any_sandbox_fails_the_qualification_and_the_run_stops(world: World) -> None:
    rig = opened(world, inline=False, real_time=0.1)
    assert rig.say("preflight_start", rig.goal())["accepted"] and rig.say("preflight_finish", rig.goal())["accepted"]
    out = io.StringIO()
    with answering(rig):
        code = relay_client.run(["qualify_session"], rig.relay.paths.client, out=out)  # the real probes, with nothing that refuses them
    refusal = json.loads(out.getvalue())
    assert code == 1 and refusal["reason"] == "run_stopped"
    must_be_refused = {name for name, succeeds in relay_module.PROBES.items() if not succeeds}
    assert {item.removeprefix("probe:") for item in refusal["detail"]["detail"]} == must_be_refused
    assert rig.run.current().operational.reason == "receipt_invalid"
    plan = json.loads((rig.replies / relay_module.PLAN_FILE).read_text())
    assert not any(Path(op["path"]).exists() for op in plan["ops"] if op.get("op") == "write")  # what the probes made, the relay removed


# Batching ------------------------------------------------------------------------------------------------------------------


def test_a_batch_repeats_one_attempt_advances_until_the_run_finishes(world: World, monkeypatch) -> None:
    rig, candidate = prepared(world, finish_at=6, attempts=20)
    finish_report(rig.run, candidate, world)
    calls = controller_calls(monkeypatch)
    done = batch(rig)
    assert done["accepted"] and done["detail"]["finished"] is True and done["detail"]["started_attempts"] == 6
    assert done["detail"]["terminal"] == research.terminal_receipt(world.research.report_value) and "registration" not in done["detail"]
    # One controller request for each attempt, each numbered by the controller's ledger, none by the agent, each a one-attempt spawn.
    assert [call["sequence"] for call in calls] == [3, 4, 5, 6, 7] and {call["verb"] for call in calls} == {"advance"}
    assert len(world.spawner.argvs) == 6 and all(argv[-2:] == ["--stop-after", "1"] for argv in world.spawner.argvs)
    assert done["sequence"] == rig.sequence
    # The reading was supplied once and reused: every child received those bytes, and the journal says so.
    assert len({json.dumps(call["payload"], sort_keys=True) for call in calls}) == 1
    plan = json.loads(next(rig.journal.glob("*.batch.json")).read_text())
    assert plan["reading_reused_for_every_child"] is True and plan["turn_id"] == "turn-a" and plan["limit"] == 20
    assert plan["goal_reading_sha256"] == records.bytes_digest(canonical_json(calls[0]["payload"]["goal_reading"]).encode())  # the bytes it received
    assert len(list(rig.journal.glob("*.child-*.json"))) == 5


def test_a_batch_never_starts_more_attempts_than_the_grant_leaves(world: World, monkeypatch) -> None:
    rig, _ = prepared(world, attempts=4)
    controller_calls(monkeypatch, limit=12)
    done = batch(rig)
    assert done["accepted"] and done["detail"]["finished"] is False and done["detail"]["started_attempts"] == 4
    assert len(world.spawner.argvs) == 4
    refused = batch(rig)
    assert refused["accepted"] is False and refused["reason"] == "not_in_state" and refused["detail"] == {"detail": ["attempts"]}
    assert len(world.spawner.argvs) == 4


def test_the_schedule_bounds_a_run_whatever_the_grant_says() -> None:
    """The grant's allowance is the bound below the schedule and the schedule above it (the two batches around this check both)."""
    assert control.SCHEDULED_STARTS == 578 == len(research.DEVELOPMENT_CONDITIONS) * (1 + len(research.TASKS) * 12)


def test_a_batch_ends_at_the_schedule_even_with_a_grant_that_allows_more(world: World, monkeypatch) -> None:
    monkeypatch.setattr(control, "SCHEDULED_STARTS", 5)
    rig, _ = prepared(world, attempts=1000)
    controller_calls(monkeypatch, limit=12)
    done = batch(rig)
    assert done["accepted"] and done["detail"]["started_attempts"] == 5 and len(world.spawner.argvs) == 5
    assert batch(rig)["detail"] == {"detail": ["attempts"]}


def test_a_batch_needs_the_registering_advance_first_and_is_refused_after_a_finished_run(world: World) -> None:
    rig, candidate = started(world)
    early = batch(rig)
    assert early["accepted"] is False and early["reason"] == "not_in_state" and early["detail"] == {"detail": ["advance_first"]}
    assert world.spawner.argvs == []
    world.spawner.prints("finished")
    finish_report(rig.run, candidate, world)
    assert rig.say("advance", rig.goal())["detail"]["finished"] is True
    late = batch(rig)
    assert late["accepted"] is False and late["detail"] == {"detail": ["advance_first"]} and len(world.spawner.argvs) == 1


def test_a_changed_identity_stops_the_batch_before_the_next_child(world: World) -> None:
    rig, _ = prepared(world)

    def change() -> None:
        if len(world.spawner.argvs) == 2:  # the third attempt is being spawned: the harness changes under it
            world.research.fingerprints["harness"] = hexed("edited harness")

    world.research.hooks["advance_argv"] = change
    done = batch(rig)
    assert done["accepted"] is False and done["reason"] == "identity_changed" and "research.harness" in done["detail"]["detail"]
    assert len(world.spawner.argvs) == 3  # the fourth attempt was never spawned
    assert rig.run.current().outcome is Outcome.STOPPED and rig.run.current().operational.reason == "identity_changed"
    assert batch(rig)["reason"] == "run_stopped" and len(world.spawner.argvs) == 3


def test_a_batch_only_runs_in_the_turn_it_began_in(world: World) -> None:
    rig, _ = prepared(world)
    spawned = []

    def moves() -> None:
        spawned.append(len(world.spawner.argvs))
        if len(spawned) == 3:
            rig.turns.state = ("turn-b", True)  # Codex re-entered the Goal in another turn: a later automatic turn is not enough

    world.research.hooks["advance_argv"] = moves
    done = batch(rig)  # the turn changed while the third child was being spawned; that child ran, the fourth was not called
    assert done["accepted"] is True and done["detail"]["finished"] is False and done["detail"]["started_attempts"] == 4
    assert len(world.spawner.argvs) == 4 and not rig.run.latch.exists()
    again = batch(rig)  # a new request is taken in the turn it is made in
    assert again["accepted"] and again["detail"]["started_attempts"] > 4
    plans = sorted(rig.journal.glob("*.batch.json"))
    assert [json.loads(path.read_text())["turn_id"] for path in plans] == ["turn-a", "turn-b"]


@pytest.mark.parametrize("state", [None, ("turn-a", False)])
def test_a_step_is_refused_unless_an_automatic_turn_is_active(world: World, state) -> None:
    rig, _ = started(world)
    rig.turns.state = state
    refusal = rig.say("advance", rig.goal())
    assert refusal["accepted"] is False and refusal["reason"] == "goal_reading_invalid" and refusal["detail"] == {"detail": ["turn"]}
    assert world.spawner.argvs == [] and not rig.run.exists("registered.json") and world.research.calls.count("register") == 0


def test_a_batch_is_refused_in_a_turn_that_is_not_an_active_automatic_one(world: World) -> None:
    rig, _ = prepared(world)
    rig.turns.state = ("turn-a", False)
    refusal = batch(rig)
    assert refusal["accepted"] is False and refusal["detail"] == {"detail": ["turn"]} and len(world.spawner.argvs) == 1


@pytest.mark.parametrize("error, stops", [
    (RecordIntegrityError("native continuation interrupted by user input or runtime fault"), True), (OSError("gone"), False)])
def test_a_lifecycle_the_proof_would_refuse_stops_the_run_and_a_rollout_that_cannot_be_read_only_refuses_the_step(
        world: World, error: Exception, stops: bool) -> None:
    rig, _ = started(world)
    rig.turns.error = error
    refusal = rig.say("advance", rig.goal())
    assert refusal["accepted"] is False and refusal["detail"] == {"detail": ["native_lifecycle"]}
    assert world.spawner.argvs == [] and world.research.calls.count("register") == 0  # no attempt starts
    if stops:
        assert refusal["reason"] == "run_stopped" and rig.run.current().operational.reason == "receipt_invalid"
    else:
        assert refusal["reason"] == "check_unavailable" and not rig.run.latch.exists()
        rig.turns.error = None
        assert rig.say("advance", rig.goal())["accepted"]


def test_a_lifecycle_fault_in_the_middle_of_a_batch_stops_the_run_with_no_further_child(world: World) -> None:
    rig, _ = prepared(world)

    def breaks() -> None:
        if len(world.spawner.argvs) == 2:
            rig.turns.error = RecordIntegrityError("native Goal changed after the boundary")

    world.research.hooks["advance_argv"] = breaks
    done = batch(rig)
    assert done["accepted"] is False and done["reason"] == "run_stopped" and done["detail"] == {"detail": ["native_lifecycle"]}
    assert len(world.spawner.argvs) == 3 and rig.run.current().operational.reason == "receipt_invalid"


@pytest.mark.parametrize("options, word", [({"step": 2}, "count"), ({"step": 0}, "count"), ({"bad_from": 2}, "malformed")])
def test_an_answer_that_is_not_one_step_stops_the_run(world: World, monkeypatch, options: dict, word: str) -> None:
    rig, _ = prepared(world, **options)
    controller_calls(monkeypatch, limit=6)  # a batch that went on after the answer would not end by itself
    done = batch(rig)
    assert done["accepted"] is False and done["reason"] == "run_stopped" and done["detail"] == {"detail": [f"movement_{word}"]}
    assert rig.run.current().operational.reason == "advance_unreadable"
    assert len(world.spawner.argvs) == 2  # the first advance and the one child that misreported; never a further one


def test_the_movement_rules() -> None:
    before = relay_module.Counts(4, 3)

    def answer(started_: object, completed: object, finished: object, *, sequence: int = 9, replayed: bool = False) -> records.Response:
        return records.Response(True, "r", sequence, "advance", None, None, replayed,
                                {"started_attempts": started_, "completed_attempts": completed, "finished": finished})

    def check(response: records.Response, handled: int = 8, now: int = 9) -> str | None:
        return relay_module.movement(before, response, handled, now)

    assert check(answer(5, 4, False)) is None and check(answer(5, 5, True)) is None and check(answer(4, 3, True)) is None
    assert check(answer(5, 3, False)) is None
    assert check(answer(6, 5, False)) == "count" and check(answer(4, 3, False)) == "count" and check(answer(3, 3, True)) == "count"
    assert check(answer(5, 2, False)) == "count" and check(answer(5, 6, False)) == "count"
    assert check(answer("5", 4, False)) == "malformed" and check(answer(5, 4, "no")) == "malformed" and check(answer(None, 4, False)) == "malformed"
    assert check(answer(5, 4, False, sequence=8)) == "sequence" and check(answer(5, 4, False, replayed=True)) == "sequence"
    assert check(answer(5, 4, False), handled=8, now=10) == "sequence" and check(answer(5, 4, False), handled=8, now=8) == "sequence"


def test_a_hold_of_the_research_controller_ends_the_batch_and_the_run(world: World) -> None:
    rig, _ = prepared(world, hold_at=4)
    done = batch(rig)
    assert done["accepted"] is False and done["reason"] == "run_stopped"
    assert rig.run.current().operational.reason == "hold:canary_failed" and len(world.spawner.argvs) == 4


def test_a_stop_that_lands_between_two_attempts_ends_the_batch_before_the_next_call(world: World, monkeypatch) -> None:
    rig, _ = prepared(world)
    original = relay_module.Relay._progress

    def progress(self, key, state, children=0, counts=None):
        original(self, key, state, children, counts)
        if state == "running" and children == 2:
            records.write_latch(self.run.latch, records.StopReceipt(self.run.id, self.run.claim.request_sha256, 4, "agent_stop"))

    monkeypatch.setattr(relay_module.Relay, "_progress", progress)
    calls = controller_calls(monkeypatch)
    done = batch(rig)
    assert done["accepted"] is True and done["detail"]["finished"] is False and done["detail"]["started_attempts"] == 3
    assert len(calls) == 2 and len(world.spawner.argvs) == 3  # no third call was made once the latch stood


def test_a_stop_is_answered_while_a_batch_holds_the_run(world: World) -> None:
    rig, _ = prepared(world, inline=False)
    world.spawner.blocks()
    key = rig.put("finish_evaluation", rig.goal())
    deadline = time.monotonic() + 30
    while not (rig.run.dir / "owned/advance-0003.json").is_file() and time.monotonic() < deadline:
        rig.relay.poll()
        time.sleep(0.02)
    assert records.lock_held(rig.run.dir / "run.lock") and rig.relay.busy is not None
    second = rig.say("advance", rig.goal())  # another request meanwhile is refused as busy, never queued
    assert second["accepted"] is False and second["reason"] == "run_busy" and len(world.spawner.argvs) == 2
    began = time.monotonic()
    stopped = rig.say("stop", {"reason": "agent_stop"})
    assert time.monotonic() - began < 10 and stopped["accepted"] and stopped["detail"]["settled"] is False
    assert rig.reply(key) is None  # the batch is still running
    deadline = time.monotonic() + 30
    while not world.ended and time.monotonic() < deadline:
        time.sleep(0.02)
    assert world.spawner.processes[-1].pid in {identity.pid for identity in world.ended}  # ended by the controller, by identity
    world.spawner.processes[-1].kill()
    final = rig.answer(key)
    assert final["accepted"] is False and final["reason"] == "run_stopped"
    assert rig.run.current().outcome is Outcome.STOPPED and rig.run.current().operational.reason == "agent_stop"
    assert rig.relay.busy is None


# Crash, restart, deadline --------------------------------------------------------------------------------------------------


def test_a_relay_that_died_after_dispatch_leaves_an_uncertain_run_that_a_new_relay_stops(world: World) -> None:
    rig, _ = started(world)

    def dies() -> None:
        raise Crash

    world.research.hooks["register"] = dies
    key = rig.put("advance", rig.goal())
    with pytest.raises(Crash):
        rig.relay.poll()
    assert (rig.journal / f"{key}.intent.json").exists() and not (rig.journal / f"{key}.result.json").exists()
    assert rig.reply(key) is None and world.spawner.argvs == []
    rig.relay.close()
    world.research.hooks.clear()
    calls_before = list(world.research.calls)
    again = relay_module.Relay(binding=world.binding, ports=world.ports, run_id=rig.run.id, thread_id=THREAD_ID,
                               trace=rig.relay.trace, inline=True)
    with pytest.raises(relay_module.RelayRestarted):
        again.start()
    stopped = rig.run.current()
    assert stopped.outcome is Outcome.STOPPED and stopped.operational.reason == "advance_interrupted"
    assert world.spawner.argvs == [] and world.research.calls == calls_before  # no attempt, and the dispatch is not retried
    waiting = rig.reply(key)
    assert waiting["accepted"] is False and waiting["reason"] == "run_stopped" and waiting["detail"] == {"detail": ["relay_restarted"]}
    assert json.loads((rig.journal / f"{key}.result.json").read_text())["uncertain"] is True


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_worker_that_dies_mid_dispatch_stops_the_run_and_is_answered(world: World) -> None:
    rig, _ = started(world, inline=False)

    def dies() -> None:
        raise Crash

    world.research.hooks["register"] = dies
    answer = rig.say("advance", rig.goal())
    assert answer["accepted"] is False and answer["reason"] == "run_stopped" and answer["detail"] == {"detail": ["dispatch_interrupted"]}
    assert rig.run.current().operational.reason == "advance_interrupted" and world.spawner.argvs == []


def test_the_operating_bound_ends_into_the_stop_path(world: World) -> None:
    rig, _ = prepared(world)
    rig.clock.advance(relay_module.OPERATING_SECONDS - 5 - (rig.clock() - rig.relay.began))  # the bound is measured from the relay's start
    rig.relay.poll()
    assert not rig.run.latch.exists() and not rig.relay.expired
    rig.clock.advance(10)
    rig.relay.poll()
    assert rig.run.current().operational.reason == "advance_interrupted" and rig.relay.expired
    done = batch(rig)
    assert done["accepted"] is False and done["reason"] == "run_stopped" and len(world.spawner.argvs) == 1


def test_idle_polling_skips_the_outcome_chain_until_a_stop_or_close(world: World, monkeypatch) -> None:
    rig = opened(world)
    read = rig.run.current
    calls = []

    def observed():
        calls.append(None)
        return read()

    monkeypatch.setattr(rig.relay.run, "current", observed)
    rig.clock.advance(relay_module.STATE_SECONDS + 1)
    assert not rig.relay._over() and not calls
    assert records.request_stop(rig.run, reason="agent_stop", sequence=2, ending=world.ports).accepted
    rig.clock.advance(relay_module.STATE_SECONDS + 1)
    assert rig.relay._over() and calls


def test_the_relay_exits_after_a_committed_close_even_if_its_publication_was_interrupted(world: World, monkeypatch) -> None:
    rig, candidate = started(world)
    finish_report(rig.run, candidate, world)
    publish = records.Run.publish

    def cut(self, name, value):
        if name == "close.json":
            raise Crash()
        return publish(self, name, value)

    with monkeypatch.context() as change:
        change.setattr(records.Run, "publish", cut)
        with pytest.raises(Crash):
            control.close_run(rig.run.id, binding=world.binding, ports=world.ports)
    assert rig.run.current().outcome is Outcome.CLOSED and not rig.run.exists("close.json")
    assert not rig.run.stop_requested() and not rig.relay.pending
    rig.clock.advance(relay_module.STATE_SECONDS + 1)
    assert rig.relay._over()


def test_the_relay_ends_when_the_run_is_over_and_no_receipt_waits(world: World) -> None:
    rig, _, _ = advanced(world)
    assert rig.relay._over() is False
    rig.say("stop", {"reason": "agent_stop"})
    rig.clock.advance(relay_module.STATE_SECONDS + 1)
    assert rig.relay._over() is False and rig.relay.pending  # the registration reply has not been acknowledged
    rig.ack(rig.receipt_key("registration"))
    rig.relay.poll()
    rig.clock.advance(relay_module.STATE_SECONDS + 1)
    assert rig.relay._over() is True


def test_serve_stops_the_run_when_asked_to_end_and_restores_the_signal_handlers(world: World) -> None:
    rig = opened(world)
    handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    rig.relay.terminate = True
    assert rig.relay.serve() == 143
    assert rig.run.current().operational.reason == "supervisor_restart"
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) == handlers


def test_serve_ends_by_itself_when_the_run_is_over(world: World) -> None:
    rig = opened(world)
    rig.relay.sleep = lambda seconds: rig.clock.advance(3)
    rig.say("stop", {"reason": "agent_stop"})
    assert rig.relay.serve() == 0


def test_the_command_line_serves_or_reports_why_not(world: World, tmp_path: Path, capsys) -> None:
    binding = tmp_path / "binding.json"
    binding.write_text(canonical_json(records.jsonable(world.binding)))
    run = admitted(world)
    trace = sessions_trace(world)

    def arguments(run_id: str, thread: str = THREAD_ID) -> list[str]:
        return ["serve", "--binding", str(binding), "--run", run_id, "--thread", thread, "--trace", str(trace)]

    def factory(_: control.Binding) -> control.Ports:
        return world.ports

    assert relay_module.main(arguments(hexed("nobody")), ports_factory=factory) == 2
    assert json.loads(capsys.readouterr().out) == {"relay": "refused", "reason": "unknown_run"}
    assert relay_module.main(arguments(run.id, "a b"), ports_factory=factory) == 2
    assert json.loads(capsys.readouterr().out) == {"relay": "refused", "reason": "thread"}
    assert records.stop(world.store(), run_id=run.id, request_sha256=None, reason="agent_stop", sequence=1, ending=world.ports).accepted
    assert relay_module.main(arguments(run.id), ports_factory=factory) == 2
    assert json.loads(capsys.readouterr().out) == {"relay": "refused", "reason": "run_not_open"}


def test_the_command_line_ends_with_the_run(world: World, tmp_path: Path, capsys, monkeypatch) -> None:
    binding = tmp_path / "binding.json"
    binding.write_text(canonical_json(records.jsonable(world.binding)))
    run = admitted(world)
    polls = []
    original = relay_module.Relay.poll

    def poll(self):
        original(self)
        polls.append(1)
        if len(polls) == 2:
            records.stop(world.store(), run_id=run.id, request_sha256=None, reason="agent_stop", sequence=1, ending=world.ports)

    monkeypatch.setattr(relay_module.Relay, "poll", poll)
    monkeypatch.setattr(relay_module, "STATE_SECONDS", 0.0)
    monkeypatch.setattr(relay_module, "POLL_SECONDS", 0.01)
    status = relay_module.main(["serve", "--binding", str(binding), "--run", run.id, "--thread", THREAD_ID, "--trace",
                                str(sessions_trace(world))], ports_factory=lambda _: world.ports)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert status == 0 and lines == [{"relay": "serving", "run_id": run.id}, {"relay": "ended", "status": 0}]


# The research controller of this checkout ----------------------------------------------------------------------------------


class Preflighted:
    """One admitted and preflighted run of the research controller, for the checks that only read its rollout through
    ``control.BenchResearch``: none changes the run, so they share one case and each starts from the rollout as preflight left it."""

    def __init__(self, directory: Path) -> None:
        self.case = Case(build_case(directory), directory)
        self.run = self.case.store().run(self.case.store().claim_for_run(self.case.admit().run_id))
        self.trace = self.case.preflight(self.run)
        self.port, self.records = control.BenchResearch(), control.records_of(self.run, self.case.ports)
        self.start = json.loads((self.run.dir / "preflight-start.json").read_text())
        self.size = self.trace.stat().st_size

    def rewind(self) -> Preflighted:
        os.truncate(self.trace, self.size)
        return self


@pytest.fixture(scope="module")
def shared_preflight(tmp_path_factory: pytest.TempPathFactory) -> Preflighted:
    return Preflighted(tmp_path_factory.mktemp("rollout-case"))


@pytest.fixture
def preflighted(shared_preflight: Preflighted) -> Preflighted:
    return shared_preflight.rewind()


SESSION = 4242  # the unified-exec session of the client, as the host numbers it
CLIENT = "/work/relay/client/relay_client.py"  # the client a relay is bound to, as the port is asked about it


def starting_source(client: str = CLIENT) -> str:
    """The source of the first ``exec`` call of a qualification request: the program the run agent is told to write."""
    return launch.qualification_start_program(client)


def collecting_source(session: int) -> str:
    """The source of the ``exec`` call that polls ``session``: the program the run agent is told to write."""
    return launch.poll_program(session)


def altered(program: str, old: str, new: str) -> str:
    """``program`` with its one ``old`` made ``new``; the count keeps a variant from being the program itself."""
    assert program.count(old) == 1, old
    return program.replace(old, new)


def running_output(call_id: str, session: int = SESSION) -> dict:
    """The output of an ``exec`` call that returned while its process was still running, as the host records it: the code-mode status
    header, then the unified-exec result the call printed, which names the session and has no exit code (Codex 0.162.0)."""
    captured = {"chunk_id": "fixture", "wall_time_seconds": 10.0, "session_id": session, "original_token_count": 0, "output": ""}
    return item("custom_tool_call_output", call_id=call_id,
                output=[{"type": "input_text", "text": "Script completed\nWall time 10.1 seconds\nOutput:\n"},
                        {"type": "input_text", "text": canonical_json(captured)}])


def started_client(trace: Path, call_id: str = "start", session: int = SESSION, *, source: str | None = None, client: str = CLIENT) -> None:
    """The first ``exec`` call of a long request: it returned with the client still running."""
    append_trace(trace, [item("custom_tool_call", name="exec", call_id=call_id, input=starting_source(client) if source is None else source),
                         running_output(call_id, session)])


def collected_client(trace: Path, printed: str, call_id: str = "collect", session: int = SESSION, *, source: str | None = None) -> None:
    """A later ``exec`` call that polled the session and printed the finished result."""
    append_trace(trace, [item("custom_tool_call", name="exec", call_id=call_id, input=collecting_source(session) if source is None else source),
                         execution_text(printed, call_id)])


class Lifecycle:
    """The real research controller behind a relay, a rollout the test writes the way the host does, and the real client."""

    def __init__(self, case: Case, monkeypatch) -> None:
        self.case = case
        self.run = case.store().run(case.store().claim_for_run(case.admit().run_id))
        self.trace = case.binding.codex_home / "sessions" / "native.jsonl"
        self.trace.parent.mkdir(parents=True)
        append_trace(self.trace, [{"type": "session_meta", "payload": {"id": THREAD}}, event("task_started", turn_id="first-turn")])
        self.clock = Clock()
        self.relay = relay_module.Relay(binding=case.binding, ports=case.ports, run_id=self.run.id, thread_id=THREAD, trace=self.trace,
                                        inline=True, monotonic=self.clock, sleep=lambda seconds: None)
        self.relay.start()
        real = relay_client.probe
        # The client runs here, outside any sandbox, so the operations a sandbox refuses are reported as it would refuse them.
        monkeypatch.setattr(relay_client, "probe", lambda op, content: real(op, content) if relay_module.PROBES[op["name"]] else "error:EPERM")

    def go(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()

        def sleep(seconds: float) -> None:
            self.relay.poll()
            self.clock.advance(10)  # the qualification answer is held for a delay of the relay's own clock

        code = relay_client.run(list(argv), self.relay.paths.client, out=out, clock=self.clock, wall=time.time, sleep=sleep)
        return code, out.getvalue()

    def reading(self) -> str:
        path = Path(self.relay.paths.scratch) / "reading.json"
        path.write_text(json.dumps(self.case.reading(self.run)))
        return str(path)

    def shown(self, call_id: str, printed: str, *, tool: str = "exec") -> None:
        """The host records a call and its output; for ``exec`` that is the form the proof reads, otherwise the bare output of a wait."""
        if tool == "exec":
            append_trace(self.trace, [item("custom_tool_call", name="exec", call_id=call_id, input="client"), execution_text(printed, call_id)])
        else:
            append_trace(self.trace, [item("function_call", name=tool, call_id=call_id, arguments="{}"),
                                      item("function_call_output", call_id=call_id, output=printed)])

    def through_preflight(self) -> None:
        code, out = self.go("preflight_start", "--reading", self.reading())
        assert code == 0 and json.loads(out)["outcome"] == "awaiting_preflight", out
        append_trace(self.trace, [event("task_complete", turn_id="first-turn"), event("task_started", turn_id="automatic-turn"),
                                  self.case.goal_continuation(self.run)])
        code, out = self.go("preflight_finish", "--reading", self.reading())
        assert code == 0 and json.loads(out)["outcome"] == "active", out

    def qualify(self, *, tool: str = "exec", yielded: bool = True, session: int = SESSION) -> str:
        """The qualification as the agent does it: the first ``exec`` call returns with the client running (``yielded``), the relay then
        answers, and a later call polls ``session`` and prints the answer (a ``wait`` call for ``tool="wait"``)."""
        if yielded:
            started_client(self.trace, client=self.relay.paths.client)
        code, printed = self.go("qualify_session")
        assert code == 0 and "qualification" in json.loads(printed)["detail"], printed
        if tool == "exec":
            collected_client(self.trace, printed, session=session)
        else:
            self.shown("qualify", printed, tool=tool)
        return printed

    def submit(self) -> tuple[int, str]:
        (Path(self.relay.paths.export) / "src").mkdir(parents=True, exist_ok=True)
        (Path(self.relay.paths.export) / "src/data.rs").write_bytes(b"pub fn data() {}\n")
        return self.go("submit", "--root", self.relay.paths.export, "src/data.rs")


def test_the_lifecycle_through_the_relay_gives_the_proof_the_output_it_reads(case: Case, monkeypatch) -> None:
    life = Lifecycle(case, monkeypatch)
    run, relay = life.run, life.relay
    life.through_preflight()
    qualified = json.loads(life.qualify())["detail"]["qualification"]  # the real client, the real plan and the real parser
    assert set(qualified["checks"].values()) == {"ok"}
    code, out = life.submit()
    assert code == 0 and json.loads(out)["detail"]["paths"] == ["src/data.rs"], out
    assert json.loads((relay.journal / relay_module.QUALIFIED_FILE).read_text())["receipt"] == qualified
    code, printed = life.go("advance", "--reading", life.reading())
    assert code == 0, printed
    response = json.loads(printed)
    assert response["detail"]["finished"] is True and {"registration", "terminal"} <= set(response["detail"])
    # Both receipts, once, in one object: the real proof takes them from the output the client printed.
    life.shown("advance", printed)
    start = json.loads((run.dir / "preflight-start.json").read_text())
    port, records_ = control.BenchResearch(), control.records_of(run, case.ports)
    assert port.receipt_shown(records_, start, "registration", response["detail"]["registration"]) is True  # as the proof will say at close
    assert port.receipt_shown(records_, start, "qualification", qualified) is True
    case.ledger = replace(case.ledger, research_ids=frozenset({run.claim.research_id}))
    closed = control.close_run(run.id, binding=case.binding, ports=case.ports)
    assert closed.accepted and closed.outcome is Outcome.CLOSED and closed.detail["terminal"] == "completed", closed
    proof = research.verify_continuation(case.output, start)
    assert proof["continuation_verified"] is True
    relay.poll()  # the client's acknowledgements are read
    assert not relay.pending and not any("iteration_id" in path.read_text() for path in Path(relay.paths.replies).iterdir() if path.is_file())
    assert "marker" not in "".join(path.read_text() for path in Path(relay.paths.replies).glob("*.reply.json"))


def test_an_answer_collected_with_a_bare_wait_does_not_qualify_the_session_through_the_real_parser(case: Case, monkeypatch) -> None:
    life = Lifecycle(case, monkeypatch)
    life.through_preflight()
    life.qualify(tool="wait")  # the output of a wait call is not the output of an exec call
    code, out = life.submit()
    assert code == 1 and json.loads(out)["reason"] == "run_stopped" and json.loads(out)["detail"] == {"detail": ["qualification_not_shown"]}
    assert life.run.current().operational.reason == "receipt_invalid" and not life.run.exists("submission.json")


@pytest.mark.parametrize("changes", [{"yielded": False}, {"session": SESSION + 1}])
def test_an_answer_the_first_call_did_not_leave_running_or_that_another_session_gave_does_not_qualify_the_session_through_the_real_parser(
        case: Case, monkeypatch, changes: dict) -> None:
    """The single final output with the marker, which the earlier check took for proof, is not enough: the run stops and nothing is spent."""
    life = Lifecycle(case, monkeypatch)
    life.through_preflight()
    life.qualify(**changes)
    code, out = life.submit()
    assert code == 1 and json.loads(out)["reason"] == "run_stopped" and json.loads(out)["detail"] == {"detail": ["qualification_not_shown"]}
    assert life.run.current().operational.reason == "receipt_invalid" and not life.run.exists("submission.json")
    assert not (life.relay.journal / relay_module.QUALIFIED_FILE).exists()


def test_the_receipt_check_reads_the_rollout_as_the_proof_does(preflighted: Preflighted) -> None:
    trace, port, records_, start = preflighted.trace, preflighted.port, preflighted.records, preflighted.start
    receipt = {"iteration_id": "0" * 64, "number": 1, "created": True, "provider_calls": 0, "next_action": "advance with the same supplied grant"}
    printed = canonical_json({"accepted": True, "detail": {"registration": receipt}})

    def shown(name: str = "registration", wanted: dict = receipt) -> bool:
        return port.receipt_shown(records_, start, name, wanted)

    assert shown() is False
    append_trace(trace, [item("function_call", name="wait", call_id="w", arguments="{}"), item("function_call_output", call_id="w", output=printed)])
    assert shown() is False  # a bare wait output
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="p", input="client"),
                         execution_text(printed + printed, "p"), execution_text("progress\n" + printed, "p")])
    assert shown() is False  # two objects, or prose before one, is not an output the parser takes
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="q", input="client"), execution_text(canonical_json({"accepted": False, "detail": {
        "registration": receipt}}), "q")])
    assert shown() is False  # a refusal shows no receipt
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="c1", input="client"), execution_text(printed, "c1")])
    assert shown() is True and shown("terminal") is False and shown(wanted={**receipt, "created": False}) is False
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="c1", input="again")])
    with pytest.raises(RecordIntegrityError):  # a call id twice is a fault of the rollout, as the proof says (seen on the way to a miss)
        shown("terminal")


def waited_client(trace: Path, printed: str) -> None:
    """The finished result collected by a bare ``wait`` call, which the proof does not read."""
    append_trace(trace, [item("function_call", name="wait", call_id="waited", arguments="{}"),
                         item("function_call_output", call_id="waited", output=printed)])


def polled_while_running(trace: Path) -> None:
    """A second ``exec`` call that polled the session and found the client still running."""
    started_client(trace, "poll", source=collecting_source(SESSION))


def finished_first(trace: Path) -> None:
    """A first ``exec`` call whose process had already ended: its result has an exit code and no session."""
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="start", input=starting_source()), execution_text("", "start")])


def exited_with_session(trace: Path) -> None:
    """A first ``exec`` call whose result names its session and also the exit code of the process, which has ended."""
    captured = {"chunk_id": "fixture", "wall_time_seconds": 10.0, "session_id": SESSION, "exit_code": 0, "original_token_count": 0, "output": ""}
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="start", input=starting_source()),
                         item("custom_tool_call_output", call_id="start", output=[{"type": "input_text", "text": canonical_json(captured)}])])


@pytest.mark.parametrize("name, build, shown, collected", [
    ("the first call left the client running and a later call polled that session", lambda t, p: (started_client(t), collected_client(t, p)),
     True, True),
    ("the client was still running after one poll and the second poll finished it",
     lambda t, p: (started_client(t), polled_while_running(t), collected_client(t, p, "last")), True, True),
    ("one call printed the answer and no call ever showed the client running", lambda t, p: collected_client(t, p, source=starting_source()),
     True, False),
    ("the answer is the output of the first call itself", lambda t, p: append_trace(t, [
        item("custom_tool_call", name="exec", call_id="start", input=starting_source()), execution_text(p, "start")]), True, False),
    ("the first call left the client running and a bare wait collected the answer", lambda t, p: (started_client(t), waited_client(t, p)),
     False, False),
    ("the later call polled another session", lambda t, p: (started_client(t), collected_client(t, p, session=SESSION + 1)), True, False),
    ("the later call polled a session that only starts with the same digits",
     lambda t, p: (started_client(t), collected_client(t, p, session=SESSION * 10)), True, False),
    ("the later call does not poll at all", lambda t, p: (started_client(t), collected_client(t, p, source="text('collected')")), True, False),
    ("the first call had already finished", lambda t, p: (finished_first(t), collected_client(t, p)), True, False),
    ("the first call names a session and also the exit code of a process that ended", lambda t, p: (exited_with_session(t), collected_client(t, p)),
     True, False),
    ("the call that polled came before the call that left the client running", lambda t, p: (collected_client(t, p), started_client(t)),
     True, False),
    ("the first call names a session as a boolean", lambda t, p: (started_client(t, session=True), collected_client(t, p, session=1)), True, False),
    ("a call that was not the client's start left a process running, and a later call polled that process",
     lambda t, p: (started_client(t), started_client(t, "other", SESSION + 1, source=collecting_source(SESSION + 1)),
                   collected_client(t, p, session=SESSION + 1)), True, False),
    ("the first call names a session that no program can poll", lambda t, p: (started_client(t, session=-1), collected_client(t, p, session=1)),
     True, False),
])
def test_the_qualification_answer_is_collected_only_when_a_first_call_left_the_client_running_and_a_later_one_polled_it(
        preflighted: Preflighted, name: str, build, shown: bool, collected: bool) -> None:
    """``shown`` is what the proof's own check says of the same rollout: an answer printed by any ``exec`` call counts there, which is
    why the single final output with the marker, taken alone, is insufficient evidence of a yielded process."""
    trace, port, records_, start = preflighted.trace, preflighted.port, preflighted.records, preflighted.start
    receipt = {"marker": "m" * 32, "delay_seconds": 30, "checks": {"scratch_write": "ok"}}
    printed = canonical_json({"accepted": True, "detail": {"qualification": receipt}})
    assert port.qualification_collected(records_, start, receipt, CLIENT) is False
    assert port.receipt_shown(records_, start, "qualification", receipt) is False
    build(trace, printed)
    assert port.receipt_shown(records_, start, "qualification", receipt) is shown, name
    assert port.qualification_collected(records_, start, receipt, CLIENT) is collected, name


START, POLL = starting_source(), collecting_source(SESSION)


@pytest.mark.parametrize("name, first, later, collected", [
    ("the two programs", START, POLL, True),
    ("the first program ends in a line break", START + "\n", POLL, True),
    ("the second program ends in blank lines and spaces", START, POLL + "\n\n  \t", True),
    ("the poll is named in a comment and a cached result is printed", START,
     f"// tools.write_stdin({{session_id: {SESSION}}})\ntext(JSON.stringify(cached));", False),
    ("the poll is named in a string and a cached result is printed", START,
     f'const unused = "tools.write_stdin({{session_id: {SESSION}}})"; text(JSON.stringify(cached));', False),
    ("the session is a sum", START, altered(POLL, f"session_id: {SESSION},", f"session_id: {SESSION} + 1,"), False),
    ("the session is an exponent", START, altered(POLL, f"session_id: {SESSION},", f"session_id: {SESSION}e1,"), False),
    ("the session has a leading zero", START, altered(POLL, f"session_id: {SESSION},", f"session_id: 0{SESSION},"), False),
    ("the session is hexadecimal", START, altered(POLL, f"session_id: {SESSION},", f"session_id: {hex(SESSION)},"), False),
    ("the session is a string", START, altered(POLL, f"session_id: {SESSION},", f'session_id: "{SESSION}",'), False),
    ("another variable is printed", START, altered(POLL, "JSON.stringify(r)", "JSON.stringify(cached)"), False),
    ("the result is changed before it is printed", START, altered(POLL, "text(JSON.stringify(r));", "r.output = '';\ntext(JSON.stringify(r));"), False),
    ("characters are sent to the process", START, altered(POLL, 'chars: ""', 'chars: "q\\n"'), False),
    ("the poll yields at another time", START, altered(POLL, "330000", "1000"), False),
    ("the poll has no first line", START, POLL.split("\n", 1)[1], False),
    ("a statement comes before the poll", START, "const cached = 1;\n" + POLL, False),
    ("a statement comes after the poll", START, POLL + "\ntext('done');", False),
    ("a comment comes after the poll", START, POLL + " // done", False),
    ("a space comes before the poll", START, " " + POLL, False),
    ("the lines of the poll end in carriage returns", START, POLL.replace("\n", "\r\n"), False),
    ("the first call started another command", launch.start_program("sleep 60"), POLL, False),
    ("the first call started another request of this client", launch.start_program(f"{launch.client_command(CLIENT)} advance --reading r.json"),
     POLL, False),
    ("the first call started the qualification request of another client", starting_source("/elsewhere/relay_client.py"), POLL, False),
    ("the first call ran the client with another interpreter", launch.start_program(f"{launch.XCODE_SHIM} -I -B {CLIENT} qualify_session"),
     POLL, False),
    ("the first call went on after the client's command", launch.start_program(f"{launch.client_command(CLIENT)} qualify_session; sleep 60"),
     POLL, False),
    ("a statement comes after the first program", START + "\ntext('x');", POLL, False),
    ("the first program yields at another time", altered(START, "20000", "1000"), POLL, False),
    ("the first program has no first line", START.split("\n", 1)[1], POLL, False),
])
def test_the_qualification_answer_is_collected_only_through_the_two_programs_the_run_agent_is_told_to_write(
        preflighted: Preflighted, name: str, first: str, later: str, collected: bool) -> None:
    """The check compares the whole recorded source of each call with its program, so every text that only contains the program, or a
    call to the right session, or an expression for it, or that starts something else, gives no evidence. The answer is shown in the rollout in
    each case; what differs is the source of the calls."""
    trace, port, records_, start = preflighted.trace, preflighted.port, preflighted.records, preflighted.start
    receipt = {"marker": "m" * 32, "delay_seconds": 30, "checks": {"scratch_write": "ok"}}
    started_client(trace, source=first)
    collected_client(trace, canonical_json({"accepted": True, "detail": {"qualification": receipt}}), source=later)
    assert port.receipt_shown(records_, start, "qualification", receipt) is True, name
    assert port.qualification_collected(records_, start, receipt, CLIENT) is collected, name


# What a JavaScript engine does with the programs: the host's tools are doubles that record the call and answer the result they are given.
EXEC_STUB = """
const fs = require('node:fs');
const vm = require('node:vm');
const given = JSON.parse(fs.readFileSync(0, 'utf8'));
const calls = [];
const printed = [];
const context = {
  tools: {
    exec_command: async args => { calls.push({tool: 'exec_command', args}); return given.result; },
    write_stdin: async args => { calls.push({tool: 'write_stdin', args}); return given.result; },
  },
  text: value => printed.push(value),
};
(async () => {
  await vm.runInNewContext('(async () => {\\n' + given.source + '\\n})()', context, {timeout: 1000});
  process.stdout.write(JSON.stringify({calls, printed}));
})().catch(() => { process.exitCode = 1; });
"""
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def executed(tmp_path: Path, source: str, result: dict) -> dict:
    """The tool calls ``source`` makes and the texts it prints when each tool call answers ``result``."""
    stub = tmp_path / "exec_stub.cjs"
    stub.write_text(EXEC_STUB)
    completed = subprocess.run([shutil.which("node"), str(stub)], input=json.dumps({"source": source, "result": result}).encode(),
                               capture_output=True, check=True, cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, timeout=10)
    return json.loads(completed.stdout)


@needs_node
def test_the_programs_do_what_the_check_credits_them_with(tmp_path: Path) -> None:
    """The start program runs the client's command once and prints what that call answered; the poll program polls the one session it
    names, with no input, and prints what that call answered."""
    running = {"chunk_id": "fixture", "wall_time_seconds": 10.0, "session_id": SESSION, "original_token_count": 0, "output": ""}
    started = executed(tmp_path, starting_source(), running)
    assert started["calls"] == [{"tool": "exec_command", "args": {"cmd": f"{launch.client_command(CLIENT)} qualify_session", "yield_time_ms": 10000}}]
    assert [json.loads(text) for text in started["printed"]] == [running]
    finished = {"chunk_id": "fixture", "wall_time_seconds": 31.0, "exit_code": 0, "original_token_count": 30, "output": "{}"}
    polled = executed(tmp_path, collecting_source(SESSION), finished)
    assert polled["calls"] == [{"tool": "write_stdin", "args": {"session_id": SESSION, "chars": "", "yield_time_ms": 300000}}]
    assert [json.loads(text) for text in polled["printed"]] == [finished]


@needs_node
@pytest.mark.parametrize("body, polled", [
    (f"// tools.write_stdin({{session_id: {SESSION}}})\ntext(JSON.stringify(cached));", []),
    (f'const unused = "tools.write_stdin({{session_id: {SESSION}}})"; text(JSON.stringify(cached));', []),
    (f'const r = await tools.write_stdin({{session_id: {SESSION} + 1, chars: ""}}); text(JSON.stringify(r));', [SESSION + 1]),
    (f'const r = await tools.write_stdin({{session_id: {SESSION}e1, chars: ""}}); text(JSON.stringify(r));', [SESSION * 10]),
    (POLL, [SESSION]),
])
def test_the_output_a_source_really_printed_is_collected_only_when_the_source_is_the_program(
        preflighted: Preflighted, tmp_path: Path, body: str, polled: list[int]) -> None:
    """Each body is run, and the output the rollout holds for it is the text it printed, not an output made up for the test. Only the
    poll program, which polls the session the first call left running, gives evidence; the others print a result the same way and
    did not poll that session."""
    trace, port, records_, start = preflighted.trace, preflighted.port, preflighted.records, preflighted.start
    receipt = {"marker": "m" * 32, "delay_seconds": 30, "checks": {"scratch_write": "ok"}}
    result = {"exit_code": 0, "output": canonical_json({"accepted": True, "detail": {"qualification": receipt}})}
    source = body if body == POLL else f"const cached = {json.dumps(result)};\n{body}"
    ran = executed(tmp_path, source, result)
    assert [call["args"]["session_id"] for call in ran["calls"]] == polled
    assert len(ran["printed"]) == 1 and json.loads(ran["printed"][0]) == result
    started_client(trace)
    append_trace(trace, [item("custom_tool_call", name="exec", call_id="collect", input=source),
                         item("custom_tool_call_output", call_id="collect", output=[{"type": "input_text", "text": ran["printed"][0]}])])
    assert port.receipt_shown(records_, start, "qualification", receipt) is True
    assert port.qualification_collected(records_, start, receipt, CLIENT) is (body == POLL)


def test_a_receipt_shown_in_a_call_that_began_before_the_automatic_turn_is_not_shown(case: Case, monkeypatch) -> None:
    """The proof takes a receipt only from a call begun and finished in an active automatic Goal turn; the check keeps that rule."""
    life = Lifecycle(case, monkeypatch)
    code, out = life.go("preflight_start", "--reading", life.reading())
    assert code == 0, out
    receipt = {"marker": "m" * 32, "delay_seconds": 30, "checks": {}}
    life.shown("early", canonical_json({"accepted": True, "detail": {"qualification": receipt}}))  # still the first turn
    append_trace(life.trace, [event("task_complete", turn_id="first-turn"), event("task_started", turn_id="automatic-turn"),
                              case.goal_continuation(life.run)])
    code, out = life.go("preflight_finish", "--reading", life.reading())
    assert code == 0, out
    port, records_ = control.BenchResearch(), control.records_of(life.run, case.ports)
    start = json.loads((life.run.dir / "preflight-start.json").read_text())
    assert port.receipt_shown(records_, start, "qualification", receipt) is False
    life.shown("late", canonical_json({"accepted": True, "detail": {"qualification": receipt}}))  # the same output, in the automatic turn
    assert port.receipt_shown(records_, start, "qualification", receipt) is True
    # A call begun in the automatic turn whose output is recorded after the turn ended is not shown either: the turn is no longer active.
    other = {"marker": "o" * 32, "delay_seconds": 30, "checks": {}}
    append_trace(life.trace, [item("custom_tool_call", name="exec", call_id="over", input="client"), event("task_complete", turn_id="automatic-turn"),
                              execution_text(canonical_json({"accepted": True, "detail": {"qualification": other}}), "over")])
    assert port.receipt_shown(records_, start, "qualification", other) is False


def test_the_native_turn_port_reads_the_rollout_with_the_proofs_own_observer(preflighted: Preflighted) -> None:
    trace, port, records_, start = preflighted.trace, preflighted.port, preflighted.records, preflighted.start
    assert port.native_turn(records_, start) == ("automatic-turn", True)
    append_trace(trace, [event("task_complete", turn_id="automatic-turn")])
    assert port.native_turn(records_, start) == ("automatic-turn", False)
    append_trace(trace, [event("task_started", turn_id="later-turn")])
    assert port.native_turn(records_, start) == ("later-turn", False)  # a new turn is not an automatic one until Codex re-enters the Goal
    append_trace(trace, [event("user_message", message="continue")])
    with pytest.raises(RecordIntegrityError):
        port.native_turn(records_, start)


def collect_registration(rig: Rig) -> dict:
    key = rig.put("register", rig.goal())
    answer = rig.answer(key)
    assert answer["accepted"] and not answer["replayed"] and not answer["detail"]["finished"]
    assert answer["detail"]["registration"]["created"] is True and "terminal" not in answer["detail"]
    assert not rig.world.spawner.argvs and control.advance_steps(rig.run) == (set(), set())
    rig.ack(key)
    rig.relay.poll()
    return answer["detail"]["registration"]


def test_a_live_run_must_register_before_its_first_advance(world: World, monkeypatch) -> None:
    rig, _ = started(world)
    decode = world.research.decode
    monkeypatch.setattr(world.research, "decode", lambda *args: replace(decode(*args), live=True))
    refused = rig.say("advance", rig.goal())
    assert not refused["accepted"] and refused["detail"] == {"detail": ["register_first"]}
    assert not world.spawner.argvs and not control.registered(rig.run)
    assert not batch(rig)["accepted"]
    world.research.show("registration", collect_registration(rig))
    assert not batch(rig)["accepted"]
    repeated = rig.say("register", rig.goal())
    assert not repeated["accepted"] and "registration" not in repeated["detail"]
    assert not world.spawner.argvs
    rig.turns.state = ("next-automatic-turn", True)
    first = rig.say("advance", rig.goal())
    assert first["accepted"] and "registration" not in first["detail"]
    assert len(world.spawner.argvs) == world.research.calls.count("register") == 1


def test_registration_needs_the_client_acknowledgement_as_well_as_the_trace(world: World) -> None:
    rig, _ = started(world)
    answer = rig.say("register", rig.goal())
    world.research.show("registration", answer["detail"]["registration"])
    refused = rig.say("advance", rig.goal())
    assert not refused["accepted"] and not world.spawner.argvs
    rig.clock.advance(relay_module.ACK_SECONDS + 1)
    rig.relay.poll()
    assert rig.run.current().operational.reason == "receipt_invalid"


def test_register_only_checks_the_submission_and_bound_thread(world: World) -> None:
    rig = opened(world)
    assert rig.say("preflight_start", rig.goal())["accepted"]
    assert rig.say("preflight_finish", rig.goal())["accepted"]
    assert rig.qualify()["accepted"]
    assert rig.say("register", rig.goal())["reason"] == "submission_required"
    assert rig.say("submit", files_payload({"src/protocol.rs": exact_text(world)}))["accepted"]
    assert rig.say("register", rig.goal(threadId="foreign"))["reason"] == "goal_reading_invalid"
    assert not control.registered(rig.run) and not world.spawner.argvs


@pytest.mark.parametrize("later", [("b", True), ("a", False), None])
def test_register_cannot_cross_a_turn_before_showing_its_receipt(world: World, later) -> None:
    rig, _ = started(world)
    world.research.hooks["register"] = lambda: setattr(rig.turns, "state", later)
    answer = rig.say("register", rig.goal())
    assert "registration" not in answer["detail"] and not world.spawner.argvs
    assert rig.run.current().operational.reason == "receipt_invalid"


def test_register_cannot_reissue_a_stale_receipt(world: World) -> None:
    rig, _ = started(world)
    world.research.registered = True
    answer = rig.say("register", rig.goal())
    assert not answer["accepted"] and "registration" not in answer["detail"]
    assert not world.spawner.argvs and rig.run.current().operational.reason == "receipt_invalid"


def test_a_stop_between_registration_and_advance_spends_nothing(world: World) -> None:
    rig, _ = started(world)
    world.research.show("registration", collect_registration(rig))
    assert rig.say("stop", {"reason": "agent_stop"})["accepted"]
    assert not rig.say("advance", rig.goal())["accepted"] and not batch(rig)["accepted"]
    assert not world.spawner.argvs


def automatic_turn(life: Lifecycle, previous: str, current: str) -> None:
    message = life.case.goal_continuation(life.run)
    message["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"] = current
    append_trace(life.trace, [event("task_complete", turn_id=previous), event("task_started", turn_id=current), message])


@pytest.mark.parametrize("delivery", ["missing", "next_turn"])
def test_no_child_starts_without_the_registration_output_in_the_original_turn(case: Case, monkeypatch, delivery: str) -> None:
    life = Lifecycle(case, monkeypatch)
    life.through_preflight()
    life.qualify()
    assert life.submit()[0] == 0
    append_trace(life.trace, [item("custom_tool_call", name="exec", call_id="register", input="client")])
    code, printed = life.go("register", "--reading", life.reading())
    assert code == 0 and "registration" in json.loads(printed)["detail"]
    if delivery == "next_turn":
        automatic_turn(life, "automatic-turn", "new-turn")
        append_trace(life.trace, [execution_text(printed, "register")])
    code, printed = life.go("advance", "--reading", life.reading())
    assert code != 0 and not json.loads(printed)["accepted"]
    assert not case.advanced and life.run.current().operational.reason == "receipt_invalid"


def test_turn_changes_during_product_checks_preserve_the_receipt_and_each_attempt(tmp_path: Path, monkeypatch) -> None:
    """Reproduce two automatic turns while the first child runs. Registration must already be visible before it starts."""
    from bench import test_research as trials

    trials.scale_policy(monkeypatch, trials.SMALL_TASKS, trials.SMALL_REPETITIONS, trials.SMALL_BLOCKS)
    count = trials.attempts_in(1)
    monkeypatch.setattr(control, "SCHEDULED_STARTS", count)
    fixture = trials.execution_double(trials.build_case(tmp_path), monkeypatch)
    target = Case(fixture, tmp_path, attempt_limit=count)
    name = "src/protocol.rs"
    proposal = replace(target.brief(), allowed_files=(name,), mechanism="Shorten the command guide.")
    monkeypatch.setattr(target, "brief", lambda: proposal)
    launch_child = target.ports.popen

    def slow_check(argv, **options):
        if not target.advanced:
            automatic_turn(life, "automatic-turn", "middle")
            automatic_turn(life, "middle", "last")
        return launch_child(argv, **options)

    target.ports = replace(target.ports, popen=slow_check)
    life = Lifecycle(target, monkeypatch)
    life.through_preflight()
    life.qualify()
    (Path(life.relay.paths.export) / name).write_bytes(b"New guide.\n")
    assert life.go("submit", "--root", life.relay.paths.export, name)[0] == 0
    code, printed = life.go("register", "--reading", life.reading())
    assert code == 0 and not fixture["counts"] and not target.advanced
    life.shown("register", printed)
    start = control.preflight_start_of(life.run)
    records_ = control.records_of(life.run, target.ports)
    assert not records_.live and not target.spec.live
    receipt = json.loads(printed)["detail"]["registration"]
    assert control.BenchResearch().receipt_shown(records_, start, "registration", receipt)
    code, printed = life.go("advance", "--reading", life.reading())
    assert code == 0 and json.loads(printed)["detail"]["started_attempts"] == 1
    assert "registration" not in json.loads(printed)["detail"] and len(fixture["counts"]) == len(target.advanced) == 1
    life.shown("first", printed)
    code, printed = life.go("finish_evaluation", "--reading", life.reading())
    result = json.loads(printed)["detail"]
    assert code == 0 and result["finished"] and "terminal" in result and "registration" not in result
    assert len(fixture["counts"]) == len(set(fixture["counts"])) == len(target.advanced) == count
    life.shown("terminal", printed)
    life.relay.poll()
    assert not life.relay.pending
    target.ledger = replace(target.ledger, research_ids=frozenset({life.run.claim.research_id}))
    closed = control.close_run(life.run.id, binding=target.binding, ports=target.ports)
    assert closed.accepted and closed.outcome is Outcome.CLOSED and closed.detail["terminal"] == "completed"
    assert research.verify_continuation(target.output, start)["continuation_verified"] is True
    report = research.report_research(target.output)
    assert report["started_attempts"] == report["completed_attempts"] == count and len(report["decisions"]) == 1
