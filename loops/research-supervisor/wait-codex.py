"""Observe a Codex terminal without typing; all child commands have a deadline.

Usage: wait-codex.py SESSION_ID REPLY_DIR [--pane]
Exit 0 for a newer reply or six idle polls without one. Exit 3 for attention
or four polls where both process lookups conclusively find no session.
A failed observation is unknown, never evidence that a process is gone.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

COMMAND_TIMEOUT_SECONDS = 300
POLL_SECONDS = 30
GONE_POLLS = 4
IDLE_POLLS = 6
SESSIONS = Path.home() / ".codex/sessions"


def run_command(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=COMMAND_TIMEOUT_SECONDS,
                              env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None


def latest_reply(session_id: str, replies: Path) -> tuple[int, str] | None:
    best = None
    try:
        files = list(replies.glob("*.json"))
    except OSError:
        return None
    for path in files:
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError, UnicodeError):
            continue
        if (isinstance(record, dict) and record.get("session_id") == session_id and
                type(record.get("captured_at_ms")) is int and
                (best is None or record["captured_at_ms"] > best[0])):
            best = (record["captured_at_ms"], str(path))
    return best


def _tty(value: str) -> str | None:
    if value in ("?", "??", "-", ""):
        return None
    return value if value.startswith("/dev/") else "/dev/" + value


def rollout_ttys(session_id: str) -> tuple[set[str], bool]:
    try:
        files = sorted(SESSIONS.rglob("rollout-*-" + session_id + ".jsonl"))
    except OSError:
        return set(), False
    if not files:
        return set(), True
    result = run_command(["lsof", "-nP", "-Fpc", "--", *map(str, files)])
    if result is None:
        return set(), False
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return set(), True
    if result.returncode != 0:
        return set(), False
    pids = []
    for line in result.stdout.splitlines():
        if line.startswith("p"):
            if not line[1:].isdigit():
                return set(), False
            pids.append(line[1:])
    if not pids:
        return set(), False
    processes = run_command(["ps", "-p", ",".join(pids), "-o", "tty=,comm="])
    if processes is None or processes.returncode != 0 or not processes.stdout.strip():
        return set(), False
    ttys = set()
    found_without_tty = False
    for line in processes.stdout.splitlines():
        columns = line.strip().split(None, 1)
        if len(columns) != 2:
            return set(), False
        terminal, executable = columns
        if Path(executable).name == "codex":
            terminal = _tty(terminal)
            if terminal is None:
                found_without_tty = True
            else:
                ttys.add(terminal)
    return ttys, not found_without_tty


def argument_ttys(session_id: str) -> tuple[set[str], bool]:
    result = run_command(["ps", "-axo", "tty=,comm=,args="])
    if result is None or result.returncode != 0 or not result.stdout.strip():
        return set(), False
    ttys = set()
    found_without_tty = False
    for line in result.stdout.splitlines():
        columns = line.strip().split(None, 2)
        if len(columns) != 3:
            return set(), False
        terminal, executable, arguments = columns
        if Path(executable).name == "codex" and session_id in arguments.split():
            terminal = _tty(terminal)
            if terminal is None:
                found_without_tty = True
            else:
                ttys.add(terminal)
    return ttys, not found_without_tty


def pane_for_ttys(ttys: set[str]) -> int | None:
    result = run_command(["wezterm", "cli", "list", "--format", "json"])
    if result is None or result.returncode != 0:
        return None
    try:
        panes = json.loads(result.stdout)
    except ValueError:
        return None
    if not isinstance(panes, list) or any(not isinstance(pane, dict) for pane in panes):
        return None
    matches = [pane.get("pane_id") for pane in panes
               if isinstance(pane.get("tty_name"), str) and pane["tty_name"] in ttys]
    if len(matches) == 1 and type(matches[0]) is int:
        return matches[0]
    return None


def codex_pane(session_id: str) -> tuple[int | None, str | None]:
    primary, primary_known = rollout_ttys(session_id)
    if primary:
        pane = pane_for_ttys(primary)
        if pane is not None:
            return pane, None
    fallback, fallback_known = argument_ttys(session_id)
    if fallback:
        pane = pane_for_ttys(fallback)
        if pane is not None:
            return pane, None
    if primary_known and fallback_known and not primary and not fallback:
        return None, "not found"
    return None, "observation unknown"


def screen_tail(pane: int) -> list[str] | None:
    result = run_command(["wezterm", "cli", "get-text", "--pane-id", str(pane)])
    if result is None or result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if line.strip()][-8:]


def watch(session_id: str, replies: Path) -> int:
    started_ms = int(time.time() * 1000)
    gone = idle = 0
    idle_pane = None
    while True:
        reply = latest_reply(session_id, replies)
        if reply and reply[0] > started_ms:
            print(f"codex turn finished: record {reply[1]}")
            return 0
        pane, reason = codex_pane(session_id)
        if reason == "not found":
            gone += 1
            idle = 0
            idle_pane = None
            if gone >= GONE_POLLS:
                print("codex process for the session is gone")
                return 3
        elif pane is not None:
            gone = 0
            lines = screen_tail(pane)
            if lines is None:
                idle = 0
                idle_pane = None
            else:
                screen = "\n".join(lines)
                if (re.search(r"usage limit|rate limit|press enter to confirm", screen, re.I) or
                        (re.search(r"› 1\.", screen) and
                         not re.search(r"No action is required", screen, re.I))):
                    print(f"codex needs attention in pane {pane}")
                    return 3
                if ("Ask Codex to do anything" in screen and
                        "Working" not in screen and "Pursuing goal" not in screen and
                        "esc to interrupt" not in screen.casefold()):
                    idle = idle + 1 if idle_pane == pane else 1
                    idle_pane = pane
                    if idle >= IDLE_POLLS:
                        # A reply can land after the lookup at the top of this poll.
                        reply = latest_reply(session_id, replies)
                        if reply and reply[0] > started_ms:
                            print(f"codex turn finished: record {reply[1]}")
                        else:
                            print(f"codex idle without a reply record: pane {pane}")
                        return 0
                else:
                    idle = 0
                    idle_pane = None
        else:
            gone = idle = 0
            idle_pane = None
        time.sleep(POLL_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_id")
    parser.add_argument("reply_dir", type=lambda value: Path(value).expanduser())
    parser.add_argument("--pane", action="store_true")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", args.session_id):
        parser.error("SESSION_ID must be a UUID")
    if args.pane:
        print(codex_pane(args.session_id))
        return 0
    return watch(args.session_id, args.reply_dir)


if __name__ == "__main__":
    raise SystemExit(main())
