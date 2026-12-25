"""The durable run records and the stop path, with real files and real processes and no research controller.

Everything here runs without ``bench.harness`` or ``bench.research`` except the one test of the hold vocabulary, which asks
research for it on purpose.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import signal
import stat
import struct
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import records  # noqa: E402
import usage  # noqa: E402
from bench import claude_shell  # noqa: E402
from bench.claude_shell import ContainmentError, ProcessIdentity, process_state  # noqa: E402
from bench.manifest import canonical_json, sha256_file, sha256_text  # noqa: E402
from bench.trial_records import RecordIntegrityError  # noqa: E402
from bench import research  # noqa: E402
from records import (Accounting, Chain, Claim, Continuation, Operational, Outcome, OutcomeRecord, OwnedRecord, Refusal,  # noqa: E402
                     Refused, Scientific, StopReceipt, Store)

PYTHON = [sys.executable, "-I", "-c"]
SLEEP = "import time; time.sleep(120)"


def hexed(label: str) -> str:
    return sha256_text(label)


@dataclass
class Ending:
    """The stop path's two needs as a double: it records what it was asked to end and keeps a clock the test sets."""

    time: float = 5000.0
    ended: list[ProcessIdentity] = None

    def __post_init__(self) -> None:
        self.ended = []

    def end_owned(self, identity: ProcessIdentity) -> str:
        self.ended.append(identity)
        return "interrupted"

    def clock(self) -> float:
        return self.time


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(Path(os.path.realpath(tmp_path)) / "state")


def new_run(store: Store, *, slot: int = 1, label: str = "a", admitted_at: int = 1000) -> records.Run:
    claim = Claim(hexed(label + " request"), "study", slot, "resource", hexed("brief"), hexed("key"), (), hexed("policy"),
                  hexed(label + " authority"), "a" * 40, hexed("tree"), hexed("identities"), hexed("evidence"),
                  hexed(label + " research"), hexed(label + " grant"), admitted_at)
    records.write_once(store.claim_path(slot), records.json_bytes(claim))
    return store.run(claim)


def advance_to(run: records.Run, chain: Chain, *outcomes: tuple, start: float = 1000.0) -> float:
    """Append ``(outcome, phase)`` pairs ten seconds apart; returns the last stamp."""
    at = start
    for outcome, phase in outcomes:
        at += 10
        run.append(chain, outcome, evidence=hexed("e"), phase=phase, at=at)
    return at


def hold(path: Path):
    """The run lock held by this test, as another process would hold it."""
    return records.lock(path, Refusal.RUN_BUSY)


def restore_interrupt() -> None:
    """A child of a test run started as a background job would inherit an ignored SIGINT, which these tests rely on."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def live_child(code: str = SLEEP) -> subprocess.Popen:
    return subprocess.Popen([*PYTHON, code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, preexec_fn=restore_interrupt)


def identity_of(process: subprocess.Popen) -> ProcessIdentity:
    return process_state(process.pid).identity


def alive(pid: int) -> bool:
    """Whether the process runs: one that has ended and is not yet reaped, or is gone, does not."""
    state = process_state(pid)
    return state is not None and state.status != records.SZOMB


def dead(pid: int, seconds: float = 30) -> bool:
    """Wait for the process to end, and say whether it had when ``seconds`` were up."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


def test_the_open_outcomes_are_those_of_a_run_whose_session_may_still_act() -> None:
    assert records.OPEN_OUTCOMES == (Outcome.AWAITING_GOAL, Outcome.AWAITING_PREFLIGHT, Outcome.ACTIVE)
    assert set(Outcome) - set(records.OPEN_OUTCOMES) == {Outcome.REFUSED_BEFORE_START, Outcome.STOPPED, Outcome.CLOSED}


def test_the_outcome_vocabulary_is_closed_and_decoded_strictly() -> None:
    assert {member.value for member in Outcome} == {"refused_before_start", "awaiting_goal", "awaiting_preflight", "active", "stopped",
                                                    "closed"}
    record = OutcomeRecord(Outcome.ACTIVE, hexed("r"), hexed("run"), hexed("e"), 1, None, (),
                           Operational(usage.Phase.EVALUATION, 1.0, 2.0, None, "unchecked"), Scientific(), Accounting(), Continuation())
    raw = json.loads(records.json_bytes(record))
    assert OutcomeRecord.from_dict(raw) == record
    for change in ({"outcome": "finished"}, {"outcome": "running"}, {"outcome": "Active"}, {"outcome": ""}, {"screen": "Working"},
                   {"sequence": 0}, {"run_id": None}, {"operational": {**raw["operational"], "phase": "admission"}},
                   {"operational": {**raw["operational"], "started_at": 3.0}}, {"operational": {**raw["operational"], "ownership": "ok"}},
                   {"scientific": {**raw["scientific"], "forecast": "likely"}},
                   {"scientific": {**raw["scientific"], "falsifier": "maybe"}},
                   {"accounting": {"snapshot_sha256": "short", "usage_known": None}}):
        with pytest.raises(RecordIntegrityError):
            OutcomeRecord.from_dict({**raw, **change})
    with pytest.raises(RecordIntegrityError):
        OutcomeRecord.from_dict({key: value for key, value in raw.items() if key != "continuation"})


def test_a_time_is_finite_and_not_negative() -> None:
    for bad in (-1, float("nan"), float("inf"), "1", None, True):
        with pytest.raises(RecordIntegrityError):
            records.stamp(bad, "time")
        with pytest.raises(RecordIntegrityError):
            Operational(usage.Phase.GOAL, bad, 5.0, None, "unchecked")
    assert records.stamp(3, "time") == 3.0 and isinstance(records.stamp(3, "time"), float)


def test_a_store_root_may_not_pass_through_a_symlink(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
    assert Store(tmp_path / "real/state").root == tmp_path / "real/state"
    with pytest.raises(RecordIntegrityError):
        Store(tmp_path / "alias/state")


def test_make_takes_its_field_names_from_the_class_and_wraps_every_decoding_fault() -> None:
    @dataclass(frozen=True)
    class Item:
        name: str
        tags: tuple[str, ...]
        parent: Operational | None
        phase: usage.Phase

    raw = {"name": "n", "tags": ["a", "b"], "parent": None, "phase": "goal"}
    made = records.make(Item, raw, "item", tags=records.sequence(), parent=records.optional(records.nested(Operational, "parent")),
                        phase=usage.Phase)
    assert made == Item("n", ("a", "b"), None, usage.Phase.GOAL)
    for bad in ({**raw, "extra": 1}, {"name": "n"}, {**raw, "tags": ("a",)}, {**raw, "tags": "ab"}, {**raw, "phase": "elsewhere"},
                {**raw, "parent": {"phase": "goal"}}, [raw]):
        with pytest.raises(RecordIntegrityError):
            records.make(Item, bad, "item", tags=records.sequence(), parent=records.optional(records.nested(Operational, "parent")),
                         phase=usage.Phase)


def test_a_stop_reason_is_a_closed_word_or_a_hold_of_research() -> None:
    run, request = hexed("run"), hexed("request")
    for reason in (*records.STOP_REASONS, *records.CONTROLLER_STOP_REASONS):
        assert StopReceipt(run, request, 1, reason).reason == reason
    for reason in ("because", "", "hold", "agent_stop ", "AGENT_STOP", "hold:", "manager_restart", "admission"):
        with pytest.raises(RecordIntegrityError):
            StopReceipt(run, request, 1, reason)
    for bad in ({"sequence": -1}, {"run_id": "run"}, {"request_sha256": "x"}):
        with pytest.raises(RecordIntegrityError):
            StopReceipt(**{"run_id": run, "request_sha256": request, "sequence": 1, "reason": "agent_stop", **bad})


def test_a_hold_reason_names_a_code_in_the_research_vocabulary() -> None:
    run, request = hexed("run"), hexed("request")
    assert "canary_failed" in research.HOLD_CODES
    assert StopReceipt(run, request, 1, "hold:canary_failed").reason == "hold:canary_failed"
    for reason in ("hold:made_up", "hold:", "hold:canary_failed ", "hold:" + "x" * 90):
        with pytest.raises(RecordIntegrityError):
            StopReceipt(run, request, 1, reason)


def test_a_hold_receipt_is_not_valid_where_research_cannot_be_loaded(monkeypatch) -> None:
    run, request = hexed("run"), hexed("request")
    monkeypatch.setitem(sys.modules, "bench.research", None)  # an import of it now fails
    for code in ("canary_failed", "made_up"):
        with pytest.raises(RecordIntegrityError):
            StopReceipt(run, request, 1, f"hold:{code}")
    assert StopReceipt(run, request, 1, "agent_stop").reason == "agent_stop"  # a stop needs no research to be recorded


def test_the_stop_path_imports_neither_the_harness_nor_the_research_controller() -> None:
    code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r); import records; "
            "print(sorted(name for name in sys.modules if name in ('bench.harness', 'bench.research')))"
            % (str(REPO), str(REPO / "loops/research-supervisor")))
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and done.stdout.strip() == "[]", done


def test_a_record_is_written_whole_once_and_a_repeat_must_be_identical(tmp_path: Path) -> None:
    path = tmp_path / "a/b/record.json"
    assert records.write_once(path, b"one\n").created and path.read_bytes() == b"one\n"
    assert not records.write_once(path, b"one\n").created
    with pytest.raises(RecordIntegrityError):
        records.write_once(path, b"two\n")
    assert path.read_bytes() == b"one\n" and [item.name for item in path.parent.iterdir()] == ["record.json"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_streamed_record_is_checked_and_a_short_stream_leaves_nothing(tmp_path: Path) -> None:
    path = tmp_path / "archive/stream.bin"
    written = records.write_once(path, iter([b"ab", b"cd", b"ef"]), mode=0o400)
    assert written.sha256 == records.bytes_digest(b"abcdef") and stat.S_IMODE(path.stat().st_mode) == 0o400
    assert not records.write_once(path, iter([b"abc", b"def"]), mode=0o400).created
    with pytest.raises(RecordIntegrityError):
        records.write_once(path, iter([b"abc"]), mode=0o400)

    def broken():
        yield b"partial"
        raise OSError("the source failed")

    with pytest.raises(OSError):
        records.write_once(tmp_path / "archive/other.bin", broken())
    assert not (tmp_path / "archive/other.bin").exists() and [item.name for item in path.parent.iterdir()] == ["stream.bin"]


def test_a_replaced_file_is_whole_old_or_new_reaches_the_disk_and_leaves_nothing_beside_it(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "state.json"
    previous = os.umask(0)
    try:
        records.replace_file(path, b"one\n")
        assert path.read_bytes() == b"one\n" and stat.S_IMODE(path.stat().st_mode) == 0o644
        synced: list[Path] = []
        monkeypatch.setattr(records, "fsync_directory", lambda directory: synced.append(directory))
        records.replace_file(path, b"two\n", mode=0o600)  # the new bytes replace the old whole; the mode is the one given to the new file
        assert path.read_bytes() == b"two\n" and stat.S_IMODE(path.stat().st_mode) == 0o600 and synced == [tmp_path]
    finally:
        os.umask(previous)
    assert [item.name for item in tmp_path.iterdir()] == ["state.json"]


def test_a_file_is_opened_for_reading_only_when_it_is_a_regular_file_reached_without_a_link(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"x")
    (tmp_path / "link").symlink_to(tmp_path / "file")
    (tmp_path / "directory").mkdir()
    os.mkfifo(tmp_path / "pipe")
    descriptor, info = records.open_regular(tmp_path / "file")
    try:
        assert os.read(descriptor, 10) == b"x" and info.st_size == 1
    finally:
        os.close(descriptor)
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        descriptor, _ = records.open_regular("file", dir_fd=directory)  # a name in a directory the caller holds
        os.close(descriptor)
        for refused in ("directory", "pipe"):  # a pipe is not waited for
            with pytest.raises(records.NotRegularFile):
                records.open_regular(refused, dir_fd=directory)
    finally:
        os.close(directory)
    with pytest.raises(OSError) as linked:
        records.open_regular(tmp_path / "link")
    assert not isinstance(linked.value, records.NotRegularFile)  # the open itself refuses a link
    with pytest.raises(FileNotFoundError):
        records.open_regular(tmp_path / "absent")


def test_a_record_reaches_the_disk_before_it_is_reported(tmp_path: Path, monkeypatch) -> None:
    synced: list[Path] = []
    monkeypatch.setattr(records, "fsync_directory", lambda directory: synced.append(directory))
    records.write_once(tmp_path / "x/one.json", b"1")
    records.write_once(tmp_path / "x/two.json", iter([b"2"]), mode=0o400)
    records.write_once(tmp_path / "x/one.json", b"1")
    assert synced == [tmp_path / "x", tmp_path / "x"]  # not for the repeat, which wrote nothing


def test_a_record_file_is_flushed_before_it_is_linked_and_its_directory_after(tmp_path: Path, monkeypatch) -> None:
    flushed: list[str] = []
    real = os.fsync

    def spying(descriptor):
        flushed.append("directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file")
        real(descriptor)

    monkeypatch.setattr(os, "fsync", spying)
    records.write_once(tmp_path / "x/one.json", b"1")
    assert flushed == ["file", "directory"]


def test_every_directory_made_for_a_record_is_private_whatever_the_umask(tmp_path: Path) -> None:
    previous = os.umask(0)
    try:
        records.write_once(tmp_path / "one/two/three/record.json", b"x")
        records.private_directory(tmp_path / "four/five")
        with records.lock(tmp_path / "six/seven/the.lock", Refusal.RUN_BUSY):
            pass
    finally:
        os.umask(previous)
    for name in ("one", "one/two", "one/two/three", "four", "four/five", "six", "six/seven"):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o700, name


def test_reading_a_record_refuses_a_symlinked_path_and_a_missing_file(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.json").write_text('{"k": 1}')
    (tmp_path / "alias").symlink_to(real, target_is_directory=True)
    assert records.load(real / "a.json") == {"k": 1}
    for path in (tmp_path / "alias/a.json", real / "missing.json", real):
        with pytest.raises(RecordIntegrityError):
            records.load(path)


def test_a_second_lock_holder_is_refused_and_never_queued(tmp_path: Path) -> None:
    path = tmp_path / "locks/run.lock"
    with records.lock(path, Refusal.RUN_BUSY):
        assert records.lock_held(path)
        with pytest.raises(Refused) as error, records.lock(path, Refusal.ADMISSION_BUSY):
            pass
        assert error.value.reason is Refusal.ADMISSION_BUSY
        with records.lock_or_none(path) as free:
            assert free is False
    assert not records.lock_held(path)
    with records.lock_or_none(path) as free:
        assert free is True


def test_a_probe_of_a_lock_that_does_not_exist_creates_nothing(tmp_path: Path) -> None:
    assert records.lock_held(tmp_path / "absent/run.lock") is False
    assert not (tmp_path / "absent").exists()
    assert records.lock_held(tmp_path / "missing.lock") is False  # the directory exists; the probe still makes no file
    assert list(tmp_path.iterdir()) == []


def test_an_error_inside_a_lock_passes_through_instead_of_becoming_a_runtime_error(tmp_path: Path) -> None:
    for refusal in (Refused(Refusal.NOT_IN_STATE), ValueError("body failed")):
        with pytest.raises(type(refusal)):
            with records.lock_or_none(tmp_path / "x.lock") as free:
                assert free
                raise refusal
    with pytest.raises(Refused):
        with records.lock(tmp_path / "y.lock", Refusal.RUN_BUSY):
            raise Refused(Refusal.RUN_STOPPED)
    assert not records.lock_held(tmp_path / "x.lock") and not records.lock_held(tmp_path / "y.lock")


def test_every_outcome_carries_a_usage_phase_and_the_times_that_bound_it(store: Store) -> None:
    run = new_run(store, admitted_at=1000)
    chain = Chain()
    first = run.append(chain, Outcome.AWAITING_GOAL, evidence=hexed("e"), phase=usage.Phase.PREPARATION, at=1010.5)
    second = run.append(chain, Outcome.AWAITING_PREFLIGHT, evidence=hexed("e"), phase=usage.Phase.GOAL, at=1030.25)
    assert (first.operational.started_at, first.operational.ended_at) == (1000.0, 1010.5)  # the first phase starts at the claim
    assert (second.operational.started_at, second.operational.ended_at) == (1010.5, 1030.25)  # and each next one where the last ended
    with pytest.raises(RecordIntegrityError):
        run.append(chain, Outcome.ACTIVE, evidence=hexed("e"), phase="admission", at=1040)
    with pytest.raises(ValueError):
        run.append(chain, Outcome.ACTIVE, evidence=hexed("e"), phase=usage.Phase("elsewhere"), at=1040)
    assert [item.outcome for item in run.outcomes().records] == [Outcome.AWAITING_GOAL, Outcome.AWAITING_PREFLIGHT]


def test_phase_intervals_are_rebuilt_from_the_chain_and_a_stepped_back_clock_never_runs_backwards(store: Store) -> None:
    run = new_run(store, admitted_at=1000)
    chain = Chain()
    advance_to(run, chain, (Outcome.AWAITING_GOAL, usage.Phase.PREPARATION), (Outcome.AWAITING_PREFLIGHT, usage.Phase.GOAL),
               (Outcome.ACTIVE, usage.Phase.PREFLIGHT))
    run.append(chain, Outcome.ACTIVE, evidence=hexed("e"), phase=usage.Phase.IMPLEMENTATION, at=1000)  # the clock stepped back
    run.append(chain, Outcome.ACTIVE, evidence=hexed("e"), phase=usage.Phase.EVALUATION, at=1100)
    intervals = records.phase_intervals(run, run.outcomes())
    assert [(item.phase, item.start, item.end) for item in intervals] == [
        (usage.Phase.PREPARATION, 1000.0, 1010.0), (usage.Phase.GOAL, 1010.0, 1020.0), (usage.Phase.PREFLIGHT, 1020.0, 1030.0),
        (usage.Phase.EVALUATION, 1030.0, 1100.0)]  # the implementation phase had no length, so it is not an interval
    assert all(item.run == run.id for item in intervals)
    # A usage reader assigns a response inside an interval to that phase and a response across two of them to neither.
    inside = usage._classify(1031.0, 1050.0, intervals)
    across = usage._classify(1015.0, 1025.0, intervals)
    assert (inside, across) == ("evaluation", "mixed")


def test_the_chain_is_verified_end_to_end(store: Store) -> None:
    run = new_run(store)
    chain = Chain()
    advance_to(run, chain, (Outcome.AWAITING_GOAL, usage.Phase.PREPARATION), (Outcome.AWAITING_PREFLIGHT, usage.Phase.GOAL),
               (Outcome.ACTIVE, usage.Phase.PREFLIGHT))
    assert run.outcomes() == chain
    directory = run.dir / "outcomes"
    original = (directory / "0002.json").read_bytes()
    edited = json.loads(original)
    edited["operational"]["reason"] = "elsewhere"  # still a valid record; the next one names the old bytes
    (directory / "0002.json").write_text(canonical_json(edited) + "\n")
    with pytest.raises(RecordIntegrityError):
        run.outcomes()
    (directory / "0002.json").write_bytes(original)
    assert len(run.outcomes().records) == 3
    # A file taken out of the middle, or one renamed, is not a chain.
    (directory / "0002.json").rename(directory / "0009.json")
    with pytest.raises(RecordIntegrityError):
        run.outcomes()
    (directory / "0009.json").rename(directory / "0002.json")
    (directory / "0003.json").rename(directory / "0010.json")  # the content still says sequence 3, but the name does not
    with pytest.raises(RecordIntegrityError):
        run.outcomes()
    (directory / "0010.json").rename(directory / "0003.json")
    # A record that names another run or request, or a sequence that is not its name, is refused although everything else
    # about it is valid; the same record unaltered is accepted, so the refusal is for the field that was changed.
    last = chain.last
    valid = replace(last, sequence=4, previous_sha256=chain.tail,
                    operational=replace(last.operational, started_at=last.operational.ended_at, ended_at=last.operational.ended_at + 1))
    for change, accepted in (({}, True), ({"run_id": hexed("other run")}, False), ({"request_sha256": hexed("other")}, False),
                             ({"sequence": 5}, False)):
        (directory / "0004.json").write_text(canonical_json(records.jsonable(replace(valid, **change))) + "\n")
        if accepted:
            assert len(run.outcomes().records) == 4
        else:
            with pytest.raises(RecordIntegrityError):
                run.outcomes()
        (directory / "0004.json").unlink()
    gap = replace(chain.last, sequence=4, previous_sha256=chain.tail,
                  operational=replace(chain.last.operational, started_at=chain.last.operational.ended_at + 5,
                                      ended_at=chain.last.operational.ended_at + 9))
    (directory / "0004.json").write_text(canonical_json(records.jsonable(gap)) + "\n")
    with pytest.raises(RecordIntegrityError):
        run.outcomes()


def test_outcome_transitions_are_closed(store: Store) -> None:
    run = new_run(store)
    chain = Chain()
    for outcome in (Outcome.AWAITING_PREFLIGHT, Outcome.ACTIVE, Outcome.CLOSED, Outcome.REFUSED_BEFORE_START):
        with pytest.raises(RecordIntegrityError):
            run.append(chain, outcome, evidence=hexed("e"), phase=usage.Phase.GOAL, at=1010)
    assert chain.records == [] and not (run.dir / "outcomes").exists()
    advance_to(run, chain, (Outcome.AWAITING_GOAL, usage.Phase.PREPARATION), (Outcome.AWAITING_PREFLIGHT, usage.Phase.GOAL),
               (Outcome.ACTIVE, usage.Phase.PREFLIGHT), (Outcome.ACTIVE, usage.Phase.IMPLEMENTATION),
               (Outcome.STOPPED, usage.Phase.EVALUATION), (Outcome.CLOSED, usage.Phase.DIAGNOSIS))
    for outcome in Outcome:
        with pytest.raises(RecordIntegrityError):
            run.append(chain, outcome, evidence=hexed("e"), phase=usage.Phase.CLOSURE, at=2000)
    stopped = new_run(store, slot=2, label="b")
    other = Chain()
    advance_to(stopped, other, (Outcome.AWAITING_GOAL, usage.Phase.PREPARATION), (Outcome.STOPPED, usage.Phase.GOAL))
    for outcome in Outcome:
        if outcome is not Outcome.CLOSED:
            with pytest.raises(RecordIntegrityError):
                stopped.append(other, outcome, evidence=hexed("e"), phase=usage.Phase.DIAGNOSIS, at=2000)
    stopped.append(other, Outcome.CLOSED, evidence=hexed("e"), phase=usage.Phase.DIAGNOSIS, at=2000)
    # An illegal step that is chained correctly is still refused when the chain is read.
    forged = OutcomeRecord(Outcome.AWAITING_GOAL, run.claim.request_sha256, run.id, hexed("e"), 7, chain.tail, (),
                           Operational(usage.Phase.GOAL, chain.last.operational.ended_at, chain.last.operational.ended_at + 1, None,
                                       "unchecked"), Scientific(), Accounting(), Continuation())
    records.write_once(run.dir / "outcomes/0007.json", records.json_bytes(forged))
    with pytest.raises(RecordIntegrityError):
        run.outcomes()


def test_the_blocks_are_carried_forward_unless_replaced(store: Store) -> None:
    run = new_run(store)
    chain = Chain()
    run.append(chain, Outcome.AWAITING_GOAL, evidence=hexed("e"), phase=usage.Phase.PREPARATION, at=1010)
    run.append(chain, Outcome.AWAITING_PREFLIGHT, evidence=hexed("e"), phase=usage.Phase.GOAL, at=1020, ownership="clean",
               continuation=Continuation(hexed("preflight"), None))
    run.append(chain, Outcome.ACTIVE, evidence=hexed("e"), phase=usage.Phase.PREFLIGHT, at=1030,
               scientific=Scientific("nominated", "inside", "true", "resource"), accounting=Accounting(hexed("snapshot"), True))
    later = run.append(chain, Outcome.ACTIVE, evidence=hexed("e"), phase=usage.Phase.IMPLEMENTATION, at=1040)
    assert later.operational.ownership == "clean" and later.continuation == Continuation(hexed("preflight"), None)
    assert later.scientific == Scientific("nominated", "inside", "true", "resource") and later.accounting == Accounting(hexed("snapshot"), True)
    assert later.operational.reason is None  # a reason belongs to one record, it is not carried


def test_the_scientific_block_holds_the_researchs_vocabulary_and_the_route() -> None:
    from bench import stats
    for label in (*stats.LABELS, None):
        for route in (*stats.ROUTES, None):
            block = Scientific(label, "inside", "false", route)
            assert records.make(Scientific, json.loads(records.json_bytes(block)), "block") == block
    assert Scientific() == Scientific(None, "unknown", "unknown", None)  # before a close there is neither a label nor a route
    for label in ("retained", "Nominated", "", "none", 0, "label"):
        with pytest.raises(RecordIntegrityError, match="scientific label"):
            Scientific(label)
    for route in ("both", "", "Resource", 1):
        with pytest.raises(RecordIntegrityError, match="scientific route"):
            Scientific("rejected", route=route)
    raw = json.loads(records.json_bytes(Scientific("rejected", "unknown", "unknown", "resource")))
    with pytest.raises(RecordIntegrityError, match="missing or unknown"):
        records.make(Scientific, {key: value for key, value in raw.items() if key != "route"}, "block")


def test_a_refusal_is_preparation_work_that_came_to_nothing(store: Store) -> None:
    request = hexed("request")
    first = store.record_refusal(request, Refusal.QUOTA_UNAVAILABLE, ["stale_observation"], {"quota": {"x": 1}}, started_at=10.0,
                                 ended_at=12.5)
    second = store.record_refusal(request, Refusal.SLOT_CONSUMED, [], {}, started_at=20.0, ended_at=20.0)
    assert (first.sequence, second.sequence) == (1, 2) and first.outcome is Outcome.REFUSED_BEFORE_START and first.run_id is None
    assert first.operational.phase is usage.Phase.PREPARATION and first.operational.reason == "quota_unavailable"
    assert (first.operational.started_at, first.operational.ended_at) == (10.0, 12.5)
    assert sorted(path.name for path in (store.root / "refusals").iterdir()) == ["0001.json", "0002.json"]
    assert OutcomeRecord.from_dict(json.loads((store.root / "refusals/0001.json").read_bytes())) == first


def test_the_claim_files_must_match_their_slots(store: Store) -> None:
    run = new_run(store, slot=2)
    assert store.claims() == [run.claim] and store.claim_for_run(run.id) == run.claim
    assert store.claim_for_request(run.claim.request_sha256) == run.claim and store.claim_for_run(hexed("nobody")) is None
    store.claim_path(2).rename(store.claim_path(3))
    with pytest.raises(RecordIntegrityError):
        store.claims()
    with pytest.raises(RecordIntegrityError):
        Claim.from_dict({**json.loads(records.json_bytes(run.claim)), "slot": 11})


def test_owned_records_and_the_submission_are_read_through_the_run(store: Store) -> None:
    run = new_run(store)
    assert run.owned() == [] and run.submission() is None
    identity = ProcessIdentity(123, 4, 5)
    run.publish("owned/one.json", OwnedRecord("one", identity))
    run.publish("owned/two.json", OwnedRecord("two", None))
    assert run.owned() == [identity]
    run.publish("submission.json", records.Submission(hexed("candidate")[:40], {"src/a.rs": hexed("a")}))
    assert run.submission().files == {"src/a.rs": hexed("a")}
    run.publish("owned/bad.json", {"label": "bad", "identity": {"pid": 1, "seconds": 0, "microseconds": 0}})
    with pytest.raises(RecordIntegrityError):
        run.owned()


def test_a_stop_is_latched_durably_and_settled_once_with_its_owned_work_ended_once(store: Store) -> None:
    run = new_run(store)
    run.publish("owned/advance-0001.json", OwnedRecord("advance-0001", ProcessIdentity(4242, 1, 1)))
    ending = Ending(time=1500.0)
    response = records.request_stop(run, reason="scope_insufficient", sequence=3, ending=ending)
    assert response.accepted and response.outcome is Outcome.STOPPED and not response.replayed and response.reason is None
    assert response.detail == {"settled": True, "ownership": "clean"}
    assert ending.ended == [ProcessIdentity(4242, 1, 1)]  # once, though both the request and the settle could have done it
    receipt = json.loads(run.latch.read_text())
    assert receipt == {"run_id": run.id, "request_sha256": run.claim.request_sha256, "sequence": 3, "reason": "scope_insufficient",
                       "schema": records.SCHEMA, "record": "stop_receipt"}
    stopped = run.current()
    assert stopped.operational.reason == "scope_insufficient" and stopped.evidence_sha256 == sha256_file(run.latch)
    assert (stopped.operational.phase, stopped.operational.ended_at) == (usage.Phase.PREPARATION, 1500.0)
    again = records.request_stop(run, reason="scope_insufficient", sequence=3, ending=ending)
    assert again.accepted and again.replayed and len(ending.ended) == 1 and len(run.outcomes().records) == 1
    with pytest.raises(Refused) as error:
        records.request_stop(run, reason="agent_stop", sequence=4, ending=ending)
    assert error.value.reason is Refusal.STOP_CONFLICT
    assert run.latch.read_text() == json.dumps(receipt, separators=(",", ":"), sort_keys=True) + "\n"


@pytest.mark.parametrize("phase_before,expected", [
    (None, usage.Phase.PREPARATION), (Outcome.AWAITING_GOAL, usage.Phase.GOAL), (Outcome.AWAITING_PREFLIGHT, usage.Phase.PREFLIGHT),
    (Outcome.ACTIVE, usage.Phase.IMPLEMENTATION), ("advance", usage.Phase.EVALUATION)])
def test_a_stop_ends_the_phase_the_run_was_in(store: Store, phase_before, expected) -> None:
    run = new_run(store)
    chain = Chain()
    steps = {None: [], Outcome.AWAITING_GOAL: [(Outcome.AWAITING_GOAL, usage.Phase.PREPARATION)],
             Outcome.AWAITING_PREFLIGHT: [(Outcome.AWAITING_GOAL, usage.Phase.PREPARATION), (Outcome.AWAITING_PREFLIGHT, usage.Phase.GOAL)],
             Outcome.ACTIVE: [(Outcome.AWAITING_GOAL, usage.Phase.PREPARATION), (Outcome.AWAITING_PREFLIGHT, usage.Phase.GOAL),
                              (Outcome.ACTIVE, usage.Phase.PREFLIGHT)]}
    steps["advance"] = [*steps[Outcome.ACTIVE], (Outcome.ACTIVE, usage.Phase.IMPLEMENTATION)]
    last = advance_to(run, chain, *steps[phase_before])
    records.request_stop(run, reason="agent_stop", sequence=1, ending=Ending(time=last + 7))
    stopped = run.current()
    assert stopped.operational.phase is expected and stopped.operational.ended_at == last + 7
    assert stopped.operational.started_at == (last if phase_before is not None else 1000.0)
    assert records.phase_in_progress(stopped) is usage.Phase.DIAGNOSIS  # what comes after a stop is diagnosis, until the close


def test_a_stop_acknowledges_while_the_run_lock_is_held_and_the_holder_settles_it(store: Store) -> None:
    run = new_run(store)
    run.publish("owned/advance-0001.json", OwnedRecord("advance-0001", ProcessIdentity(4242, 1, 1)))
    ending = Ending()
    with run.lock():
        started = time.monotonic()
        response = records.request_stop(run, reason="agent_stop", sequence=1, ending=ending)
        assert time.monotonic() - started < 10
        assert response.accepted and response.detail == {"settled": False, "ownership": "pending"} and run.latch.exists()
        assert ending.ended == [] and run.current() is None  # the holder, not the requester, ends what it owns
        settled = records.settle(run, ending)
    assert settled.outcome is Outcome.STOPPED and ending.ended == [ProcessIdentity(4242, 1, 1)]
    assert records.settle(run, ending) == settled and len(ending.ended) == 1


def test_a_refusal_names_the_outcome_the_run_is_in(store: Store) -> None:
    run = new_run(store)
    assert records.decline(Refusal.RUN_BUSY, run).outcome is None and records.decline(Refusal.UNKNOWN_RUN, None).outcome is None
    chain = Chain()
    advance_to(run, chain, (Outcome.AWAITING_GOAL, usage.Phase.PREPARATION))
    assert records.decline(Refusal.RUN_BUSY, run).outcome is Outcome.AWAITING_GOAL
    assert records.decline(Refusal.RUN_BUSY, run, chain=chain, verb="submit", sequence=3).outcome is Outcome.AWAITING_GOAL


def test_a_stop_is_latched_and_the_owned_work_ended_when_the_outcome_chain_cannot_be_read(store: Store) -> None:
    run = new_run(store)
    advance_to(run, Chain(), (Outcome.AWAITING_GOAL, usage.Phase.PREPARATION))
    identity = ProcessIdentity(4242, 1, 1)
    run.publish("owned/a.json", OwnedRecord("a", identity))
    (run.dir / "outcomes/0001.json").write_text("not a record")
    ending = Ending()
    response = records.request_stop(run, reason="agent_stop", sequence=1, ending=ending)
    assert response.accepted and response.outcome is None and run.latch.exists()
    assert response.detail == {"settled": False, "ownership": "clean"} and ending.ended == [identity]


def test_a_stop_of_a_closed_run_changes_nothing(store: Store) -> None:
    run = new_run(store)
    chain = Chain()
    advance_to(run, chain, (Outcome.AWAITING_GOAL, usage.Phase.PREPARATION), (Outcome.STOPPED, usage.Phase.GOAL),
               (Outcome.CLOSED, usage.Phase.DIAGNOSIS))
    response = records.request_stop(run, reason="agent_stop", sequence=9, ending=Ending())
    assert response.accepted and response.replayed and response.outcome is Outcome.CLOSED and not run.latch.exists()


def test_settle_does_nothing_without_a_latch_and_a_damaged_latch_still_stops(store: Store) -> None:
    run = new_run(store)
    ending = Ending()
    assert records.settle(run, ending) is None and run.current() is None
    run.latch.parent.mkdir(parents=True, exist_ok=True)
    run.latch.write_text(json.dumps({"run_id": hexed("another run"), "request_sha256": run.claim.request_sha256, "sequence": 1,
                                     "reason": "agent_stop", "schema": records.SCHEMA, "record": "stop_receipt"}))
    stopped = records.settle(run, ending)
    assert stopped.outcome is Outcome.STOPPED and stopped.operational.reason == "receipt_invalid"
    assert records.standing(run).sequence == 0


def test_a_stop_by_request_before_admission_spends_nothing_and_follows_a_later_claim(store: Store) -> None:
    request = hexed("a request")
    ending = Ending()
    response = records.request_stop_before_admission(store, request, reason="agent_stop", sequence=1, ending=ending)
    assert response.accepted and response.run_id is None and response.outcome is Outcome.REFUSED_BEFORE_START and not response.replayed
    assert store.claims() == [] and (store.root / "refusals/0001.json").is_file()
    assert records.request_stop_before_admission(store, request, reason="agent_stop", sequence=1, ending=ending).replayed
    with pytest.raises(Refused):
        records.request_stop_before_admission(store, request, reason="scope_insufficient", sequence=1, ending=ending)
    run = new_run(store, label="b")
    followed = records.request_stop_before_admission(store, run.claim.request_sha256, reason="agent_stop", sequence=2, ending=ending)
    assert followed.run_id == run.id and followed.outcome is Outcome.STOPPED and run.latch.exists()


def test_a_stop_names_a_run_or_a_request_and_only_an_agent_reason(store: Store) -> None:
    run = new_run(store)
    ending = Ending()
    assert records.stop(store, run_id=hexed("nobody"), request_sha256=None, reason="agent_stop", sequence=1,
                        ending=ending).reason is Refusal.UNKNOWN_RUN
    for reason in ("identity_changed", "hold:canary_failed", "because"):
        with pytest.raises(RecordIntegrityError):
            records.stop(store, run_id=run.id, request_sha256=None, reason=reason, sequence=1, ending=ending)
    assert not run.latch.exists()
    assert records.stop(store, run_id=run.id, request_sha256=None, reason="brief_contract_conflict", sequence=1, ending=ending).accepted
    conflict = records.stop(store, run_id=run.id, request_sha256=None, reason="agent_stop", sequence=2, ending=ending)
    assert not conflict.accepted and conflict.reason is Refusal.STOP_CONFLICT


def test_the_stop_command_needs_only_the_state_root_and_runs_as_a_script(store: Store, capsys) -> None:
    run = new_run(store)
    assert records.main(["stop", "--state-root", str(store.root), "--run", run.id, "--reason", "agent_stop", "--sequence", "2"]) in (0,)
    shown = json.loads(capsys.readouterr().out)
    assert shown["accepted"] is True and shown["outcome"] == "stopped" and run.latch.exists()
    assert records.main(["stop", "--state-root", str(store.root), "--run", hexed("nobody"), "--reason", "agent_stop"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "unknown_run"
    for reason in ("manager_restart", "identity_changed", "hold:canary_failed"):
        with pytest.raises(SystemExit):
            records.main(["stop", "--state-root", str(store.root), "--run", run.id, "--reason", reason])
    capsys.readouterr()
    second = new_run(store, slot=2, label="b")
    script = str(REPO / "loops/research-supervisor/records.py")
    done = subprocess.run([sys.executable, "-I", script, "stop", "--state-root", str(store.root), "--request", second.claim.request_sha256,
                           "--reason", "agent_stop"], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and json.loads(done.stdout)["outcome"] == "stopped" and second.latch.exists(), done


def wait_for_line(process: subprocess.Popen) -> str:
    return process.stdout.readline().decode().strip()


def tree_parent(grandchild_session: bool, *, ignore_interrupt: bool) -> subprocess.Popen:
    """A parent that starts one sleeping child, in its own session or not, prints the child's pid and sleeps. When it does not
    ignore the interrupt it stops its child and exits, as the research controller does for what it owns."""
    code = ("import signal, subprocess, sys, time\n"
            + ("signal.signal(signal.SIGINT, signal.SIG_IGN)\n" if ignore_interrupt else "")
            + f"child = subprocess.Popen([sys.executable, '-I', '-c', {SLEEP!r}], start_new_session={grandchild_session})\n"
            "print(child.pid, flush=True)\n"
            "try:\n    time.sleep(120)\nexcept KeyboardInterrupt:\n    child.kill()\n    child.wait()\n")
    return subprocess.Popen([*PYTHON, code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            start_new_session=True, preexec_fn=restore_interrupt)


def test_ending_a_process_refuses_another_identity_and_ends_the_exact_one() -> None:
    child = live_child()
    try:
        real = identity_of(child)
        with pytest.raises(ContainmentError):
            records.stop_owned(ProcessIdentity(real.pid, real.seconds, real.microseconds + 1), interrupt_seconds=1)
        assert child.poll() is None
        assert records.stop_owned(real, interrupt_seconds=30) == "interrupted"
        assert dead(child.pid) and child.wait(timeout=30) != 0
        assert records.stop_owned(real) == "absent"
    finally:
        child.kill()
        child.wait()


def test_a_changed_identity_is_refused_for_a_process_that_leads_no_session() -> None:
    child = subprocess.Popen([*PYTHON, SLEEP], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             preexec_fn=restore_interrupt)
    try:
        real = identity_of(child)
        with pytest.raises(ContainmentError):  # not "absent": the pid is alive and is not the recorded process
            records.stop_owned(ProcessIdentity(real.pid, real.seconds + 1, real.microseconds), interrupt_seconds=1)
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_only_the_exact_recorded_process_is_live() -> None:
    child = live_child()
    try:
        real = identity_of(child)
        state = process_state(child.pid)
        assert records.is_live(real) and records.is_live(real, lambda pid: state)
        assert not records.is_live(ProcessIdentity(real.pid, real.seconds + 1, real.microseconds))  # the pid, reused
        assert not records.is_live(real, lambda pid: replace(state, status=records.SZOMB))  # exited, not yet reaped
        assert not records.is_live(real, lambda pid: None)  # gone
    finally:
        child.kill()
        child.wait()


def test_a_pid_the_reader_cannot_read_is_live_only_while_its_holder_may_be_the_recorded_process() -> None:
    recorded = ProcessIdentity(4242, 1, 1)

    def unreadable(pid):
        raise ContainmentError("cannot establish process identity")

    assert not records.is_live(recorded, unreadable, lambda pid: ProcessIdentity(4242, 2, 1))  # another process holds the pid
    assert not records.is_live(recorded, unreadable, lambda pid: None)  # no process holds it
    for holder in (None, lambda pid: recorded, unreadable):  # no holder asked, the recorded process itself, a holder unread
        with pytest.raises(ContainmentError):
            records.is_live(recorded, unreadable, holder)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every process through proc_pidinfo")
def test_the_holder_of_a_pid_is_read_for_any_user_and_matches_proc_pidinfo() -> None:
    child = live_child()
    try:
        assert records.process_holder(child.pid) == identity_of(child)
    finally:
        child.kill()
        child.wait()
    assert records.process_holder(child.pid) is None  # exited and reaped
    listed = subprocess.run(["/bin/ps", "-axo", "pid=,uid="], capture_output=True, text=True, check=True).stdout.split()
    root_owned = next(int(pid) for pid, uid in zip(listed[::2], listed[1::2]) if uid == "0" and int(pid) > 1)  # a system daemon
    with pytest.raises(ContainmentError):
        process_state(root_owned)  # proc_pidinfo refuses another user's process
    holder = records.process_holder(root_owned)
    assert holder is not None and holder.pid == root_owned and holder.seconds > 0


@pytest.mark.parametrize("record, expected", [
    ({}, ProcessIdentity(4242, 1234567890, 654321)), ({"size": 0}, None),
    ({"result": -1}, ContainmentError), ({"size": 647}, ContainmentError), ({"size": 649}, ContainmentError),
    ({"pid": 4243}, ContainmentError)], ids=["exact", "no_holder", "query_failure", "short", "long", "another_pid"])
def test_a_holder_record_of_another_size_or_pid_or_a_failed_query_is_refused(monkeypatch, record, expected) -> None:
    fields = {"result": 0, "size": 648, "pid": 4242, **record}

    def sysctl(name, count, buffer, length, new, new_length):
        assert tuple(name) == (1, 14, 1, 4242) and count == 4
        struct.pack_into("=qi", buffer, 0, 1234567890, 654321)
        struct.pack_into("=i", buffer, 40, fields["pid"])
        ctypes.cast(length, ctypes.POINTER(ctypes.c_size_t)).contents.value = fields["size"]
        return fields["result"]

    monkeypatch.setattr(records.ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace(sysctl=sysctl))
    if expected is ContainmentError:
        with pytest.raises(ContainmentError):
            records.process_holder(4242)
    else:
        assert records.process_holder(4242) == expected


def test_a_process_that_changes_between_the_check_and_the_signal_is_not_signalled(monkeypatch) -> None:
    child = live_child()
    try:
        real = identity_of(child)
        genuine = claude_shell.process_state

        def reused(pid):
            state = genuine(pid)
            return None if state is None else replace(state, identity=ProcessIdentity(pid, real.seconds + 1, real.microseconds))

        monkeypatch.setattr(claude_shell, "process_state", reused)  # only the signalling helper sees another process
        with pytest.raises(ContainmentError):
            records.stop_owned(real, interrupt_seconds=1)
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_a_child_that_ignores_the_interrupt_is_stopped_then_killed_and_death_is_confirmed() -> None:
    child = live_child("import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(120)")
    try:
        time.sleep(0.5)
        assert records.stop_owned(identity_of(child), interrupt_seconds=0.5, kill_seconds=30) == "killed"
        assert dead(child.pid)
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("own_session", [False, True])
def test_what_the_child_started_is_ended_with_it(own_session: bool) -> None:
    """A grandchild in the child's session is found by session membership, one in a session of its own by its parent link."""
    parent = tree_parent(own_session, ignore_interrupt=True)
    unrelated = live_child()
    try:
        grandchild = int(wait_for_line(parent))
        assert records.stop_owned(identity_of(parent), interrupt_seconds=0.5, kill_seconds=30) == "killed"
        assert dead(parent.pid) and dead(grandchild)
        assert unrelated.poll() is None  # nothing that is not the recorded process or its own is touched
    finally:
        for process in (parent, unrelated):
            process.kill()
            process.wait()


def test_a_process_whose_parent_is_gone_is_still_found_by_the_session_of_the_child() -> None:
    """The child's helper starts a sleeper and exits, so the sleeper has no parent link to follow; it stays in the session."""
    launcher = ("import subprocess, sys\n"
                f"sleeper = subprocess.Popen([sys.executable, '-I', '-c', {SLEEP!r}], stdin=subprocess.DEVNULL,\n"
                "                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "print(sleeper.pid)\n")
    code = ("import signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            f"done = subprocess.run([sys.executable, '-I', '-c', {launcher!r}], capture_output=True, text=True)\n"
            "print(done.stdout.strip(), flush=True)\n"
            "time.sleep(120)\n")
    parent = subprocess.Popen([*PYTHON, code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              start_new_session=True, preexec_fn=restore_interrupt)
    orphan = None
    try:
        orphan = int(wait_for_line(parent))
        assert process_state(orphan).parent_pid != parent.pid  # nothing links it to the child
        assert process_state(orphan).session_id == parent.pid
        assert records.stop_owned(identity_of(parent), interrupt_seconds=0.5, kill_seconds=30) == "killed"
        assert dead(parent.pid) and dead(orphan)
    finally:
        parent.kill()
        parent.wait()
        if orphan is not None and process_state(orphan) is not None:
            os.kill(orphan, signal.SIGKILL)


def test_an_interrupt_that_lets_the_child_finish_needs_no_kill() -> None:
    parent = tree_parent(False, ignore_interrupt=False)
    try:
        grandchild = int(wait_for_line(parent))
        assert records.stop_owned(identity_of(parent), interrupt_seconds=60) == "interrupted"
        assert dead(parent.pid) and dead(grandchild)  # the parent stopped what it owns when it was interrupted
    finally:
        parent.kill()
        parent.wait()


def test_a_process_that_cannot_be_stopped_in_time_is_a_fault_and_never_a_silent_success(monkeypatch) -> None:
    child = live_child()
    try:
        real = identity_of(child)
        monkeypatch.setattr(records, "_signal_identity", lambda identity, sig: None)  # signals that do nothing
        with pytest.raises(ContainmentError):
            records.stop_owned(real, interrupt_seconds=0.2, kill_seconds=0.5)
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_a_fault_while_ending_owned_work_is_recorded_as_a_fault_not_hidden(store: Store) -> None:
    run = new_run(store)
    run.publish("owned/a.json", OwnedRecord("a", ProcessIdentity(4242, 1, 1)))
    run.publish("owned/b.json", OwnedRecord("b", ProcessIdentity(4243, 1, 1)))

    class Failing(Ending):
        def end_owned(self, identity):
            super().end_owned(identity)
            raise ContainmentError("process identity changed; refusing signal")

    ending = Failing()
    response = records.request_stop(run, reason="agent_stop", sequence=1, ending=ending)
    assert len(ending.ended) == 2  # a fault on the first does not stop the second from being tried
    assert response.detail["ownership"] == "fault" and run.current().operational.ownership == "fault"
