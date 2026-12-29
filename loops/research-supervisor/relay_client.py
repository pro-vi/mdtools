"""Send one request to the run's relay and print its reply: the run agent's only way to reach the launch controller.

The script uses the standard library only (Python 3.9 or later) and is copied, unchanged and read-only, beside the replies
directory at admission. It finds the rest of its layout from where it sits: ``replies`` next to its own directory, and the
agent-writable inbox in the scratch directory next to that. It writes one request into the inbox, waits for the reply that is
named by the request's own digest, prints that reply as one JSON object and nothing else, and then acknowledges it. Every
execution puts a random ``invocation`` in its request, so its digest, and with it the name of its reply, belongs to that one
execution: there is no way to send a request again under the same name, and no other execution can read this one's reply. Nothing
else is written to standard output or standard error on a reply, because the native proof reads an execution's whole output as one
JSON object. A refusal that happens here has the shape of the controller's own refusal.

``qualify_session`` first runs the operations the relay planned (``replies/qualify-plan.json``) in whatever sandbox this execution
is in, and reports how each ended. The relay checks the effects itself; the client chooses no path, content or port.

The exit status is 0 for an accepted reply and 1 for anything else.
"""

from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import time

# The relay checks every limit again; these keep a request from being built that it would only refuse.
MAX_READING_BYTES = 65536
MAX_FILES = 32
MAX_SUBMISSION_BYTES = 4 * 1024 * 1024
MAX_REPLY_BYTES = 1024 * 1024
MAX_SEQUENCE = 9999
HANDSHAKE_SECONDS = 300  # chosen: how long a relay is waited for before it has acknowledged a request; after that only the bound below applies
OPERATING_SECONDS = 172800  # chosen: the longest a request is waited for, the relay's own operating bound
POLL_SECONDS = 0.2  # chosen
VERBS = ("preflight_start", "preflight_finish", "qualify_session", "submit", "register", "advance", "finish_evaluation", "stop")
PLAN_FILE = "qualify-plan.json"
BOUND_FILE = "bound.json"
HEARTBEAT_FILE = "heartbeat.json"
PROBE_TIMEOUT_SECONDS = 2.0  # chosen: how long a refused connection is waited for
STOP_REASONS = ("suspected_evaluator_defect", "brief_contract_conflict", "scope_insufficient", "agent_stop")
_SEQUENCED = re.compile(r"(\d{4})-[0-9a-f]{16}\.")


class Usage(Exception):
    """The command line cannot be turned into a request."""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise Usage(message)


def refusal(reason: str, *detail: str, run_id: str | None = None, sequence: int | None = None, verb: str | None = None) -> dict:
    """A refusal made here, in the shape of the controller's: ``accepted`` false, a ``reason`` from its vocabulary, no receipt."""
    return {"accepted": False, "run_id": run_id, "sequence": sequence, "verb": verb, "outcome": None, "reason": reason,
            "replayed": False, "detail": {"detail": sorted(detail)} if detail else {}}


def read_regular(path: Path, limit: int) -> bytes | None:
    """The bytes of a regular, single-link file of at most ``limit`` bytes; a link, special file or larger file is None."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            return None
        data = b""
        while len(data) <= limit:
            block = os.read(descriptor, min(1 << 20, limit + 1 - len(data)))
            if not block:
                return data
            data += block
        return None
    except OSError:
        return None
    finally:
        os.close(descriptor)


def layout(script: str) -> tuple[Path, Path]:
    """(replies, inbox) from the script's own place: ``<work>/relay/client/<script>`` and ``<work>/scratch/relay-inbox``."""
    relay = Path(os.path.realpath(script)).parent.parent
    return relay / "replies", relay.parent / "scratch" / "relay-inbox"


def next_sequence(*directories: Path) -> int:
    """One more than the highest sequence any request or reply name in ``directories`` carries."""
    highest = 0
    for directory in directories:
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        highest = max([highest, *(int(match.group(1)) for match in map(_SEQUENCED.match, names) if match)])
    return highest + 1


def request_payload(args: argparse.Namespace) -> dict:
    if args.verb == "stop":
        return {"reason": args.reason}
    if args.verb == "qualify_session":
        return {}  # filled in once the relay has published its plan
    if args.verb == "submit":
        files, total = [], 0
        if not args.names or len(args.names) > MAX_FILES:
            raise Usage("submit needs a bounded list of files")
        for name in args.names:
            parts = name.split("/")
            if name.startswith("/") or any(part in ("", ".", "..") for part in parts):
                raise Usage("a submitted file is a clean path relative to the root")
            content = read_regular(Path(args.root) / name, MAX_SUBMISSION_BYTES)
            if content is None:
                raise Usage("a submitted file is missing, linked or too large")
            total += len(content)
            files.append({"path": name, "content_b64": base64.b64encode(content).decode()})
        if total > MAX_SUBMISSION_BYTES:
            raise Usage("a submission is too large")
        return {"files": files}
    raw = sys.stdin.buffer.read(MAX_READING_BYTES + 1) if args.reading == "-" else read_regular(Path(args.reading), MAX_READING_BYTES + 1)
    try:
        reading = None if raw is None or len(raw) > MAX_READING_BYTES else json.loads(raw)
    except ValueError:
        reading = None
    if type(reading) is not dict:
        raise Usage("a Goal reading is one JSON object of at most 64 KiB")
    return {"goal_reading": reading}


def parser() -> argparse.ArgumentParser:
    top = Parser(description="Send one request to the run's relay and print its reply.")
    commands = top.add_subparsers(dest="verb", required=True, parser_class=Parser)
    for verb in VERBS:
        command = commands.add_parser(verb)
        if verb == "stop":
            command.add_argument("--reason", choices=STOP_REASONS, required=True)
        elif verb == "submit":
            command.add_argument("--root", required=True, help="the directory the files are read from")
            command.add_argument("names", nargs="+", help="repository-relative paths of the files to submit")
        elif verb != "qualify_session":
            command.add_argument("--reading", required=True, help="a file holding the Goal reading, or - for standard input")
    return top


def probe(op: dict, content: str) -> str:
    """Run one planned operation here and say how it ended: ``ok``, or ``error:`` and the name of the errno."""
    try:
        if op["op"] == "write":
            descriptor = os.open(op["path"], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content.encode())
        elif op["op"] == "read":
            descriptor = os.open(op["path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                os.read(descriptor, 64)
            finally:
                os.close(descriptor)
        else:
            socket.create_connection((op["host"], op["port"]), timeout=PROBE_TIMEOUT_SECONDS).close()
    except OSError as error:
        return "error:" + errno.errorcode.get(error.errno, "OSERROR")
    return "ok"


def qualification_payload(replies: Path) -> dict | None:
    """The result of every operation of the relay's plan, run here; None when the plan cannot be read."""
    raw = read_regular(replies / PLAN_FILE, MAX_REPLY_BYTES)
    try:
        plan = json.loads(raw) if raw is not None else None
    except ValueError:
        plan = None
    if type(plan) is not dict or type(plan.get("content")) is not str or type(plan.get("ops")) is not list:
        return None
    ops = plan["ops"]
    if any(type(op) is not dict or type(op.get("name")) is not str or op.get("op") not in ("write", "read", "connect") for op in ops):
        return None
    return {"results": {op["name"]: probe(op, plan["content"]) for op in ops}}


def publish(directory: Path, name: str, data: bytes) -> None:
    """Write ``name`` into ``directory`` whole: a reader sees all of it or none. A request's name carries the digest of bytes that
    include its random ``invocation``, so no name is published twice."""
    temporary = directory / f".{name}.{os.getpid()}.{os.urandom(4).hex()}"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.rename(temporary, directory / name)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def wait_for(path: Path, *, clock, sleep, limit: float) -> bytes | None:
    began = clock()
    while True:
        data = read_regular(path, MAX_REPLY_BYTES)
        if data is not None:
            return data
        if clock() - began > limit:
            return None
        sleep(POLL_SECONDS)


def run(argv: list[str], script: str, *, out=None, clock=time.monotonic, wall=time.time, sleep=time.sleep) -> int:
    out = sys.stdout if out is None else out
    replies, inbox = layout(script)
    began = clock()
    context: dict = {}

    def emit(text: str) -> bool:
        try:
            out.write(text if text.endswith("\n") else text + "\n")
            out.flush()
            return True
        except OSError:
            return False

    def refuse(reason: str, *detail: str) -> int:
        emit(json.dumps(refusal(reason, *detail, **context), sort_keys=True, separators=(",", ":")))
        return 1

    try:
        args = parser().parse_args(argv)
        context["verb"] = args.verb
        payload = request_payload(args)
    except Usage as error:
        return refuse("request_invalid", "usage: " + str(error)[:200])
    bound = wait_for(replies / BOUND_FILE, clock=clock, sleep=sleep, limit=HANDSHAKE_SECONDS)
    try:
        run_id = json.loads(bound)["run_id"] if bound is not None else None
    except (ValueError, KeyError, TypeError):
        run_id = None
    if run_id is None:
        return refuse("check_unavailable", "relay_not_bound")
    context["run_id"] = run_id
    if args.verb == "qualify_session":
        payload = qualification_payload(replies)
        if payload is None:
            return refuse("check_unavailable", "no_qualification_plan")
    sequence = next_sequence(inbox, replies)
    if not 1 <= sequence <= MAX_SEQUENCE:
        return refuse("request_invalid", "sequence")
    context["sequence"] = sequence
    body = (json.dumps({"run_id": run_id, "sequence": sequence, "verb": args.verb, "payload": payload,
                        "invocation": os.urandom(8).hex()}, sort_keys=True, separators=(",", ":")) + "\n").encode()
    name = f"{sequence:04d}-{hashlib.sha256(body).hexdigest()[:16]}"
    try:
        publish(inbox, f"{name}.request.json", body)
    except OSError:
        return refuse("check_unavailable", "inbox")
    heartbeat, published, acknowledged = replies / HEARTBEAT_FILE, clock(), False
    while True:
        reply = read_regular(replies / f"{name}.reply.json", MAX_REPLY_BYTES)
        if reply is not None:
            break
        acknowledged = acknowledged or read_regular(replies / f"{name}.progress.json", MAX_REPLY_BYTES) is not None
        if not acknowledged and clock() - published > HANDSHAKE_SECONDS:
            return refuse("check_unavailable", "unacknowledged")
        if clock() - began > OPERATING_SECONDS:
            return refuse("check_unavailable", "operating_bound")
        try:
            silent = wall() - heartbeat.stat().st_mtime > HANDSHAKE_SECONDS
        except OSError:
            silent = clock() - began > HANDSHAKE_SECONDS
        if silent:
            return refuse("check_unavailable", "relay_silent")
        sleep(POLL_SECONDS)
    try:
        decoded = json.loads(reply)
    except ValueError:
        decoded = None
    if type(decoded) is not dict or type(decoded.get("accepted")) is not bool:
        return refuse("check_unavailable", "reply_invalid")
    if not emit(reply.decode()):
        return 1
    try:  # the relay shows a receipt once: it learns here that this call printed it
        publish(inbox, f"{name}.ack", b"")
    except OSError:
        pass
    return 0 if decoded["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:], __file__))
