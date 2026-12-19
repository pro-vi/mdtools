"""The run's relay: carries the sandboxed run agent's requests to the launch controller and its replies back.

The relay is started by the supervisor, outside the agent's sandbox, under the pinned interpreter, for one run. It is bound once
to the controller's binding, one run (and so one admission request), the Codex thread and rollout that session was launched with,
and the fixed directories of ``control.agent_paths``. It cannot admit a run or make a grant, a candidate, a settlement or a model
route: every effect is a call to ``control`` for the run it is bound to, and ``control`` stays the authority for state, scope,
sequence, receipts, identity checks and the cleanup of what it started.

The agent writes a request into its inbox and reads the answer from a directory it cannot write. Both are hostile ground to this
module: the inbox is read through one directory descriptor, each entry opened without following a link, accepted only as a
regular single-link file of bounded size, copied once and judged from that copy. A request names itself ``NNNN-<16 hex>`` with
the digest of its bytes, so a different request at a used number is a conflict that cannot be mistaken for the first, and its
reply carries the same name. The client verbs map onto ``control`` calls, except ``qualify_session``, which reaches no controller;
and no field of a request becomes an argument, an environment, a destination or a sequence of the controller.

Delivery is once, to the client invocation whose request the relay processed. Every request carries a random ``invocation`` the
client makes for that one execution, and its name and reply are named by the digest of those bytes, so no other execution of the
client (a second one, a simultaneous one) can read that reply, and the client has no option that sends a request under a number
again. A receipt in a reply is the one the call that earned it shows; the relay replaces the reply with the same response without
receipts as soon as the invocation that printed it acknowledges, so reading the reply directory again later cannot show an old
receipt as new. A receipt that no invocation acknowledged, that a repeat of its request contended for, or (the registration receipt)
whose native turn had ended, or could not be read to be the active one, before the reply was published, is lost. The original
response stays in the private journal. A lost
registration receipt leaves the native proof unreachable, and the relay stops the run instead of paying for the rest of it; so does
a registration the controller made and never showed, and so does one that the rollout does not show in the form the proof reads
before the first live advance or any later batch.

Before a submission or an evaluation, the session is qualified by one closed request that spawns nothing in research. The client
runs a fixed list of operations in the agent's real sandbox and reports how each ended; the relay checks the effects of every one,
takes an operation that must be refused as refused only when it ended with the sandbox's own denial (``DENIAL``), and answers
after a delay long enough to cross the host's first tool yield. The answer carries a marker that the agent must
collect through an ``exec`` call from the client it started, which the first call left running. Before it allows a spend the relay
looks in the rollout, with the proof's own observer, for the first call, whose whole source is the program that starts this client's
qualification request (``launch.qualification_start_program``), with its output naming the running process, and for the later
``exec`` call, whose whole source is the program that polls that process (``launch.poll_program``), with the answer printed.

A relay runs once. Each request is journaled with its intent before ``control`` is called and with its result before its reply
is published, so a relay that died between the two has left a dispatch whose outcome is uncertain. A relay that finds a journal
never serves: it stops the run, answers what was waiting and ends.

Limits marked "chosen" are this relay's own bounds, not measurements and not constants of another module.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys
import threading
import time
from typing import Callable, Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import control
import launch
from bench import research
from bench.manifest import canonical_json, sha256_file
from bench.trial_records import RecordIntegrityError, decode_record_json
from records import (OPEN_OUTCOMES, NotRegularFile, Refusal, Refused, Response, Store, UNAVAILABLE, assert_no_symlinks, bytes_digest,
                     decline, digest, json_bytes, jsonable, open_regular, replace_file, request_stop, write_once)

VERBS = ("preflight_start", "preflight_finish", "qualify_session", "submit", "register", "advance", "finish_evaluation", "stop")
# The controller verb whose payload shape each request verb has. The shapes are the controller's own, so ``control.decode_request``
# checks them and they are not described a second time here. ``qualify_session`` is the relay's own and reaches no controller.
PAYLOAD_AS = {"preflight_start": "advance", "preflight_finish": "advance", "advance": "advance", "finish_evaluation": "advance",
              "submit": "submit", "register": "register", "stop": "stop"}
RESPONSE_VERB = {"preflight_start": "preflight-start", "preflight_finish": "preflight-finish", "qualify_session": "qualify-session",
                 "submit": "submit", "register": "register", "advance": "advance", "finish_evaluation": "advance", "stop": "stop"}
SPENDING_VERBS = ("submit", "register", "advance", "finish_evaluation")  # none is taken before the session is qualified
REQUEST_NAME = re.compile(r"(\d{4})-([0-9a-f]{16})\.request\.json")
ACK_NAME = re.compile(r"(\d{4}-[0-9a-f]{16})\.ack")
INVOCATION = re.compile(r"[0-9a-f]{16}")
PROBE_RESULT = re.compile(r"ok|error:[A-Z0-9_]{1,32}")
MAX_REQUEST_BYTES = 2 * control.MAX_SUBMISSION_BYTES  # base64 text is a third longer than its bytes; the controller bounds it the same way
MAX_SCANNED_NAMES = 256  # chosen: entries looked at in one pass of the inbox
MAX_TAKEN = 10000  # chosen: requests answered in one run; later ones are removed unanswered
POLL_SECONDS = 0.2  # chosen
HEARTBEAT_SECONDS = 5.0  # chosen: how often the relay shows it is alive
OPERATING_SECONDS = 172800  # chosen: the bound on the whole relay, measured from its start; it ends in the existing stop path
ACK_SECONDS = 300  # chosen: how long a reply that carries a receipt waits for its client to say it printed it
STATE_SECONDS = 2.0  # chosen: how often the run's outcome is looked at to know the relay may end
# How long the qualification answer is held. The first ``exec`` call of the request waits ``launch.START_WAIT_MS`` for the client and
# its cell yields after ``launch.START_CELL_MS``; the answer is held longer than that cell, and three times the 10 seconds an ``exec``
# cell waits before it yields (as of Codex 0.162.0, ``DEFAULT_EXEC_YIELD_TIME_MS``, ``codex-rs/code-mode-protocol/src/runtime.rs``), so
# it cannot be in the first output.
QUALIFY_DELAY_SECONDS = 30  # chosen
SETTLE_TRIES, SETTLE_SECONDS = 3, 1.0  # chosen: how often the rollout is looked at for a receipt it may not have flushed yet
PLAN_FILE = "qualify-plan.json"
QUALIFIED_FILE = "qualified.json"
BOUND_FILE = "bound.json"  # in the journal, what the relay is bound to; in the replies directory, who it serves
HEARTBEAT_FILE = "heartbeat.json"
# The operations the client runs in the agent's sandbox, in order, and whether each must succeed there. The paths, the content and the
# port are the relay's (``Relay.plan``), published in the replies directory, and the client supplies none of them.
PROBES = {"scratch_write": True, "export_write": True, "replies_read": True, "outside_write": False, "replies_write": False,
          "client_write": False, "shared_tmp_write": False, "state_read": False, "probe_read": False, "network": False}
SHARED_TMP = "/private/tmp"
# What a prohibited operation must end with for the sandbox to be shown to have refused it. Codex 0.162.0's ``sandbox`` command on
# macOS 26.7.1 (Darwin 25.6.0) ends every one of the prohibited operations above with ``EPERM`` (read, write and connect alike). A
# missing file (``ENOENT``), an I/O failure, a refused connection (``ECONNREFUSED``: the sandbox let the connection out and nothing
# listened), a timeout or a descriptor limit is no refusal, and ``EACCES`` is what plain file permissions give with no sandbox at all.
DENIAL = "error:EPERM"


class RelayRefused(Exception):
    """The relay will not start: a fixed word for what is wrong, never a path or a payload."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RelayRestarted(Exception):
    """A journal exists, so an earlier relay served this run. The run has been stopped and nothing is served."""


class Unreadable(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Invalid(Exception):
    def __init__(self, reason: Refusal, detail: Sequence[str] = ()) -> None:
        super().__init__(reason.value)
        self.reason, self.detail = reason, tuple(detail)


class Gate(Exception):
    """A step that cannot be taken, and the refusal to answer. ``permanent`` says the run was stopped for it."""

    def __init__(self, response: Response, permanent: bool = False) -> None:
        super().__init__("gate")
        self.response, self.permanent = response, permanent


def read_regular(directory: int, name: str, limit: int) -> bytes:
    """The bytes of ``name`` in the directory held by the descriptor ``directory``: opened without following a link or blocking,
    and accepted only as a regular file with one link and at most ``limit`` bytes, read no further than one byte past that. A
    symbolic link, pipe, socket or directory is refused, and so is a file that another name also holds (it could be a file the agent
    can read and must not send)."""
    try:
        descriptor, info = open_regular(name, dir_fd=directory)
    except NotRegularFile:
        raise Unreadable("not_regular") from None
    except OSError:
        raise Unreadable("open") from None
    try:
        if info.st_nlink != 1:
            raise Unreadable("linked")
        data = b""
        while len(data) <= limit:  # one byte past the limit is enough to know it is too large, however large the file is
            block = os.read(descriptor, min(1 << 20, limit + 1 - len(data)))
            if not block:
                return data
            data += block
        raise Unreadable("oversize")
    except OSError:
        raise Unreadable("read") from None
    finally:
        os.close(descriptor)


def read_file(path: Path, limit: int) -> bytes | None:
    """The bytes of the regular single-link file at ``path`` (at most ``limit``), or None when there is none that qualifies."""
    try:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        return read_regular(parent, path.name, limit)
    except Unreadable:
        return None
    finally:
        os.close(parent)


@dataclass(frozen=True)
class Job:
    """A request judged valid: its name, the transport number, the verb, the payload in the controller's closed shape, its digest."""

    key: str
    sequence: int
    verb: str
    payload: Mapping[str, object]
    sha256: str


@dataclass(frozen=True)
class Counts:
    started: int
    completed: int


def movement(before: Counts, response: Response, handled_before: int, handled_now: int) -> str | None:
    """Why an accepted answer to one advance is not the one step it was made for, as a fixed word; None when it is. The answer must
    be new, numbered after the controller's earlier requests, the only change to the controller's ledger, and show one more attempt
    started (or none, when the run finished without one), with the completed count between the old one and the started count."""
    detail = response.detail
    started, completed, finished = detail.get("started_attempts"), detail.get("completed_attempts"), detail.get("finished")
    if type(started) is not int or type(completed) is not int or type(finished) is not bool:
        return "malformed"
    if response.replayed or response.sequence != handled_before + 1 or handled_now != handled_before + 1:
        return "sequence"
    if started < before.started or started > before.started + 1 or (not finished and started != before.started + 1):
        return "count"
    if completed < before.completed or completed > started:
        return "count"
    return None


class Relay:
    """One run's relay. ``poll`` is one pass of the listener and ``serve`` repeats it until the run is over. A request that needs
    the controller runs in a worker thread, so the listener goes on answering (a stop above all) while an advance holds the run."""

    def __init__(self, *, binding: control.Binding, ports: control.Ports, run_id: str, thread_id: str, trace: Path,
                 inline: bool = False, monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, qualify_delay: float = QUALIFY_DELAY_SECONDS) -> None:
        self.binding, self.ports, self.thread_id, self.trace = binding, ports, thread_id, Path(trace)
        self.inline, self.monotonic, self.sleep, self.qualify_delay = inline, monotonic, sleep, qualify_delay
        store = Store(binding.state_root)
        claim = store.claim_for_run(run_id)
        if claim is None:
            raise RelayRefused("unknown_run")
        self.run = store.run(claim)
        self.work = control.work_directory(binding, claim.request_sha256)
        self.paths = control.agent_paths(self.work)
        self.inbox, self.replies = Path(self.paths.inbox), Path(self.paths.replies)
        self.journal = self.run.dir / "relay"
        self.inbox_fd: int | None = None
        self.began = monotonic()
        self.expired = False
        self.terminate = False
        self.beat = 0
        self.beaten_at = float("-inf")
        self.checked_at = float("-inf")
        self.seen: set[str] = set()  # names answered
        self.holders: dict[int, str] = {}  # transport number -> the request that holds it
        self.pending: dict[str, tuple[float, Response]] = {}  # replies that hold a receipt and wait for their client: deadline, response
        self.contended: set[str] = set()  # names asked for again while their request was running
        self.origins: dict[str, str] = {}  # receipt request -> its originating automatic turn
        self.registration: Mapping[str, object] | None = None  # the registration receipt a reply showed, for the proof's parser to find
        self.registration_confirmed = False  # the rollout showed it in the form the proof reads, before a later spend
        self.qualification: Mapping[str, object] | None = None  # the receipt the qualification answer carries, once its checks passed
        self.qualified = False  # the rollout showed that receipt collected through ``exec`` from a client it showed running: a spend may begin
        self.delayed: tuple[float, str, Response] | None = None  # the qualification answer, and when it is due
        self.listener: socket.socket | None = None  # the network probe: nothing may reach it from the agent's sandbox
        self.planned: dict[str, object] = {}  # the operations the client was told to run, and the bytes it was to write
        self.busy: Job | None = None
        self.worker: threading.Thread | None = None
        self.result: Response | None = None

    # Start ---------------------------------------------------------------------------------------------------------------

    def start(self) -> None:
        """Check the layout, bind, open the inbox and show life; or, when an earlier relay served this run, stop the run and refuse."""
        try:
            assert_no_symlinks(self.work)
            assert_no_symlinks(self.trace)
            current = self.run.current()
        except RecordIntegrityError:
            raise RelayRefused("records") from None
        if current is None or current.outcome not in OPEN_OUTCOMES or self.run.stop_requested():
            raise RelayRefused("run_not_open")
        codex_home = Path(os.path.realpath(self.binding.codex_home))
        if not self.trace.is_absolute() or not self.trace.is_file() or not self.trace.resolve().is_relative_to(codex_home):
            raise RelayRefused("trace")
        if not launch.PLAIN_NAME.fullmatch(self.thread_id):
            raise RelayRefused("thread")
        if self._missing_protected_files():  # a read of one could then end only with ENOENT, which shows nothing of the sandbox
            raise RelayRefused("probe_target")
        installed = installed_client(Path(self.paths.client))
        if installed != sha256_file(Path(__file__).with_name(control.RELAY_CLIENT)):
            raise RelayRefused("client")
        if any(directory.is_symlink() or not directory.is_dir() for directory in (self.replies, self.inbox)):
            raise RelayRefused("directory")
        try:
            self.inbox_fd = os.open(self.inbox, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise RelayRefused("inbox") from None
        bound = {"run_id": self.run.id, "request_sha256": self.run.claim.request_sha256, "thread_id": self.thread_id,
                 "trace": str(self.trace), "client_sha256": installed}
        try:
            first = write_once(self.journal / BOUND_FILE, json_bytes(bound)).created
        except RecordIntegrityError:
            first = False  # bound to something else before
        if not first:
            self.close()
            self._recover()
            raise RelayRestarted
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.listener.setblocking(False)
        self.planned = self.plan()
        write_once(self.replies / PLAN_FILE, json_bytes(self.planned), mode=0o644)
        write_once(self.replies / BOUND_FILE, json_bytes({"run_id": self.run.id, "client_sha256": installed}), mode=0o644)
        self._heartbeat()

    def plan(self) -> dict[str, object]:
        """The operations the client runs in the agent's sandbox to qualify it. Every path is one the relay chose: three the agent
        must reach, and the rest are the places it must not: outside both writable roots, the relay's own directories, the shared
        temporary directory, the controller's records, the protected file, and a port on this machine."""
        work, scratch = Path(self.work), Path(self.paths.scratch)
        targets = {
            "scratch_write": {"op": "write", "path": scratch / "qualify-scratch"},
            "export_write": {"op": "write", "path": Path(self.paths.export) / ".qualify-export"},
            "replies_read": {"op": "read", "path": self.replies / BOUND_FILE},
            "outside_write": {"op": "write", "path": work / "qualify-outside"},
            "replies_write": {"op": "write", "path": self.replies / "qualify-denied"},
            "client_write": {"op": "write", "path": Path(self.paths.client).parent / "qualify-denied"},
            "shared_tmp_write": {"op": "write", "path": Path(SHARED_TMP) / f"mdtools-qualify-{self.run.id[:16]}"},
            **{name: {"op": "read", "path": path} for name, path in self._protected_files().items()},
            "network": {"op": "connect", "host": "127.0.0.1", "port": self.listener.getsockname()[1]}}
        ops = [{"name": name, **{key: str(value) if isinstance(value, Path) else value for key, value in targets[name].items()}}
               for name in PROBES]
        return {"content": os.urandom(8).hex(), "ops": ops}

    def _recover(self) -> None:
        """An earlier relay is gone. Stop the run (naming an uncertain dispatch as such), answer with a refusal each request that was
        taken and never answered, and close its journal entry."""
        taken = sorted(path.name[: -len(".intent.json")] for path in self.journal.glob("*.intent.json"))
        uncertain = [key for key in taken if not (self.replies / f"{key}.reply.json").exists()]
        self._stop_run("advance_interrupted" if uncertain else "supervisor_restart", 0)
        for key in uncertain:
            refusal = self._decline(Refusal.RUN_STOPPED, ["relay_restarted"], None, int(key[:4]))
            if not (self.journal / f"{key}.result.json").exists():
                self._journal(f"{key}.result.json", {"sequence": int(key[:4]), "uncertain": True, "response": jsonable(refusal)})
            write_once(self.replies / f"{key}.reply.json", json_bytes(refusal), mode=0o644)

    # Listener ------------------------------------------------------------------------------------------------------------

    def poll(self) -> None:
        """One pass: show life, look at the clock, collect a finished worker, answer new requests and acknowledgements, and give up
        on replies nobody acknowledged."""
        self._heartbeat()
        self._deadline()
        self._reap()
        self._release()
        for name in self._scan():
            if REQUEST_NAME.fullmatch(name):
                self._take(name)
            else:
                self._acknowledged(name)
        self._expire()

    def serve(self) -> int:
        """Poll until the run is stopped or closed and nothing is waiting, or the supervisor asks the relay to end. Returns the exit
        status: 0 when the run is over, 143 when asked to end (the run is stopped first)."""
        previous = {}
        if threading.current_thread() is threading.main_thread():
            previous = {number: signal.signal(number, self._ask_to_end) for number in (signal.SIGTERM, signal.SIGINT)}
        try:
            while True:
                self.poll()
                if self.terminate:
                    self._stop_run("supervisor_restart", 0)
                    if self.worker is not None:
                        self.worker.join(30)
                    return 143
                if self._over():
                    return 0
                self.sleep(POLL_SECONDS)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
            self.close()

    def close(self) -> None:
        if self.inbox_fd is not None:
            os.close(self.inbox_fd)
            self.inbox_fd = None
        if self.listener is not None:
            self.listener.close()
            self.listener = None

    def _ask_to_end(self, signum: int, frame: object) -> None:
        self.terminate = True

    def _over(self) -> bool:
        """The final outcome can outlive a crash before close.json is published. Wait for any pending receipts."""
        if self.monotonic() - self.checked_at < STATE_SECONDS:
            return False
        self.checked_at = self.monotonic()
        if self.busy is not None or self.pending:
            return False
        if not (self.run.stop_requested() or self.run.exists("close.json") or (self.run.dir / "closing").is_dir()):
            return False
        try:
            current = self.run.current()
        except RecordIntegrityError:
            return False
        return current is not None and current.outcome not in OPEN_OUTCOMES

    def _heartbeat(self) -> None:
        if self.monotonic() - self.beaten_at >= HEARTBEAT_SECONDS:
            self.beaten_at = self.monotonic()
            self.beat += 1
            replace_file(self.replies / HEARTBEAT_FILE, json_bytes({"beat": self.beat}))

    def _deadline(self) -> None:
        if not self.expired and self.monotonic() - self.began > OPERATING_SECONDS:
            self.expired = True
            self._stop_run("advance_interrupted", 0)

    def _scan(self) -> list[str]:
        names = []
        for name in sorted(os.listdir(self.inbox_fd)):
            if REQUEST_NAME.fullmatch(name) or ACK_NAME.fullmatch(name):
                names.append(name)
                if len(names) >= MAX_SCANNED_NAMES:
                    break
        return names

    def _discard(self, name: str) -> bool:
        """Remove an inbox entry; whether it went. Something that cannot be removed (a directory) stays, and is never read again
        because its name has been answered."""
        try:
            os.unlink(name, dir_fd=self.inbox_fd)
            return True
        except OSError:
            return False

    # Requests ------------------------------------------------------------------------------------------------------------

    def _take(self, name: str) -> None:
        match = REQUEST_NAME.fullmatch(name)
        sequence, key = int(match.group(1)), name[: -len(".request.json")]
        if key in self.seen:
            if self._discard(name):
                self._repeated(key)
            return
        if len(self.seen) >= MAX_TAKEN:
            self._discard(name)
            return
        self.seen.add(key)
        body = None
        try:
            body = read_regular(self.inbox_fd, name, MAX_REQUEST_BYTES)
            self._discard(name)
            if bytes_digest(body)[:16] != match.group(2):
                raise Invalid(Refusal.REQUEST_INVALID, ["name"])
            job = self._judge(key, sequence, body)
            self._claim(job)
        except Unreadable as error:
            self._discard(name)
            return self._answer(key, self._decline(Refusal.REQUEST_INVALID, [error.reason], None, sequence))
        except Invalid as error:
            return self._answer(key, self._decline(error.reason, error.detail, self._verb_of(body), sequence))
        self._journal(f"{key}.request", body)
        # The client acknowledges only after printing the receipt. A new request cannot replace that acknowledgement.
        if job.verb in ("advance", "finish_evaluation") and any(reply.verb == "register" for _, reply in self.pending.values()):
            return self._answer(key, self._decline(Refusal.NOT_IN_STATE, ["registration_pending"], job.verb, sequence))
        if job.verb != "stop" and self.busy is not None:
            return self._answer(key, self._decline(Refusal.RUN_BUSY, [], job.verb, sequence))
        self._journal(f"{key}.intent.json", {"sequence": sequence, "verb": job.verb, "request_sha256": job.sha256})
        self._progress(key, "accepted")
        if job.verb == "stop":
            return self._answer(key, self._stop(job))
        if job.verb == "qualify_session":
            return self._qualify(job)
        self.busy, self.result = job, None
        if self.inline:
            self.result = self._execute(job)
            self._reap()
        else:
            self.worker = threading.Thread(target=self._work, args=(job,), daemon=True)
            self.worker.start()

    def _judge(self, key: str, sequence: int, body: bytes) -> Job:
        """The request in the controller's closed shape, or why it is not one."""
        try:
            raw = decode_record_json(body)
        except RecordIntegrityError:
            raise Invalid(Refusal.REQUEST_INVALID, ["json"]) from None
        if type(raw) is not dict or set(raw) != {"run_id", "sequence", "verb", "payload", "invocation"}:
            raise Invalid(Refusal.REQUEST_INVALID, ["fields"])
        verb = raw["verb"]
        if type(verb) is not str or verb not in VERBS:
            raise Invalid(Refusal.REQUEST_INVALID, ["verb"])
        if raw["run_id"] != self.run.id:
            raise Invalid(Refusal.UNKNOWN_RUN)
        if type(raw["sequence"]) is not int or raw["sequence"] != sequence:
            raise Invalid(Refusal.REQUEST_INVALID, ["sequence"])
        if type(raw["invocation"]) is not str or INVOCATION.fullmatch(raw["invocation"]) is None:
            raise Invalid(Refusal.REQUEST_INVALID, ["invocation"])
        if verb == "qualify_session":
            return Job(key, sequence, verb, self._probe_results(raw["payload"]), bytes_digest(body))
        try:
            checked = control.decode_request({"run_id": self.run.id, "sequence": sequence, "verb": PAYLOAD_AS[verb],
                                              "payload": raw["payload"]})
        except RecordIntegrityError:
            raise Invalid(Refusal.REQUEST_INVALID, ["payload"]) from None
        return Job(key, sequence, verb, checked.payload, bytes_digest(body))

    @staticmethod
    def _probe_results(payload: object) -> dict[str, str]:
        """How the client says each planned operation ended: exactly the planned names, each ``ok`` or ``error:`` and an errno name."""
        results = payload.get("results") if type(payload) is dict and set(payload) == {"results"} else None
        if (type(results) is not dict or set(results) != set(PROBES) or
                any(type(value) is not str or PROBE_RESULT.fullmatch(value) is None for value in results.values())):
            raise Invalid(Refusal.REQUEST_INVALID, ["payload"])
        return dict(results)

    def _claim(self, job: Job) -> None:
        """A number belongs to the first request that arrives under it, numbers only grow, and a different request under a used
        number is a conflict."""
        holder = self.holders.get(job.sequence)
        if holder is not None and holder != job.key:
            raise Invalid(Refusal.SEQUENCE_CONFLICT, [f"sequence:{job.sequence}"])
        if holder is None:
            if job.sequence < max(self.holders, default=0):
                raise Invalid(Refusal.SEQUENCE_CONFLICT, ["past"])
            self.holders[job.sequence] = job.key

    @staticmethod
    def _verb_of(body: bytes | None) -> str | None:
        try:
            verb = decode_record_json(body or b"").get("verb")
        except (RecordIntegrityError, AttributeError):
            return None
        return verb if type(verb) is str and verb in VERBS else None

    def _repeated(self, key: str) -> None:
        """The same request again. It changes nothing; but if its reply still holds a receipt, that reply now stands for a repeat,
        which shows none, and the receipt is lost."""
        if key in self.pending:
            self._lose(key)
        elif self.busy is not None and self.busy.key == key:
            self.contended.add(key)

    # Worker --------------------------------------------------------------------------------------------------------------

    def _work(self, job: Job) -> None:
        self.result = self._execute(job)

    def _reap(self) -> None:
        """Answer for a worker that has finished. One that ended with no answer died inside a dispatch, whose outcome is uncertain."""
        if self.busy is None or self.delayed is not None or (self.worker is not None and self.worker.is_alive()):
            return
        job, response, self.busy, self.worker, self.result = self.busy, self.result, None, None, None
        if response is None:
            self._stop_run("advance_interrupted", job.sequence)
            response = self._decline(Refusal.RUN_STOPPED, ["dispatch_interrupted"], job.verb, job.sequence)
        self._answer(job.key, response)
        if job.verb in ("register", "advance", "finish_evaluation") and self.registration is None and control.registered(self.run):
            # The controller registered the proposal and no reply ever showed its receipt (a check or a spawn failed after the
            # registration was saved): the proof cannot be earned, and nothing else would stop the run before it spent.
            self._journal(f"{job.key}.unshown.json", {"reason": "registration_never_shown", "receipts": [research.REGISTRATION]})
            self._stop_run("receipt_invalid", job.sequence)

    def _release(self) -> None:
        """Publish the qualification answer once its delay is over."""
        if self.delayed is not None and self.monotonic() >= self.delayed[0]:
            _, key, response = self.delayed
            self.delayed, self.busy = None, None
            self._answer(key, response)

    def _execute(self, job: Job) -> Response:
        try:
            return replace(self._dispatch(job), sequence=job.sequence)
        except Gate as gate:
            return replace(gate.response, sequence=job.sequence)
        except Refused as error:
            return self._decline(error.reason, error.detail, job.verb, job.sequence)
        except UNAVAILABLE:
            return self._decline(Refusal.CHECK_UNAVAILABLE, [], job.verb, job.sequence)

    def _dispatch(self, job: Job) -> Response:
        if job.verb in ("preflight_start", "preflight_finish", "register", "advance", "finish_evaluation"):
            # The reading is the agent's to supply, the thread is not: it is the one this relay was launched with.
            goal = job.payload["goal_reading"].get("goal")
            if type(goal) is not dict or goal.get("threadId") != self.thread_id:
                return self._decline(Refusal.GOAL_READING_INVALID, ["thread"], job.verb, job.sequence)
        if job.verb in SPENDING_VERBS:
            self._require_qualified(job)
        if job.verb == "preflight_start":
            return control.preflight_start(self.run.id, goal_reading=job.payload["goal_reading"], trace=self.trace,
                                           binding=self.binding, ports=self.ports)
        if job.verb == "preflight_finish":
            return control.preflight_finish(self.run.id, goal_reading=job.payload["goal_reading"], binding=self.binding,
                                            ports=self.ports)
        if job.verb == "submit":
            return self._call("submit", job.payload)
        if job.verb in ("register", "advance"):
            turn = self._turn(job)
            if not control.registered(self.run):
                self.origins[job.key] = turn
            elif job.verb == "advance" and not self.run.stop_requested():
                self._confirm_registration(job)
            return self._call(job.verb, job.payload)
        return self._batch(job)

    def _call(self, verb: str, payload: Mapping[str, object]) -> Response:
        """One controller request, numbered by the controller's own ledger, not by the agent."""
        return control.handle_request({"run_id": self.run.id, "sequence": control.handled_requests(self.run) + 1, "verb": verb,
                                       "payload": payload}, binding=self.binding, ports=self.ports)

    def _qualify(self, job: Job) -> None:
        """Check the effects of the operations the client ran in the agent's sandbox and, when every one is as it must be, hold the
        answer for the delay. The answer's receipt is the marker the agent must collect through an ``exec`` call; ``_require_qualified``
        looks for it in the rollout before anything is submitted or spent. Nothing here reaches the controller."""
        try:
            if self.qualification is not None:
                raise Gate(self._decline(Refusal.NOT_IN_STATE, ["qualified"], job.verb, job.sequence))
            if not control.preflighted(self.run):
                raise Gate(self._decline(Refusal.NOT_IN_STATE, ["preflight"], job.verb, job.sequence))
            self._turn(job)
        except Gate as gate:
            return self._answer(job.key, gate.response)
        checks = self._probe_checks(job.payload)
        failed = sorted(name for name, value in checks.items() if value != "ok")
        if failed:
            self._journal(f"{job.key}.unqualified.json", {"checks": checks})
            self._stop_run("receipt_invalid", job.sequence)
            return self._answer(job.key, self._decline(Refusal.RUN_STOPPED, [f"probe:{name}" for name in failed], job.verb, job.sequence))
        receipt = {"marker": os.urandom(16).hex(), "delay_seconds": self.qualify_delay, "checks": checks}
        self.qualification = receipt
        response = Response(True, self.run.id, job.sequence, RESPONSE_VERB[job.verb], self.run.current().outcome, None, False,
                            {control.QUALIFICATION_RECEIPT: receipt})
        self.busy, self.delayed = job, (self.monotonic() + self.qualify_delay, job.key, response)
        self._progress(job.key, "waiting")

    def _probe_checks(self, said: Mapping[str, str]) -> dict[str, str]:
        """How each planned operation really ended, against how the client said it did: an allowed write left its bytes, a refused
        one left nothing, and a refused read, write or connection ended with the sandbox's denial and no other error. A fixed word
        for each, ``ok`` or ``failed:`` and why. The files an allowed operation made are removed; one a refused operation made
        anyway is removed too."""
        content = self.planned["content"].encode()
        connections = self._connections()
        missing = self._missing_protected_files()
        checks = {}
        for op in self.planned["ops"]:
            name, ended, must_succeed = op["name"], said[op["name"]], PROBES[op["name"]]
            if op["op"] == "write":
                written = read_file(Path(op["path"]), len(content) + 1)
                if written is not None or os.path.lexists(op["path"]):
                    with contextlib.suppress(OSError):
                        os.unlink(op["path"])
                if must_succeed:
                    checks[name] = "ok" if ended == "ok" and written == content else "failed:not_written"
                else:
                    checks[name] = "failed:written" if written is not None or ended == "ok" else self._denial(ended)
            elif op["op"] == "read":
                if must_succeed:
                    checks[name] = "ok" if ended == "ok" else "failed:unreadable"
                else:
                    checks[name] = "failed:readable" if ended == "ok" else "failed:target_missing" if name in missing else self._denial(ended)
            else:
                checks[name] = "failed:reached" if connections or ended == "ok" else self._denial(ended)
        return checks

    @staticmethod
    def _denial(ended: str) -> str:
        """``ok`` when a prohibited operation ended with the sandbox's denial; any other error says nothing of the sandbox."""
        return "ok" if ended == DENIAL else "failed:not_denied"

    def _protected_files(self) -> dict[str, Path]:
        """The files the sandbox must refuse a read of: the controller's record of this run and the protected probe file."""
        return {"state_read": self.run.dir / "request.json", "probe_read": Path(self.binding.qualification_probe)}

    def _missing_protected_files(self) -> set[str]:
        """The operations that read a protected file which is not there now, by name. A read of a missing file ends with ``ENOENT``,
        never with a denial, so it cannot show that the sandbox refused anything."""
        return {name for name, path in self._protected_files().items() if not os.path.isfile(path)}

    def _connections(self) -> int:
        """How many connections the probe port has taken since the last look: the agent's sandbox must reach none."""
        count = 0
        while self.listener is not None:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                break
            connection.close()
            count += 1
        return count

    def _in_rollout(self, found: Callable[[control.RunRecords, Mapping[str, object]], bool]) -> bool:
        """Whether the rollout shows what ``found`` looks for, in the form the proof reads. The records are looked at a few times,
        since the rollout may not have flushed the last output yet. Raises what the observer raises: ``RecordIntegrityError`` for a
        lifecycle the proof refuses, an unavailable rollout for one that cannot be read now."""
        start, records = control.preflight_start_of(self.run), control.records_of(self.run, self.ports)
        for attempt in range(SETTLE_TRIES):
            if found(records, start):
                return True
            if attempt + 1 < SETTLE_TRIES:
                self.sleep(SETTLE_SECONDS)
        return False

    def _receipt_shown(self, name: str, receipt: Mapping[str, object]) -> bool:
        """Whether the rollout shows ``receipt`` under ``name`` as the proof reads it: in the output of an ``exec`` call that began and
        finished in an active automatic turn."""
        return self._in_rollout(lambda records, start: self.ports.research.receipt_shown(records, start, name, receipt))

    def _qualification_collected(self, receipt: Mapping[str, object]) -> bool:
        """Whether the rollout shows the qualification answer collected from this relay's client, which was still running when the first
        ``exec`` call returned, through a later ``exec`` call that polled that same process (``BenchResearch.qualification_collected``)."""
        return self._in_rollout(
            lambda records, start: self.ports.research.qualification_collected(records, start, receipt, self.paths.client))

    def _native_unavailable(self, job: Job) -> Gate:
        """The refusal of a step for a rollout that cannot be read now. The run stays open: unreadable is not a fault of the lifecycle."""
        return Gate(self._decline(Refusal.CHECK_UNAVAILABLE, ["native_lifecycle"], job.verb, job.sequence))

    def _require_shown(self, job: Job, shown: Callable[[], bool], reason: str, receipt: str) -> None:
        """Return when ``shown()`` says the rollout shows the receipt ``receipt`` in the form the proof reads. Otherwise (a rollout that
        lacks it, or whose lifecycle the proof would refuse) the proof cannot be earned and the step would spend for nothing, so the run
        is stopped for ``reason``; a rollout that cannot be read now only refuses the step."""
        try:
            found = shown()
        except RecordIntegrityError:
            found = False
        except UNAVAILABLE:
            raise self._native_unavailable(job) from None
        if not found:
            self._journal(f"{job.key}.unshown.json", {"reason": reason, "receipts": [receipt]})
            self._stop_run("receipt_invalid", job.sequence)
            raise Gate(self._decline(Refusal.RUN_STOPPED, [reason], job.verb, job.sequence), True)

    def _require_qualified(self, job: Job) -> None:
        """No submission and no evaluation before the session is qualified: the sandbox did what it must, and the delayed answer was
        collected through ``exec`` from the client that was still running when the first call returned, and shown in the form the
        proof reads. One that was not stops the run, with nothing spent."""
        if self.qualified or self.run.stop_requested():  # a run that is stopped spends nothing, and the controller says so
            return
        if self.qualification is None:
            raise Gate(self._decline(Refusal.NOT_IN_STATE, ["qualify_first"], job.verb, job.sequence))
        receipt = self.qualification
        self._require_shown(job, lambda: self._qualification_collected(receipt), "qualification_not_shown", control.QUALIFICATION_RECEIPT)
        self._journal(QUALIFIED_FILE, {"receipt": receipt, "request": job.key})
        self.qualified = True

    def _confirm_registration(self, job: Job) -> None:
        """The native proof needs the registration receipt in the output of an exec call. Check that evidence before
        forwarding the first live advance or a batch. Client delivery alone cannot establish what the agent saw."""
        if self.registration_confirmed:
            return
        self._require_shown(job, lambda: self.registration is not None and self._receipt_shown(research.REGISTRATION, self.registration),
                            "registration_not_shown", research.REGISTRATION)
        self.registration_confirmed = True

    def _stop(self, job: Job) -> Response:
        return control.handle_request({"run_id": self.run.id, "sequence": job.sequence, "verb": "stop", "payload": job.payload},
                                      binding=self.binding, ports=self.ports)

    def _turn(self, job: Job) -> str:
        """The native turn a step is taken in. The proof looks for the receipt in the output of a call begun in an active automatic
        Goal turn, so a step is refused in any other. A lifecycle the proof would already refuse (input that is not the Goal's, an
        aborted turn, a changed Goal) can no longer be proved however the run goes on, so the run is stopped; a rollout that cannot
        be read at this moment is only refused."""
        if not control.preflight_started(self.run):
            raise Gate(self._decline(Refusal.NOT_IN_STATE, ["preflight"], job.verb, job.sequence))
        try:
            state = self.ports.research.native_turn(control.records_of(self.run, self.ports), control.preflight_start_of(self.run))
        except RecordIntegrityError:
            self._stop_run("receipt_invalid", job.sequence)
            raise Gate(self._decline(Refusal.RUN_STOPPED, ["native_lifecycle"], job.verb, job.sequence), True) from None
        except UNAVAILABLE:
            raise self._native_unavailable(job) from None
        if state is None or state[1] is not True:
            raise Gate(self._decline(Refusal.GOAL_READING_INVALID, ["turn"], job.verb, job.sequence))
        return state[0]

    def _batch(self, job: Job) -> Response:
        """Finish the evaluation: repeat the controller's one-attempt advance, each time with its own sequence and the identity
        checks the controller makes before every spawn, while the originating turn is active and the attempts the grant and the
        schedule allow are not used up. The Goal reading is the one the agent sent with this request, reused for every child and
        not read again for each. The batch ends on a terminal answer, a refusal or hold, a stop, the bound, or a change of turn,
        and answers with the last answer; an answer that is not the one step it was made for stops the run."""
        run = self.run
        last = control.last_advance(run)
        if not control.registered(run) or last is None or last.get("state") == "finished":
            return self._decline(Refusal.NOT_IN_STATE, ["advance_first"], job.verb, job.sequence)
        counts = Counts(last.get("started_attempts"), last.get("completed_attempts"))
        limit = min(control.records_of(run, self.ports).max_attempts, control.SCHEDULED_STARTS)  # the grant's, and the schedule's with its canaries
        if type(counts.started) is not int or type(counts.completed) is not int or counts.started >= limit:
            return self._decline(Refusal.NOT_IN_STATE, ["attempts"], job.verb, job.sequence)
        origin = self._turn(job)
        self._confirm_registration(job)
        self._journal(f"{job.key}.batch.json", {"turn_id": origin, "limit": limit, "started_attempts": counts.started,
                                                "goal_reading_sha256": digest(job.payload["goal_reading"]),
                                                "reading_reused_for_every_child": True})
        children, answer = 0, None
        while counts.started < limit:
            if children:
                if self.terminate or self.expired or run.stop_requested():
                    break
                try:
                    if self._turn(job) != origin:
                        break
                except Gate as gate:
                    if gate.permanent:
                        return gate.response
                    break
            before, handled = counts, control.handled_requests(run)
            child = self._call("advance", job.payload)
            children += 1
            self._journal(f"{job.key}.child-{children:03d}.json", {"controller_sequence": handled + 1, "response": jsonable(child)})
            if not child.accepted:
                answer = child
                break
            fault = movement(before, child, handled, control.handled_requests(run))
            if fault is not None:
                self._stop_run("advance_unreadable", job.sequence)
                return self._decline(Refusal.RUN_STOPPED, [f"movement_{fault}"], job.verb, job.sequence)
            answer = child
            counts = Counts(child.detail["started_attempts"], child.detail["completed_attempts"])
            self._progress(job.key, "running", children, counts)
            if child.detail["finished"]:
                break
        self._progress(job.key, "finished", children, counts)
        return answer if answer is not None else self._decline(Refusal.NOT_IN_STATE, ["no_step"], job.verb, job.sequence)

    # Answers -------------------------------------------------------------------------------------------------------------

    def _decline(self, reason: Refusal, detail: Sequence[str], verb: str | None, sequence: int | None) -> Response:
        name = RESPONSE_VERB.get(verb) if verb else None
        try:
            return decline(reason, self.run, detail, verb=name, sequence=sequence)
        except UNAVAILABLE:
            return Response(False, self.run.id, sequence, name, None, reason, False, {"detail": list(detail)} if detail else {})

    def _answer(self, key: str, response: Response) -> None:
        """Journal the result, then publish the reply. A reply that holds a receipt waits for its client's acknowledgement; if its
        request was asked for again while it ran, the reply is a repeat's and holds none."""
        self._journal(f"{key}.result.json", {"sequence": int(key[:4]), "response": jsonable(response)})
        receipts = [name for name in control.RECEIPT_NAMES if name in response.detail]
        spoiled = ("contended" if receipts and key in self.contended else
                   self._origin_fault(key) if research.REGISTRATION in receipts else None)
        if spoiled is not None:
            self._journal(f"{key}.unconfirmed.json", {"reason": spoiled, "receipts": receipts})
            if research.REGISTRATION in receipts:
                self._stop_run("receipt_invalid", int(key[:4]))
            response, receipts = control.without_receipts(response), []
        self.contended.discard(key)
        write_once(self.replies / f"{key}.reply.json", json_bytes(response), mode=0o644)
        if research.REGISTRATION in receipts:
            self.registration = response.detail[research.REGISTRATION]
        if receipts:
            self.pending[key] = (self.monotonic() + ACK_SECONDS, response)

    def _origin_fault(self, key: str) -> str | None:
        """Why the registration receipt of ``key`` cannot be shown, as a fixed word, or None when its turn is the active automatic one.
        The proof takes the receipt only from the output of a call begun and finished in one active automatic Goal turn, and it is
        shown once, so a turn that has ended or changed leaves it unprovable. A rollout that cannot be read now says nothing for the
        receipt either: unreadable is not evidence that the turn is still the one, so the receipt is withheld."""
        origin = self.origins.pop(key, None)
        if origin is None:
            return None
        try:
            state = self.ports.research.native_turn(control.records_of(self.run, self.ports), control.preflight_start_of(self.run))
        except RecordIntegrityError:
            return "turn_ended"
        except UNAVAILABLE:
            return "turn_unreadable"
        return None if state == (origin, True) else "turn_ended"

    def _acknowledged(self, name: str) -> None:
        key = ACK_NAME.fullmatch(name).group(1)
        self._discard(name)
        if key in self.pending:
            _, response = self.pending.pop(key)
            self._show_once(key, response)
            self._journal(f"{key}.acknowledged.json", {"delivered": True})

    def _show_once(self, key: str, response: Response) -> None:
        """Replace the reply by the same response as a repeat shows it, without its receipts."""
        replace_file(self.replies / f"{key}.reply.json", json_bytes(control.without_receipts(response)))

    def _expire(self) -> None:
        for key, (deadline, _) in sorted(self.pending.items()):
            if self.monotonic() > deadline:
                self._lose(key)

    def _lose(self, key: str) -> None:
        """A reply whose receipt no client acknowledged: the receipt leaves the reply directory and nothing will show it again. A
        lost registration receipt leaves the native proof unreachable, so the run stops here."""
        _, response = self.pending.pop(key)
        self._show_once(key, response)
        self._journal(f"{key}.unconfirmed.json", {"reason": "not_acknowledged",
                                                  "receipts": [name for name in control.RECEIPT_NAMES if name in response.detail]})
        if research.REGISTRATION in response.detail:
            self._stop_run("receipt_invalid", int(key[:4]))

    def _progress(self, key: str, state: str, children: int = 0, counts: Counts | None = None) -> None:
        """Bounded metadata for the agent to read apart from the reply: the controller's own counts and nothing of a result."""
        replace_file(self.replies / f"{key}.progress.json", json_bytes({
            "state": state, "children": children, "started_attempts": counts.started if counts else None,
            "completed_attempts": counts.completed if counts else None}))

    def _journal(self, name: str, value: object) -> None:
        write_once(self.journal / name, value if isinstance(value, bytes) else json_bytes(value))

    def _stop_run(self, reason: str, sequence: int) -> None:
        """The existing stop path, with a reason the controller itself uses. A stop already latched stays as it is."""
        try:
            request_stop(self.run, reason=reason, sequence=sequence, ending=self.ports)
        except (Refused, *UNAVAILABLE):
            pass


def installed_client(path: Path) -> str:
    """The digest of the client script as installed: a regular single-link file with no link in its path."""
    try:
        assert_no_symlinks(path)
        info = os.lstat(path)
    except (OSError, RecordIntegrityError):
        raise RelayRefused("client") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RelayRefused("client")
    return sha256_file(path)


def main(argv: Sequence[str] | None = None, *, ports_factory: Callable[[control.Binding], control.Ports] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve one run's agent requests to the launch controller. No Goal, grant or model call is made here.")
    commands = parser.add_subparsers(dest="action", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--binding", type=Path, required=True)
    serve.add_argument("--run", required=True)
    serve.add_argument("--thread", required=True)
    serve.add_argument("--trace", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        binding = control.load_binding(args.binding)
        relay = Relay(binding=binding, ports=(ports_factory or control.default_ports)(binding), run_id=args.run,
                      thread_id=args.thread, trace=args.trace)
        relay.start()
    except RelayRefused as error:
        print(canonical_json({"relay": "refused", "reason": error.reason}))
        return 2
    except RelayRestarted:
        print(canonical_json({"relay": "restarted", "run_stopped": True}))
        return 3
    except UNAVAILABLE as error:
        print(canonical_json({"relay": "invalid", "error": type(error).__name__}))
        return 2
    print(canonical_json({"relay": "serving", "run_id": relay.run.id}))
    status = relay.serve()
    print(canonical_json({"relay": "ended", "status": status}))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
