"""Controller-owned producer identities, executable staging and native containment.

PATH staging alone is not containment; the native boundary restricts execution.
"""

from __future__ import annotations

from contextlib import contextmanager
from enum import Enum
from dataclasses import asdict, dataclass, field, replace
import hashlib
import io
import json
import math
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from typing import Iterator, Sequence
from typing import Mapping
from types import MappingProxyType
from time import monotonic as phase_clock
import os
import platform
import re
from urllib.parse import urlsplit

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

from bench.candidate_sandbox import CandidateSandbox, candidate_sandbox, cargo_policy, run_contained
from bench.manifest import (DEVELOPMENT_CONDITIONS, canonical_json, producer_bindings,
                            require_git_revision, sha256_file, sha256_text)
from bench.trial_records import CliCondition, decode_record_json, record_dict
from bench.process_lifecycle import (ControllerStepTimeout, PhaseTimings, ProcessDeadline,
    capture_command, child_exited, wait_for_exit, finish_cleanup, stop_group as _stop_owned_group)


class ToolGuidance(str, Enum):
    FULL_HELP = "full_help"
    DISCOVERY = "discovery"
    REFERENCE = "reference"
    GUIDED = "guided"


# Keep the same ordinary utilities available in every condition.
UNIX_TOOLS = ("cat", "grep", "sed", "awk", "head", "tail", "wc", "tee", "mv", "cp", "mktemp")
# Claude Code 2.1.272 initializes with `env`; include it in every condition.
ORDINARY_TOOLS = (*UNIX_TOOLS, "jq", "env")

SOURCE_PINS = {
    CliCondition.ORIGINAL_MD: "0a02ee23fa61ae503b5d858e7440f6c22bb7a196",
    CliCondition.LEGACY: "4d857d2d8ab39d60613498e4a732c66a4494f4be",
    CliCondition.CURRENT_COMPACT: "3853f024eaebe5957c4f4ca60ddc109076dcd8c8",
    CliCondition.REDESIGNED: "df2a14ec51e36b295c8fc600e6152724b0327061",
    CliCondition.KEYWORD: "179bfd8753b2919e28379d81eba5a1661d185a49",
    CliCondition.LONG_FLAGS: "649c0131765be00a08e9bd630dfb114785321285",
    CliCondition.SHORT_FLAGS: "649c0131765be00a08e9bd630dfb114785321285",
}
UNAVAILABLE_MD = b'#!/bin/sh\nprintf "%s\\n" "md: unavailable here; use standard unix tools." >&2\nexit 1\n'


# What a pinned build exports. These tuples feed the archive digest in every pin's
# source_sha256, so their values and order never change.
ORIGINAL_SOURCE_PATHS = ("Cargo.toml", "Cargo.lock", "src", "benches/core.rs")
PACKAGE_SOURCE_PATHS = ("Cargo.toml", "Cargo.lock", "README.crate.md", "src", "benches")
DEVELOPMENT_EXTRA_PATHS = ("tests", "bench/inputs/t5_progress.md", "bench/inputs/t19_scale.md",
                           "bench/inputs/t21_frontmatter.md")
PRODUCER_INSPECTION_TIMEOUT_SECONDS = 1800
RUNNER_METADATA_TIMEOUT_SECONDS = 1800
RELEASE_BUILD_TIMEOUT_SECONDS = 14400
PROCESS_REAP_TIMEOUT_SECONDS = 300
# Local metadata normally completes in seconds; allow half an hour under load.
METADATA_TIMEOUT_SECONDS = 1800


@contextmanager
def closing_process_pipes(process: subprocess.Popen[bytes]) -> Iterator[subprocess.Popen[bytes]]:
    """Close captured pipes without Popen.__exit__'s unbounded implicit wait.

The caller owns termination and a finite reap; closing is not proof of exit.
"""
    try:
        yield process
    finally:
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def bounded_platform() -> str:
    """Capture the same platform string with a finite bound around uname too."""
    return inspect_producer([sys.executable, "-I", "-S", "-c",
        "import platform; print(platform.platform())"],
        timeout_seconds=METADATA_TIMEOUT_SECONDS).decode().strip()


class ProducerInspectionTimeout(ValueError):
    """Keep the established refusal while carrying only safe phase measurements."""

    def __init__(self, timings: PhaseTimings) -> None:
        super().__init__("producer inspection deadline exceeded")
        self.timings = timings
        self.phase = "producer_inspection"


def _metadata_command(argv: Sequence[str], *, cwd=None, env=None,
                      timeout_seconds: float = METADATA_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[bytes]:
    result = capture_command(argv, cwd=cwd, env=env, timeout_seconds=timeout_seconds)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, argv)
    return result


def _check_inspection_limits(timeout_seconds: float, output_limit: int) -> None:
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("invalid producer inspection deadline")
    if type(output_limit) is not int or output_limit < 0:
        raise ValueError("invalid producer inspection output limit")


def inspect_candidate(sandbox: CandidateSandbox, argv: Sequence[str], *,
                      timeout_seconds: float = PRODUCER_INSPECTION_TIMEOUT_SECONDS,
                      output_limit: int = 1024 * 1024) -> bytes:
    """Read bounded metadata from a binary built from candidate source, inside ``sandbox``.

    A caller opens one sandbox per binary and passes it to each probe of that binary.
    """
    _check_inspection_limits(timeout_seconds, output_limit)
    try:
        completed = sandbox.run(argv, env={"PATH": "/usr/bin:/bin"}, timeout_seconds=timeout_seconds,
                                output_limit=output_limit)
    except ProcessDeadline as error:
        raise ProducerInspectionTimeout(error.timings) from None
    if completed.returncode:
        raise ValueError(f"producer inspection exited {completed.returncode}")
    return completed.stdout


def inspect_producer(argv: Sequence[str], *, timeout_seconds: float = PRODUCER_INSPECTION_TIMEOUT_SECONDS,
                     output_limit: int = 1024 * 1024) -> bytes:
    """Read bounded metadata from a trusted program on the host, without changing its bytes."""
    _check_inspection_limits(timeout_seconds, output_limit)
    output: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout_seconds
    began = phase_clock()
    timings = PhaseTimings()
    outer_timeout = None
    with closing_process_pipes(subprocess.Popen(argv, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin"}, start_new_session=True)) as process:
        timings.spawn_seconds = phase_clock() - began
        drain_started = None
        try:
            if process.stdout is None or process.stderr is None:
                raise ValueError("producer inspection requires output pipes")
            with selectors.DefaultSelector() as selector:
                for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, name)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ProducerInspectionTimeout(timings)
                    for selected, _ in selector.select(min(0.05, remaining)):
                        captured = output[selected.data]
                        chunk = os.read(selected.fd, min(65536, output_limit + 1 - len(captured)))
                        if not chunk:
                            selector.unregister(selected.fileobj)
                            continue
                        if timings.first_byte_seconds is None:
                            timings.first_byte_seconds = phase_clock() - began
                        captured.extend(chunk)
                        if len(captured) > output_limit:
                            raise ValueError(f"producer inspection {selected.data} exceeds {output_limit} bytes")
                    if drain_started is None and child_exited(process):
                        drain_started = phase_clock()
            try:
                wait_for_exit(process, timeout_seconds=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ProducerInspectionTimeout(timings) from None
        except ControllerStepTimeout as error:
            outer_timeout = error
            error.timings = timings
            raise
        finally:
            timings.drain_seconds = None if drain_started is None else phase_clock() - drain_started
            cleanup_started = phase_clock()
            try:
                with finish_cleanup(timings):
                    try:
                        _stop_owned_group(process)
                    finally:
                        process.wait(timeout=PROCESS_REAP_TIMEOUT_SECONDS)
            except BaseException as error:
                if not isinstance(error, ControllerStepTimeout):
                    error.cleanup_fault = "step_cleanup_unverified"
                error.timings = timings
                if outer_timeout is not None:
                    outer_timeout.cleanup_fault = "step_cleanup_unverified"
                    raise outer_timeout from None
                raise
            finally:
                timings.cleanup_seconds = phase_clock() - cleanup_started
        if process.returncode:
            raise ValueError(f"producer inspection exited {process.returncode}")
        return bytes(output["stdout"])


@dataclass(frozen=True)
class CommandMetadata:
    name: str
    kind: str
    summary: str


@dataclass(frozen=True)
class ConditionPin:
    condition: CliCondition
    executable: str
    source_commit: str | None
    source_sha256: str
    build_sha256: str
    binary_sha256: str
    schema_sha256: str | None
    schema_path: str | None
    help_sha256: str | None = field(default=None, metadata={"omit_if_none": True})
    help_path: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self) -> None:
        if not isinstance(self.condition, CliCondition):
            raise ValueError("unknown CLI condition")
        for digest in (self.source_sha256, self.build_sha256, self.binary_sha256, self.schema_sha256, self.help_sha256):
            if digest is not None and (not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)):
                raise ValueError("invalid condition digest")

    @property
    def content_identity(self) -> str:
        # Locators may change without changing executable/source/schema identity.
        return sha256_text(canonical_json({key: value for key, value in asdict(self).items()
            if key not in ("executable", "schema_path", "help_path") and
            not (key == "help_sha256" and value is None)}))


def _original_command_names(top_level: str) -> tuple[str, ...]:
    section = top_level.partition("\nCommands:\n")[2].partition("\nOptions:\n")[0]
    names = tuple(row.split()[0] for row in section.splitlines() if row.strip() and row.split()[0] != "help")
    if not names or len(set(names)) != len(names) or any(re.fullmatch(r"[a-z]+(?:-[a-z]+)*", name) is None for name in names):
        raise ValueError("invalid original command help")
    return names


def _capture_original_help(executable: str) -> bytes:
    with candidate_sandbox(read=[Path(executable)]) as sandbox:
        def read(*arguments: str) -> str:
            return inspect_candidate(sandbox, [executable, *arguments, "--help"]).decode("utf-8")
        top_level = read()
        return canonical_json({"top_level": top_level,
            "commands": {name: read(name) for name in _original_command_names(top_level)}}).encode()


def _decode_original_help(payload: bytes) -> tuple[CommandMetadata, ...]:
    raw = decode_record_json(payload)
    if (type(raw) is not dict or set(raw) != {"top_level", "commands"} or
            type(raw["top_level"]) is not str or type(raw["commands"]) is not dict):
        raise ValueError("invalid original help evidence")
    names = _original_command_names(raw["top_level"])
    if set(raw["commands"]) != set(names):
        raise ValueError("original help command inventory mismatch")
    commands = []
    for name in names:
        help_text = raw["commands"][name]
        if type(help_text) is not str or not help_text.startswith(f"Usage: md {name} "):
            raise ValueError("invalid original command synopsis")
        mutating = any("--in-place" in line.split() for line in help_text.splitlines())
        commands.append(CommandMetadata(name, "mutation" if mutating else "query", ""))
    return tuple(commands)


def decode_schema(payload: bytes, condition: CliCondition) -> tuple[CommandMetadata, ...]:
    """Decode only producer command metadata, never a selector or patch schema."""
    raw = json.loads(payload)
    if not isinstance(raw, dict) or not isinstance(raw.get("schema_version"), str):
        raise ValueError("invalid producer schema envelope")
    entries = raw.get("commands")
    if not isinstance(entries, list) or not entries:
        raise ValueError("producer schema has no commands")
    commands = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"]:
            raise ValueError("invalid producer command name")
        if condition == CliCondition.LEGACY:
            if raw.get("binary_version") != "0.2.0" or entry.get("kind") not in ("query", "mutation"):
                raise ValueError("invalid legacy command metadata")
            if not isinstance(entry.get("args"), list) or not isinstance(entry.get("flags"), list):
                raise ValueError("invalid legacy command arguments")
            kind, summary = entry["kind"], ""
        elif condition in (CliCondition.CURRENT_COMPACT, CliCondition.REDESIGNED, CliCondition.KEYWORD,
                            CliCondition.LONG_FLAGS, CliCondition.SHORT_FLAGS, CliCondition.BASELINE, CliCondition.CANDIDATE):
            if raw["schema_version"] != "mdtools.v3" or type(entry.get("mutating")) is not bool:
                raise ValueError("invalid current command metadata")
            if any(not isinstance(entry.get(key), str) for key in ("summary", "input", "output")):
                raise ValueError("invalid current command description")
            kind = "mutation" if entry["mutating"] else "query"
            summary = entry["summary"]
        else:
            raise ValueError("no-md has no producer schema")
        commands.append(CommandMetadata(entry["name"], kind, summary))
    if len({command.name for command in commands}) != len(commands):
        raise ValueError("duplicate producer command")
    return tuple(commands)


def resolve_toolkit(search_path: str = "/usr/bin:/bin:/opt/homebrew/bin") -> dict[str, str]:
    """Freeze actual executable/symlink targets for the identical ordinary toolkit."""
    resolved = {}
    for name in (*ORDINARY_TOOLS, "bash", "sh"):
        found = shutil.which(name, path=search_path)
        if found is None:
            raise ValueError(f"required executable unavailable: {name}")
        executable = Path(found).resolve(strict=True)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError(f"nonexecutable toolkit object: {name}")
        resolved[name] = str(executable)
    return resolved


def selected_source(condition: CliCondition, *, compact_source_commit: str | None = None,
                    producer_commits: Mapping[str, str] | None = None) -> str:
    if not isinstance(condition, CliCondition):
        raise ValueError("unknown CLI condition")
    if compact_source_commit is not None:
        require_git_revision(compact_source_commit)
    if condition.value in DEVELOPMENT_CONDITIONS:
        if compact_source_commit is not None:
            raise ValueError("development source cannot use the compact override")
        return producer_bindings(producer_commits)[condition.value]
    if producer_commits is not None:
        raise ValueError("development source bindings cannot relabel historical conditions")
    return compact_source_commit if condition == CliCondition.CURRENT_COMPACT and compact_source_commit is not None else SOURCE_PINS[condition]


def verify_condition(pin: ConditionPin, *, compact_source_commit: str | None = None,
                     producer_commits: Mapping[str, str] | None = None) -> tuple[CommandMetadata, ...]:
    if compact_source_commit is not None:
        require_git_revision(compact_source_commit)
    executable = Path(pin.executable).resolve(strict=True)
    if not executable.is_file() or not os.access(executable, os.X_OK) or sha256_file(executable) != pin.binary_sha256:
        raise ValueError("condition binary digest mismatch")
    if pin.condition == CliCondition.NO_MD:
        if producer_commits is not None:
            raise ValueError("development source bindings cannot select unavailable md")
        if executable.read_bytes() != UNAVAILABLE_MD or any(value is not None for value in
                (pin.schema_sha256, pin.schema_path, pin.source_commit, pin.help_sha256, pin.help_path)):
            raise ValueError("invalid unavailable-md condition")
        if pin.source_sha256 != pin.binary_sha256 or pin.build_sha256 != pin.binary_sha256:
            raise ValueError("unavailable-md content identity mismatch")
        return ()
    expected_source = selected_source(pin.condition, compact_source_commit=compact_source_commit,
                                      producer_commits=producer_commits)
    if pin.source_commit != expected_source:
        raise ValueError("condition source pin mismatch")
    original = pin.condition == CliCondition.ORIGINAL_MD
    if original:
        if pin.help_path is None or pin.help_sha256 is None or pin.schema_path is not None or pin.schema_sha256 is not None:
            raise ValueError("original producer requires help evidence and no schema")
        evidence_path, evidence_digest = Path(pin.help_path).resolve(strict=True), pin.help_sha256
    else:
        if pin.schema_path is None or pin.help_path is not None or pin.help_sha256 is not None:
            raise ValueError("schema producer requires schema evidence and no help receipt")
        evidence_path, evidence_digest = Path(pin.schema_path).resolve(strict=True), pin.schema_sha256
    payload = evidence_path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != evidence_digest:
        raise ValueError("stored help digest mismatch" if original else "stored schema digest mismatch")
    build = decode_record_json(evidence_path.with_name("build.json").read_bytes())
    if not isinstance(build, dict) or sha256_text(canonical_json(build)) != pin.build_sha256 or build.get("source_sha256") != pin.source_sha256:
        raise ValueError("condition source/build digest mismatch")
    if original and (set(build) != {"argv", "environment", "cargo", "rustc", "source_commit", "source_sha256", "lock_sha256"} or
            any(type(build[name]) is not str or not build[name] for name in build if name != "argv") or
            build["argv"] != ["cargo", "build", "--locked", "--release", "--bin", "md"]):
        raise ValueError("invalid original build receipt")
    recorded_source = build.get("source_commit")
    if recorded_source is None and pin.condition.value not in DEVELOPMENT_CONDITIONS:
        recorded_source = SOURCE_PINS[pin.condition]
    if recorded_source != expected_source:
        raise ValueError("condition build source commit mismatch")
    if original:
        commands = _decode_original_help(payload)
        if _capture_original_help(str(executable)) != payload:
            raise ValueError("runtime original help mismatch")
        return commands
    keyword = pin.condition == CliCondition.KEYWORD
    with candidate_sandbox(read=[executable]) as sandbox:
        actual = inspect_candidate(sandbox, [str(executable), *(["schema"] if keyword else ["--json", "schema"])])
        if actual != payload:
            raise ValueError("runtime schema mismatch")
        version = inspect_candidate(sandbox, [str(executable), "version" if keyword else "--version"]).decode().strip()
    if pin.condition.value in DEVELOPMENT_CONDITIONS:
        package_version = build.get("package_version")
        if type(package_version) is not str or not package_version:
            raise ValueError("development build requires pinned package version")
        expected_version = "md " + package_version
    else:
        expected_version = "md 0.2.0" if pin.condition == CliCondition.LEGACY else "md 0.4.1"
    if version != expected_version:
        raise ValueError("runtime binary version mismatch")
    return decode_schema(payload, pin.condition)


def build_pinned_condition(repo: Path, condition: CliCondition, output: Path,
                           *, cargo: Path, compact_source_commit: str | None = None,
                           producer_commits: Mapping[str, str] | None = None) -> ConditionPin:
    """Build a pinned Git source export; never change the active checkout."""
    if not isinstance(condition, CliCondition):
        raise ValueError("unknown CLI condition")
    if condition not in SOURCE_PINS and condition.value not in DEVELOPMENT_CONDITIONS:
        raise ValueError("unavailable-md has no source build")
    if compact_source_commit is not None:
        require_git_revision(compact_source_commit)
    source_commit = selected_source(condition, compact_source_commit=compact_source_commit, producer_commits=producer_commits)
    resolved = _metadata_command(["git", "rev-parse", f"{source_commit}^{{commit}}"], cwd=repo).stdout.decode().strip()
    if resolved != source_commit:
        raise ValueError("source selection is not the exact resolved commit")
    source_paths = ORIGINAL_SOURCE_PATHS if condition == CliCondition.ORIGINAL_MD else PACKAGE_SOURCE_PATHS
    if condition.value in DEVELOPMENT_CONDITIONS:
        source_paths = (*source_paths, *DEVELOPMENT_EXTRA_PATHS)
    archive = _metadata_command(["git", "archive", source_commit, *source_paths], cwd=repo).stdout
    output = output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    source = output / "source"
    source.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        # Trusted pinned Git export, still refuse links and path traversal.
        for member in bundle.getmembers():
            if member.issym() or member.islnk() or Path(member.name).is_absolute() or ".." in Path(member.name).parts:
                raise ValueError("unsafe source archive member")
        bundle.extractall(source)
    # rustup dispatch depends on argv[0]'s name; preserve the cargo shim path.
    cargo = cargo.absolute()
    rustc = cargo.with_name("rustc")
    command = [str(cargo), "build", "--locked", "--release", "--bin", "md"]
    build_env = {"PATH": f"{cargo.parent}:/usr/bin:/bin", "HOME": str(Path.home()), "LC_ALL": "C", "CARGO_BUILD_JOBS": "1"}
    build = {"argv": ["cargo", *command[1:]], "environment": "cleared; PATH toolchain/system, HOME normal home, LC_ALL C",
        "cargo": _metadata_command([str(cargo), "--version"], env=build_env).stdout.decode().strip(),
        "rustc": _metadata_command([str(rustc), "-vV"], env=build_env).stdout.decode().strip(),
        "source_commit": source_commit, "source_sha256": hashlib.sha256(archive).hexdigest(), "lock_sha256": sha256_file(source / "Cargo.lock")}
    if condition.value in DEVELOPMENT_CONDITIONS:
        metadata = tomllib.loads((source / "Cargo.toml").read_text())
        package = metadata.get("package")
        if type(package) is not dict or type(package.get("version")) is not str or not package["version"]:
            raise ValueError("development producer requires explicit package version")
        build["package_version"] = package["version"]
    completed = run_contained(cargo_policy(cargo, source, repo), command, cwd=source, env=build_env,
                              timeout_seconds=RELEASE_BUILD_TIMEOUT_SECONDS)
    _write_pin_file(output / "build.stdout", completed.stdout)
    _write_pin_file(output / "build.stderr", completed.stderr)
    if completed.returncode != 0:
        raise ValueError(f"pinned build failed; evidence: {output}")
    executable = output / "md"
    shutil.copyfile(source / "target/release/md", executable)
    executable.chmod(0o500)
    _write_pin_file(output / "build.json", canonical_json(build).encode())
    if condition == CliCondition.ORIGINAL_MD:
        help_payload = _capture_original_help(str(executable))
        _decode_original_help(help_payload)
        _write_pin_file(output / "help.json", help_payload)
        pin = ConditionPin(condition, str(executable), source_commit, build["source_sha256"],
            sha256_text(canonical_json(build)), sha256_file(executable), None, None,
            hashlib.sha256(help_payload).hexdigest(), str(output / "help.json"))
    else:
        with candidate_sandbox(read=[executable]) as sandbox:
            schema = inspect_candidate(sandbox, [str(executable), *(["schema"] if condition == CliCondition.KEYWORD else ["--json", "schema"])])
        decode_schema(schema, condition)
        _write_pin_file(output / "schema.json", schema)
        pin = ConditionPin(condition, str(executable), source_commit, build["source_sha256"],
            sha256_text(canonical_json(build)), sha256_file(executable), hashlib.sha256(schema).hexdigest(), str(output / "schema.json"))
    _write_pin_file(output / "pin.json", canonical_json(record_dict(pin)).encode())
    verify_condition(pin, compact_source_commit=compact_source_commit, producer_commits=producer_commits)
    return pin


def _write_pin_file(path: Path, payload: bytes) -> None:
    with path.open("xb") as handle:
        path.chmod(0o600)
        handle.write(payload)


def stage_condition(pin: ConditionPin | None, output: Path, *, toolkit: dict[str, str], compact_source_commit: str | None = None,
                    producer_commits: Mapping[str, str] | None = None) -> ConditionPin:
    """Stage one selected md and shared utilities. This is not OS containment."""
    if set(toolkit) != set((*ORDINARY_TOOLS, "bash", "sh")):
        raise ValueError("toolkit names differ from frozen ordinary set")
    if pin is not None:
        verify_condition(pin, compact_source_commit=compact_source_commit, producer_commits=producer_commits)
    elif producer_commits is not None:
        raise ValueError("development source bindings require a producer")
    output = output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, source in toolkit.items():
        target = Path(source).resolve(strict=True)
        if not target.is_file() or not os.access(target, os.X_OK):
            raise ValueError("invalid toolkit executable")
        (output / name).symlink_to(target)
    executable = output / "md"
    if pin is None:
        _write_pin_file(executable, UNAVAILABLE_MD)
        executable.chmod(0o500)
        digest = hashlib.sha256(UNAVAILABLE_MD).hexdigest()
        return ConditionPin(CliCondition.NO_MD, str(executable), None, digest, digest, digest, None, None)
    shutil.copyfile(Path(pin.executable).resolve(strict=True), executable)
    if sha256_file(executable) != pin.binary_sha256:
        raise ValueError("staged condition binary digest mismatch")
    executable.chmod(0o500)
    return replace(pin, executable=str(executable))


def flag_reference(reference: str, aliases: object, condition: CliCondition) -> str:
    """Change only option spellings in the producer-owned reference text."""
    if (type(aliases) is not dict or not aliases or any(
            type(long) is not str or re.fullmatch(r"--[a-z][a-z-]*", long) is None or
            type(short) is not str or re.fullmatch(r"-[A-Za-z]", short) is None
            for long, short in aliases.items()) or len(set(aliases.values())) != len(aliases)):
        raise ValueError("invalid producer option aliases")
    reverse = {short: long for long, short in aliases.items()}
    try:
        long_reference = re.sub(r"(?<![\w-])-[A-Za-z](?![\w-])", lambda match: reverse[match[0]], reference)
        short_reference = re.sub(r"(?<![\w-])--[a-z][a-z-]*(?![\w-])", lambda match: aliases[match[0]], long_reference)
        if condition == CliCondition.LONG_FLAGS:
            return long_reference
        if condition == CliCondition.SHORT_FLAGS:
            return short_reference
    except KeyError as error:
        raise ValueError("reference option has no producer alias") from error
    raise ValueError("not a flag guidance condition")


def tool_reference(pin: ConditionPin, *, guidance: ToolGuidance = ToolGuidance.FULL_HELP, compact_source_commit: str | None = None,
                   producer_commits: Mapping[str, str] | None = None) -> str:
    guidance = ToolGuidance(guidance)
    if pin.condition in (CliCondition.LONG_FLAGS, CliCondition.SHORT_FLAGS) and guidance != ToolGuidance.REFERENCE:
        raise ValueError("flag guidance comparison requires reference guidance")
    if pin.condition.value in DEVELOPMENT_CONDITIONS and guidance != ToolGuidance.REFERENCE:
        raise ValueError("development comparison requires reference guidance")
    commands = verify_condition(pin, compact_source_commit=compact_source_commit, producer_commits=producer_commits)
    concise = guidance in (ToolGuidance.REFERENCE, ToolGuidance.GUIDED)
    context = [
        "Workspace: INPUT FILES and SUPPORT FILES paths are relative to your starting working directory. "
        "Use those paths as written; do not search the host checkout. Temporary files belong under $TMPDIR.",
        "Final response: follow OUTPUT exactly. When OUTPUT requests JSON, return only the JSON value "
        "or permitted JSON fence, without an introduction, explanation, or closing text.",
    ] if concise else []
    lines = ["Ordinary tools: " + ", ".join(ORDINARY_TOOLS) + ". Bash builtins are available."]
    lines.append('Use mktemp "$TMPDIR/example.XXXXXX" to create temporary files inside scratch.')
    if pin.condition == CliCondition.NO_MD:
        return "\n".join([*lines, "md is unavailable; its stub exits 1. Use ordinary tools.", *context])
    if guidance == ToolGuidance.DISCOVERY:
        discovery = ("md is available. Discover its commands with md help and md help COMMAND."
            if pin.condition == CliCondition.KEYWORD else "md is available. Discover its commands with md --help and md <command> --help.")
        return "\n".join([*lines, discovery])
    if concise:
        if guidance == ToolGuidance.REFERENCE:
            lines.append("Choose the best tool for each step: md handles Markdown structure "
                "(headings, sections, GFM tasks, tables, frontmatter, links); POSIX tools handle "
                "plain line/text work, JSON projection, and payload files.")
        else:
            lines.append("Guided md exercise: read/select Markdown structure and perform requested Markdown edits through md. "
                "POSIX tools may prepare payload files and project JSON, but must not replace md's structural operations. "
                "If blocked, stop rather than silently substitute a text-editing command.")
        if pin.schema_path is not None:
            producer = decode_record_json(Path(pin.schema_path).read_bytes())
            if "agent_reference" in producer:
                reference = producer["agent_reference"]
                if type(reference) is not str or not reference.strip():
                    raise ValueError("producer agent_reference must be nonempty text")
                if pin.condition in (CliCondition.LONG_FLAGS, CliCondition.SHORT_FLAGS):
                    reference = flag_reference(reference, producer.get("cli_option_aliases"), pin.condition)
                return "\n".join([*lines, reference, *context])
        if pin.condition in (CliCondition.KEYWORD, CliCondition.LONG_FLAGS, CliCondition.SHORT_FLAGS,
                             CliCondition.BASELINE, CliCondition.CANDIDATE):
            raise ValueError("selected producer requires its agent reference")
        lines.extend(["md selects structural objects rather than text lookalikes or guessed line numbers. "
            "Its query results supply exact target addresses or locators for subsequent reads and edits.",
            "Use md <command> --help for flags and examples before an unfamiliar operation; do not guess its arguments. "
            "Explicit --json returns structured output. Follow the task's required final answer format.",
            "Document edits need --in-place (-i) to be saved; printing changed Markdown is only a preview.",
            "Command reference (FILE is the input document):"])
    if not concise:
        json_option = "json" if pin.condition == CliCondition.KEYWORD else "--json"
        lines.append(f"CLI condition: {pin.condition.value}; explicit {json_option} is available.")
    with candidate_sandbox(read=[Path(pin.executable)]) as sandbox:
        if pin.condition == CliCondition.KEYWORD:
            producer = decode_record_json(Path(pin.schema_path).read_bytes())
            syntax = producer.get("cli_syntax")
            if type(syntax) is not dict or syntax.get("style") != "keywords" or type(syntax.get("commands")) is not list:
                raise ValueError("keyword producer requires reflected syntax metadata")
            for entry in syntax["commands"]:
                path = entry.get("path") if type(entry) is dict else None
                if type(path) is not list or not path or any(type(word) is not str or not word for word in path):
                    raise ValueError("invalid keyword help path")
                help_output = inspect_candidate(sandbox, [pin.executable, "help", *path]).decode()
                lines.append(help_output.rstrip())
            return "\n".join([*lines, *context])
        for command in commands:
            help_output = inspect_candidate(sandbox, [pin.executable, command.name, "--help"]).decode()
            if not concise:
                lines.extend([f"md {command.name} ({command.kind}): {command.summary}", help_output.rstrip()])
                continue
            usage = next((line.removeprefix("Usage: ") for line in help_output.splitlines()
                if line.startswith("Usage: ")), None)
            if usage is None:
                raise ValueError("producer help lacks a command synopsis")
            lines.append(usage + (f" — {command.summary}" if command.summary else ""))
            if command.name == "query":
                examples = help_output.partition("\nExamples:\n")[2].split("\n\n", 1)[0]
                if examples:
                    lines.extend(["Query examples:", examples.rstrip()])
            if command.name == "read" and "--save-snapshot" in help_output:
                lines.append("For edits, save the selected read's observation: "
                    "md read FILE --section HEADING --save-snapshot NEW_PATH. "
                    "The snapshot path must not already exist. Use --address JSON or --query JSON for other targets; "
                    "pass the saved snapshot to an edit action.")
            if command.name == "patch":
                actions = help_output.partition("\nCommands:\n")[2].split("\n\n", 1)[0]
                if actions:
                    lines.append("Patch action syntax:")
                    for row in actions.splitlines():
                        action = row.split()[0]
                        action_help = inspect_candidate(sandbox, [pin.executable, "patch", "REFERENCE.md", action, "--help"]).decode()
                        action_usage = next((line.removeprefix("Usage: ") for line in action_help.splitlines()
                            if line.startswith("Usage: ")), None)
                        if action_usage is None:
                            raise ValueError("producer help lacks a patch-action synopsis")
                        lines.append(action_usage)
                    lines.extend([
                        "Read action arguments with md patch FILE ACTION --help. "
                        "Actions consume saved observations; add --in-place to commit. "
                        "Prefer a matching action over assembling raw Patch JSON."])
                else:
                    lines.append("For edits, md read --json supplies current snapshot/guard evidence. "
                        "md patch consumes Patch JSON; consult md patch --help and md schema for the exact format.")
    return "\n".join([*lines, *context])


def classify_md_argv(argv: Sequence[str], commands: tuple[CommandMetadata, ...]) -> str | None:
    """Observed direct argv classification, never shell enforcement/mutation proof."""
    if not argv:
        return None
    names = {command.name: command.kind for command in commands}
    for token in argv[1:]:
        if token == "--json":
            continue
        return names.get(token)
    return None


def build_runner_command(command: Sequence[str], *, runner: str) -> list[str]:
    """Admit an explicitly supplied synthetic executable, never a provider default.

The synthetic command is trusted controller code, not agent-controlled code.
This validation is not a network or filesystem sandbox.
"""
    if runner != "synthetic":
        raise ValueError("unsupported runner: only synthetic execution is available")
    if isinstance(command, (str, bytes)) or not isinstance(command, Sequence) or not command:
        raise ValueError("synthetic command must be a nonempty argv sequence")
    if any(not isinstance(arg, str) or "\0" in arg for arg in command):
        raise ValueError("synthetic argv entries must be strings without NUL")
    executable = Path(command[0])
    if any(component.is_symlink() for component in (executable, *executable.parents)):
        raise ValueError("symlink component in synthetic executable")
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("synthetic executable must be an absolute executable file")
    return list(command)


CLAUDE_VERSION = "2.1.283"
CLAUDE_SHA256 = "d8cb1e5c79684cc12a8bfc813e3a2073406921b6245744b3009be3ab5651d21e"
DYLD_PROFILE = Path("/System/Library/Sandbox/Profiles/dyld-support.sb")
CLAUDE_FLAGS = (
    "--print", "--safe-mode", "--restricted", "--tools", "Bash", "--allowedTools", "Bash",
    "--permission-mode", "dontAsk", "--permission-prompts", "none", "--disable-slash-commands",
    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
    "--settings", '{"sandbox":{"enabled":false},"disableAllHooks":true}',
    "--no-session-persistence", "--no-chrome", "--output-format", "stream-json", "--verbose",
)


@dataclass(frozen=True)
class ClaudeRunner:
    """One pinned CLI configuration, not launch authority.

An explicit loopback endpoint is synthetic. Explicit None selects the real
Anthropic backend; harness admission then requires a matching bounded grant.
Constructing/verifying this configuration neither reads auth nor calls a model.
"""
    executable: str
    endpoint: str | None
    model: str
    effort: str | None
    thinking_policy: str
    max_turns: int = 30
    attempt_usd: float = 0.1

    def __post_init__(self) -> None:
        import math
        if self.endpoint is not None:
            endpoint = urlsplit(self.endpoint)
            if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or
                endpoint.port is None or endpoint.username is not None or endpoint.password is not None or
                endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
                raise ValueError("scripted endpoint must be explicit IPv4 loopback HTTP")
        choices = {"claude-sonnet-5": ("high", "adaptive"),
                   "claude-haiku-4-5-20251001": (None, "disabled")}
        if choices.get(self.model) != (self.effort, self.thinking_policy):
            raise ValueError("unverified model/effort/thinking configuration")
        if type(self.max_turns) is not int or self.max_turns <= 0:
            raise ValueError("positive integer turn limit required")
        if type(self.attempt_usd) not in (int, float) or not math.isfinite(self.attempt_usd) or self.attempt_usd <= 0:
            raise ValueError("positive finite attempt cap required")

    @property
    def backend(self) -> str:
        return "claude_cli" if self.endpoint is None else "synthetic"

    def verify(self) -> None:
        if platform.system() != "Darwin":
            raise ValueError("native runner requires macOS")
        build_runner_command([self.executable], runner="synthetic")
        if sha256_file(self.executable) != CLAUDE_SHA256:
            raise ValueError("preserved Claude binary changed; no fallback")
        self.provenance_locators()
        version = _metadata_command([self.executable, "--version"], env={"PATH": "/usr/bin:/bin", "DISABLE_AUTOUPDATER": "1"},
            timeout_seconds=RUNNER_METADATA_TIMEOUT_SECONDS).stdout.decode().strip()
        if version != CLAUDE_VERSION + " (Claude Code)":
            raise ValueError("preserved Claude version mismatch")

    def provenance_locators(self) -> dict[str, str]:
        """Retain source/copy provenance without requiring the old install.

Only the independent copy is executable authority. The updater-owned source
can disappear; its saved path is provenance, not a fallback or a read target.
"""
        receipt = Path(self.executable).with_name("pin.json")
        if any(part.is_symlink() for part in (receipt, *receipt.parents)):
            raise ValueError("unsafe runner pin receipt")
        raw = json.loads(receipt.read_bytes())
        if (type(raw) is not dict or raw.get("sha256") != CLAUDE_SHA256 or
            raw.get("version_output") != CLAUDE_VERSION + " (Claude Code)"):
            raise ValueError("runner source/copy provenance mismatch")
        source, copied = raw.get("source_path"), raw.get("executable_path")
        if (type(source) is not str or type(copied) is not str or not Path(source).is_absolute() or
            not Path(copied).is_absolute() or source == copied or source == self.executable):
            raise ValueError("runner requires distinct source/copy locators")
        return {"runner_source": source, "runner_preserved_at": copied,
                "runner_pin_receipt": str(receipt), "runner": self.executable}

    def command(self) -> list[str]:
        argv = [self.executable, *CLAUDE_FLAGS, "--model", self.model,
                "--max-turns", str(self.max_turns), "--max-budget-usd", str(self.attempt_usd)]
        if self.effort is not None:
            argv.extend(["--effort", self.effort])
        return argv

    def verify_subscription(self, environment: dict[str, str]) -> None:
        """Check the environment the model process will actually receive."""
        try:
            result = _metadata_command([self.executable, "auth", "status", "--json"],
                env=environment, timeout_seconds=RUNNER_METADATA_TIMEOUT_SECONDS)
            state = json.loads(result.stdout)
        except ProcessDeadline as error:
            failure = ValueError("Max subscription authentication could not be verified: timeout")
            failure.timings = error.timings
            raise failure from None
        except (OSError, subprocess.SubprocessError, ValueError):
            raise ValueError("Max subscription authentication could not be verified") from None
        if (type(state) is not dict or state.get("loggedIn") is not True or
            state.get("authMethod") != "claude.ai" or state.get("subscriptionType") != "max"):
            raise ValueError("Max subscription authentication required in the launch environment")


def native_profile(workspace: Path, toolkit: dict[str, str]) -> str:
    """Render one default-deny Bash profile; no shell-syntax enforcement."""
    def literal(path: str | Path) -> str:
        return "(literal " + json.dumps(str(path)) + ")"
    def subpath(path: str | Path) -> str:
        return "(subpath " + json.dumps(str(path)) + ")"
    executables = [*toolkit.values(), str(workspace / "bin/md")]
    staged_tools = [workspace / "bin" / name for name in toolkit]
    writable = [workspace / "fixtures", workspace / "scratch", workspace / "control/config/shell-snapshots"]
    ancestors = {parent for target in [*writable, *(Path(p) for p in executables)] for parent in target.parents}
    return "\n".join([
        "(version 1) (deny default)",
        '(import "/System/Library/Sandbox/Profiles/dyld-support.sb")',
        # sysconf(_SC_PAGESIZE) returns -1 without this read; Rust then aborts
        # while mapping its stack guard. Other process/kernel data stays denied.
        '(allow sysctl-read (sysctl-name "hw.pagesize_compat"))',
        "(allow process-fork)",
        "(allow process-exec " + " ".join(map(literal, executables)) + ")",
        "(allow file-read* " + " ".join(map(subpath, ["/System/Library", "/usr/lib", "/usr/share", *writable])) +
            " " + " ".join(map(literal, [*executables, *staged_tools, "/dev/null", "/dev/random", "/dev/urandom"])) + ")",
        "(allow file-read-metadata " + " ".join(map(literal, sorted(ancestors))) + ")",
        "(allow file-write* " + " ".join(map(subpath, writable)) + ' (literal "/dev/null"))', "",
    ])


@dataclass(frozen=True)
class NativeBoundary:
    workspace: Path
    launcher: Path
    registry: Path
    hashes: Mapping[str, str]
    modes: Mapping[str, int]
    platform_identity: str

    def __post_init__(self) -> None:
        if set(self.hashes) != set(self.modes):
            raise ValueError("boundary hash/mode asset sets differ")
        object.__setattr__(self, "hashes", MappingProxyType(dict(self.hashes)))
        object.__setattr__(self, "modes", MappingProxyType(dict(self.modes)))

    def verify(self) -> None:
        if bounded_platform() != self.platform_identity:
            raise ValueError("native platform identity changed")
        for name, expected in self.hashes.items():
            path = Path(name)
            if (any(part.is_symlink() for part in (path, *path.parents)) or sha256_file(path) != expected or
                path.stat().st_mode & 0o777 != self.modes[name]):
                raise ValueError("native boundary asset changed")
        if not os.access(self.launcher, os.X_OK) or not self.registry.is_dir():
            raise ValueError("native launcher/registry unavailable")

    def parent_environment(self, runner: ClaudeRunner) -> dict[str, str]:
        """After grant admission only, preserve app-owned normal authentication.

Auth values are never recorded, hashed, or passed through to the Bash child.
Tests replace the process environment with invented values. Synthetic mode
never inspects the inherited environment, even if live auth exists there.
"""
        env: dict[str, str] = {}
        if runner.backend == "claude_cli":
            for name in ("HOME", "USER", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY",
                         "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
                if name in os.environ:
                    env[name] = os.environ[name]
        # Keep staged md first in Claude's shell snapshot. Claude Code 2.1.283
        # also needs USER and the system security command for Keychain lookup;
        # the separate Bash profile still denies that command and credential reads.
        env.update({"PATH": str(self.workspace / "bin"), "SHELL": "/bin/bash", "LC_ALL": "C",
            "TMPDIR": str(self.workspace / "scratch"), "CLAUDE_CODE_TMPDIR": str(self.workspace / "scratch"),
            "CLAUDE_CODE_SHELL": str(self.launcher),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"})
        if runner.backend == "synthetic":
            env.update({"CLAUDE_CONFIG_DIR": str(self.workspace / "control/config"),
                        "ANTHROPIC_BASE_URL": runner.endpoint, "ANTHROPIC_API_KEY": "synthetic-local-only"})
        else:
            env["PATH"] += ":/usr/bin:/bin"
            env["ANTHROPIC_BASE_URL"] = "https://api.anthropic.com"
        if runner.thinking_policy == "disabled":
            env["MAX_THINKING_TOKENS"] = "0"
        return env


NATIVE_WARMUP_TIMEOUT_SECONDS = 1800


class NativeWarmupError(ValueError):
    """Local launcher preparation failed after its owned process was stopped."""

    def __init__(self, message: str, *, timed_out: bool = False, timings: PhaseTimings | None = None) -> None:
        super().__init__(message)
        self.reason_code = "native_launcher_warmup_timeout" if timed_out else "native_launcher_warmup_fault"
        self.timings = timings


def _warm_native_launcher(launcher: Path, registry: Path) -> None:
    # First execution precedes Claude Code 2.1.283's timed shell probes.
    began = phase_clock()
    timings = PhaseTimings()
    outer_timeout = None
    try:
        process = subprocess.Popen([str(launcher)], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"}, start_new_session=True)
    except OSError:
        raise NativeWarmupError("native launcher warm-up could not start") from None
    timings.spawn_seconds = phase_clock() - began
    try:
        wait_for_exit(process, timeout_seconds=NATIVE_WARMUP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise NativeWarmupError("native launcher warm-up timed out", timed_out=True, timings=timings) from None
    except ControllerStepTimeout as error:
        outer_timeout = error
        error.timings = timings
        raise
    finally:
        cleanup_started = phase_clock()
        try:
            with finish_cleanup(timings):
                try:
                    _stop_owned_group(process)
                finally:
                    process.wait(timeout=PROCESS_REAP_TIMEOUT_SECONDS)
        except BaseException as error:
            if not isinstance(error, ControllerStepTimeout):
                error.cleanup_fault = "step_cleanup_unverified"
            error.timings = timings
            if outer_timeout is not None:
                outer_timeout.cleanup_fault = "step_cleanup_unverified"
                raise outer_timeout from None
            raise
        finally:
            timings.cleanup_seconds = phase_clock() - cleanup_started
    if process.returncode != 78 or {path.name for path in registry.iterdir()} != {".lock"}:
        raise NativeWarmupError("native launcher warm-up changed registration or exit status")


def prepare_native_boundary(workspace: Path, condition: ConditionPin | None,
                            *, toolkit: dict[str, str], compact_source_commit: str | None = None,
                            producer_commits: Mapping[str, str] | None = None) -> NativeBoundary:
    """Create controller-private launcher/config and stage only the selected md.

The standalone Python file is a separate boundary because it must run before
the Bash sandbox without importing agent-writable or third-party Python code.
"""
    if platform.system() != "Darwin":
        raise ValueError("native containment requires macOS")
    workspace = workspace.resolve(strict=True)
    if workspace.stat().st_mode & 0o077 or workspace.stat().st_uid != os.getuid():
        raise ValueError("native workspace must be private and controller-owned")
    for name in ("fixtures", "scratch"):
        target = workspace / name
        if target.is_symlink() or not target.is_dir():
            raise ValueError("native workspace requires private fixture/scratch directories")
    if toolkit.get("bash") != "/bin/bash" or toolkit.get("sh") != "/bin/sh":
        raise ValueError("native launcher requires verified system Bash/sh")
    stage_condition(condition, workspace / "bin", toolkit=toolkit, compact_source_commit=compact_source_commit,
                    producer_commits=producer_commits)
    control = workspace / "control"
    control.mkdir(mode=0o700)
    for name in ("registry", "config", "config/shell-snapshots"):
        (control / name).mkdir(mode=0o700)
    _write_pin_file(control / "registry/.lock", b"")
    source = Path(__file__).with_name("claude_shell.py")
    launcher = control / "bash-eval-launcher"
    _write_pin_file(launcher, source.read_bytes())
    launcher.chmod(0o500)
    _warm_native_launcher(launcher, control / "registry")
    profile = control / "profile.sb"
    _write_pin_file(profile, native_profile(workspace, toolkit).encode())
    child_env = {"PATH": str(workspace / "bin"), "SHELL": "/bin/bash", "LC_ALL": "C",
                 "TMPDIR": str(workspace / "scratch"), "CLAUDE_CODE_TMPDIR": str(workspace / "scratch")}
    config = control / "shell.json"
    _write_pin_file(config, canonical_json({"profile": str(profile), "profile_sha256": sha256_file(profile),
        "registry": str(control / "registry"), "bash": "/bin/bash", "environment": child_env}).encode())
    assets = [launcher, profile, config, DYLD_PROFILE, Path("/usr/bin/python3"), Path("/usr/bin/sandbox-exec"),
              workspace / "bin/md", *(Path(p) for p in toolkit.values())]
    boundary = NativeBoundary(workspace, launcher, control / "registry",
        {str(path): sha256_file(path) for path in assets},
        {str(path): path.stat().st_mode & 0o777 for path in assets}, bounded_platform())
    boundary.verify()
    _write_pin_file(control / "boundary.json", canonical_json({"hashes": dict(boundary.hashes), "modes": dict(boundary.modes),
        "platform_identity": boundary.platform_identity, "profile_template_sha256":
        sha256_text(native_profile(Path("/@attempt"), toolkit))}).encode())
    return boundary
