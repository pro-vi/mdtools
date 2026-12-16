"""One qualification run, from a passed gate to a closed run: the launch packet, admission, the start of the run session, its
relay, the close and a summary beside the close.

Every machine-specific value (paths, executables, the Codex home, the account, the owner's words, the study, the pane) comes from
one local inputs file the supervisor fills; it is decoded strictly and its digest is frozen into the packet, so a later edit is
found by every command. Nothing private is compiled in. The records built here are the ones ``control.py`` and ``bench/research.py``
define, made with their own constructors and decoders; this module composes them and decides nothing they decide. It lives beside
``launch.py`` and not in it because ``control.py`` imports ``launch.py``.

Nothing here runs unless a command is called, and the commands that reach a real program (the quota reader, the terminal, the
envelope replay, a Codex session) take that program as a port. ``close.json`` stays the canonical result of a run; the summary
written beside it authorizes nothing, and no command admits a second run.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from decimal import Decimal
from enum import Enum
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Callable, Iterator, Mapping, Protocol, Sequence, runtime_checkable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import containment
import control
import launch
import relay
import usage
from bench import research
from bench.candidate_sandbox import SandboxRefused
from bench.claude_shell import ContainmentError, ProcessIdentity, process_state
from bench.manifest import (CORPUS_PATHS, CampaignConfig, DevelopmentPreparationConsent, canonical_json, require_git_revision,
                            sha256_file, sha256_text)
from bench.trial_records import SCHEMA, RecordIntegrityError, decode_record_json, record_dict
from quota_reader import PassiveQuotaReader
from records import (OPEN_OUTCOMES, STUDY_SLOTS, UNAVAILABLE, Outcome, Refused, Run, Store, bytes_digest, digest, hex_digest, integer, is_live,
                     json_bytes, jsonable, load, make, phase_intervals, private_directory, process_holder, sequence, text, write_once)

# What the qualification run is: the frozen definition of the development screen it measures and of the session that runs it.
ROUTE = "resource"
RUN_MODEL, RUN_EFFORT = "gpt-6.1-sol", "xhigh"
EVALUATION_MODEL, EVALUATION_THINKING = "claude-haiku-4-5-20251001", "disabled"
# The settings the earlier development runs' definitions carried (``bench/harness.py`` default seed, the limits ``bench/confirmation.py``
# checks): a frozen 180-second trial deadline, 30 turns, a 0.10 allowance for one attempt.
SEED, TIMEOUT_SECONDS, MAX_TURNS, ATTEMPT_USD = 1729, 180, 30, 0.1
MINIMUM_REMAINING_USD, PER_RUN_MAX_USD = Decimal("1.50"), Decimal("10")  # the envelope policy's start minimum and per-run cap
# Frozen in the packet before anything is spent: a nominee of this run may go to independent validation and nowhere else, and only if
# every operational obligation held. A failed one means a stopped or invalid run, whatever a classifier would say of its numbers.
NOMINATION_RULE = {
    "eligible_for": "independent validation only",
    "requires": ["final source verified", "the sandbox probe of the bound home passed at admission",
                 "preflight passed before any trial",
                 "the session was qualified before any trial: its real tool permissions and an answer collected through exec",
                 "every scheduled attempt completed", "close verified the scientific and continuation evidence"],
    "never": ["adoption", "promotion", "release"]}
SEGMENT_RULE = {**NOMINATION_RULE, "eligible_for": "development measurement only",
                "never": ["nomination", *NOMINATION_RULE["never"]]}
RESERVED_ENVIRONMENT = ("PATH", "CARGO_BUILD_JOBS")  # the packet sets these; the inputs cannot
MAX_QUOTE_CHARACTERS = 16000  # chosen: the approval text of a start message is some kilobytes
INPUTS_RECORD = "qualification_inputs"
PACKET_RECORD = "launch_packet"
LAUNCH_ATTEMPT = "launch-attempt-{:04d}.json"
RELAY_ATTEMPT = "relay-start-{:04d}.json"
RELAY_CHILD = "relay-child-{:04d}.json"  # the process a relay start made, or why it made none
SUMMARY_FILE = "qualification-summary.json"
RELAY_EXIT_SECONDS = 30.0  # chosen: how long a closed run's relay is waited for to end by itself
MAX_ENVIRONMENT_NAME = 100  # chosen: the longest variable name the inputs may give the agent


class PacketReason(str, Enum):
    INPUTS_INVALID = "inputs_invalid"
    INPUTS_CHANGED = "inputs_changed"
    PACKET_INVALID = "packet_invalid"
    BRIEF_IDENTITY = "brief_identity"
    POLICY = "policy_mismatch"
    INTERPRETER = "interpreter_mismatch"
    ROUTE = "route_mismatch"
    ROOT = "root_invalid"
    PIN = "pin_mismatch"
    SOURCE = "source_mismatch"
    ACCOUNTING = "accounting"
    ALLOCATION = "allocation_unusable"
    OBJECTIVE = "objective_unsafe"
    ROUNDTRIP = "roundtrip_failed"
    RUN_STATE = "run_state"
    ATTEMPTED = "already_attempted"
    QUALIFICATION = "qualification_missing"
    COMPONENTS = "components_changed"


class PacketRefused(Exception):
    """A step that would not run as specified. ``detail`` holds fixed words and field names, never a value from the inputs."""

    def __init__(self, reason: PacketReason, detail: Sequence[str] = ()) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.detail = tuple(sorted(set(detail)))


# The inputs -------------------------------------------------------------------------------------------------------------------


def _environment(raw: object) -> dict[str, str]:
    if (type(raw) is not dict or any(type(key) is not str or containment.ENVIRONMENT_NAME.fullmatch(key) is None or
                                     len(key) > MAX_ENVIRONMENT_NAME or type(value) is not str
                                     for key, value in raw.items()) or set(raw) & set(RESERVED_ENVIRONMENT)):
        raise RecordIntegrityError("the agent environment names plain variables, and not PATH or CARGO_BUILD_JOBS")
    return dict(raw)


@dataclass(frozen=True)
class Inputs:
    """The supervisor's local inputs for one qualification run. Paths are absolute; the quotes are the owner's words and the
    supervisor's delegation context, kept whole; ``accepted_settlements_sha256`` is the supervisor's explicit acceptance of the
    settlements the envelope shows, never read from the ledger; ``required_allocation_usd`` is what the declared schedule needs.
    ``pane_tab`` names the terminal tab whose bottom-left pane runs the session."""

    repository: Path
    state_root: Path
    work_root: Path
    runs_root: Path
    launch_root: Path
    qualification_probe: Path
    brief: Path
    brief_identity: str
    evidence_note: Path
    run_name: str
    study_id: str
    envelope_id: str
    slot: int
    incumbent: str
    authority_quote: str
    approval_quote: str
    accepted_settlements_sha256: str | None
    required_allocation_usd: Decimal
    pinned_files: Mapping[str, control.PinnedFile]
    envelope_command: tuple[str, ...]
    interpreter: str
    claude_executable: Path
    claude_config_dir: Path
    cargo: Path
    codex: str
    codex_home: Path
    account_id: str
    window_minutes: int
    agent_environment: Mapping[str, str]
    protected_paths: tuple[Path, ...]
    pane_tab: str
    schema: str = SCHEMA
    record: str = INPUTS_RECORD

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or self.record != INPUTS_RECORD:
            raise RecordIntegrityError("unknown qualification inputs")
        for name in ("repository", "state_root", "work_root", "runs_root", "launch_root", "qualification_probe", "brief", "evidence_note",
                     "claude_executable", "claude_config_dir", "cargo", "codex_home"):
            if not getattr(self, name).is_absolute():
                raise RecordIntegrityError(f"{name}: expected an absolute path")
        if any(not path.is_absolute() for path in self.protected_paths) or not os.path.isabs(self.interpreter) or not os.path.isabs(self.codex):
            raise RecordIntegrityError("paths: expected absolute paths")
        hex_digest(self.brief_identity, "brief identity")
        if self.accepted_settlements_sha256 is not None:
            hex_digest(self.accepted_settlements_sha256, "accepted settlements digest")
        if (type(self.run_name) is not str or not control.SAFE_NAME.fullmatch(self.run_name) or type(self.pane_tab) is not str or
                not re.fullmatch(r"\d{1,9}", self.pane_tab)):
            raise RecordIntegrityError("run name or pane tab: expected a plain name")
        text(self.study_id, "study id", limit=100)
        text(self.envelope_id, "envelope id", limit=200)
        text(self.account_id, "account id", limit=200)
        integer(self.slot, "slot", minimum=1, maximum=STUDY_SLOTS)
        integer(self.window_minutes, "window minutes", minimum=1)
        text(self.authority_quote, "authority quote", limit=2000)
        text(self.approval_quote, "approval quote", limit=MAX_QUOTE_CHARACTERS)
        try:
            require_git_revision(self.incumbent)
        except RecordIntegrityError:
            raise RecordIntegrityError("incumbent: expected a full commit id") from None  # the refusal names the field that failed
        if self.required_allocation_usd <= 0:
            raise RecordIntegrityError("allocation: expected a positive amount")
        if (not self.envelope_command or any(type(part) is not str or not part for part in self.envelope_command) or
                not os.path.isabs(self.envelope_command[0])):
            raise RecordIntegrityError("envelope command: expected an argument vector that starts with an absolute path")

    @classmethod
    def from_dict(cls, raw: object) -> Inputs:
        return make(cls, raw, "qualification inputs", repository=Path, state_root=Path, work_root=Path, runs_root=Path, launch_root=Path,
                    qualification_probe=Path, brief=Path, evidence_note=Path, required_allocation_usd=control.amount, pinned_files=control.pins,
                    envelope_command=sequence(), claude_executable=Path, claude_config_dir=Path, cargo=Path, codex_home=Path,
                    agent_environment=_environment, protected_paths=sequence(Path))


def decode_inputs(data: bytes) -> Inputs:
    """The inputs of a file's bytes, or a refusal that names the trouble and never a value: a missing field by its name, an unknown
    one by a count (the name is the file's own), any other fault by the field that failed."""
    try:
        raw = decode_record_json(data)
        names = {item.name for item in fields(Inputs)}
        if type(raw) is dict and (set(raw) != names):
            raise PacketRefused(PacketReason.INPUTS_INVALID, [*(f"missing:{name}" for name in sorted(names - set(raw))),
                                                              *(["unknown_fields"] if set(raw) - names else [])])
        return Inputs.from_dict(raw)
    except (RecordIntegrityError, ValueError, TypeError, ArithmeticError) as error:
        raise PacketRefused(PacketReason.INPUTS_INVALID, [str(error).split(":")[0][:60]]) from None


# The packet -------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Packet:
    binding: control.Binding
    brief: control.Brief
    spec: research.ResearchSpec
    grant: research.ResearchGrant
    authority: control.StartAuthority
    request: control.AdmissionRequest
    allocation: Decimal
    controller_source_commit: str
    note_sha256: str


def route_identity(inputs: Inputs, codex_sha256: str) -> str:
    """Who the quota is read for: the pinned executable, the Codex home, the model and the effort. Neither the observation nor its
    percentages are part of it, and no configuration file is read for it."""
    return digest({"codex_sha256": codex_sha256, "codex_home": os.path.realpath(inputs.codex_home),
                   "model": RUN_MODEL, "effort": RUN_EFFORT})


def build_binding(inputs: Inputs, *, runtime: Callable[[Path], tuple[tuple[Path, ...], Path]] = containment.rust_agent_runtime) -> control.Binding:
    """The controller's binding: the approved policy and vocabulary from this checkout's own constants, the machine's paths from the
    inputs, the toolchain's read roots and the silent interpreter's, and an environment of the packet's making."""
    try:
        roots, tools = runtime(inputs.cargo)
    except SandboxRefused:
        raise PacketRefused(PacketReason.INPUTS_INVALID, ["cargo"]) from None
    roots = tuple(dict.fromkeys((*roots, Path(launch.AGENT_PYTHON_ROOT))))
    environment = {**inputs.agent_environment, "PATH": f"{tools}:/usr/bin:/bin", "CARGO_BUILD_JOBS": "1"}
    pins = dict(inputs.pinned_files)
    codex = control.file_digest(Path(inputs.codex))
    if codex == control.ABSENT or not os.access(inputs.codex, os.X_OK):
        raise PacketRefused(PacketReason.PIN, ["codex"])
    executable = control.PinnedFile(inputs.codex, codex)
    if pins.setdefault("codex", executable) != executable:
        raise PacketRefused(PacketReason.PIN, ["codex"])
    return control.Binding(
        repository=inputs.repository, state_root=inputs.state_root, work_root=inputs.work_root, runs_root=inputs.runs_root,
        study_id=inputs.study_id, envelope_id=inputs.envelope_id, policy_sha256=research.POLICY_SHA256, slots=STUDY_SLOTS,
        vocabulary_sha256=control.VOCABULARY_SHA256, minimum_remaining_usd=MINIMUM_REMAINING_USD, per_run_max_usd=PER_RUN_MAX_USD,
        accepted_settlements_sha256=inputs.accepted_settlements_sha256, pinned_files=pins,
        role=control.RoleBinding("run", RUN_MODEL, RUN_EFFORT), route_identity=route_identity(inputs, codex), account_id=inputs.account_id,
        window_minutes=inputs.window_minutes, codex_home=inputs.codex_home, codex=inputs.codex, runtime_roots=roots,
        protected_paths=inputs.protected_paths, qualification_probe=inputs.qualification_probe, agent_environment=environment,
        envelope_command=inputs.envelope_command, interpreter=inputs.interpreter)


def _corpus_objects(repository: Path, commit: str) -> dict[str, str]:
    """The Git object ids of the corpus directories at ``commit``: names of trees, never their contents."""
    return {path: control._git(repository, "rev-parse", "--verify", f"{commit}:{path}").decode().strip() for path in CORPUS_PATHS}


def build_config(inputs: Inputs, allocation: float) -> CampaignConfig:
    output = inputs.runs_root / inputs.run_name
    return CampaignConfig(
        research.TASKS, str(output / "pins"), str(inputs.repository), str(output), (), str(inputs.claude_executable), None, EVALUATION_MODEL,
        None, EVALUATION_THINKING, "reference", research.POLICY["repetitions"], SEED, TIMEOUT_SECONDS, MAX_TURNS, 0, ATTEMPT_USD, allocation,
        conditions=research.DEVELOPMENT_CONDITIONS, study_mode="development",
        producer_commits={role: inputs.incumbent for role in research.DEVELOPMENT_CONDITIONS})


def roundtrip(value: object, decode: Callable[[object], object], form: Callable[[object], object] = jsonable) -> None:
    """``value`` written as JSON and decoded strictly gives the same value and the same bytes."""
    shown = json.loads(canonical_json(form(value)))
    try:
        again = decode(shown)
    except (RecordIntegrityError, ValueError, TypeError, KeyError, AttributeError):
        raise PacketRefused(PacketReason.ROUNDTRIP, [type(value).__name__]) from None
    if again != value or canonical_json(form(again)) != canonical_json(form(value)):
        raise PacketRefused(PacketReason.ROUNDTRIP, [type(value).__name__])


def _authority(inputs: Inputs) -> control.StartAuthority:
    return control.StartAuthority("explicit", inputs.authority_quote, inputs.study_id, inputs.envelope_id, None)


def verify_packet(packet: Packet, inputs: Inputs, ledger: control.EnvelopeLedger, now: float) -> control.RunRecords:
    """Everything that can be checked before admission, each failure a fixed reason. These are the early form of checks admission makes
    again; they do not replace them. The records decode and re-encode to themselves, the policy is research's own and not a file's
    digest, the interpreter is the one running, the route, root and source are the ones the records name, and the ledger admits."""
    binding, request, brief = packet.binding, packet.request, packet.brief
    roundtrip(binding, control.Binding.from_dict)
    roundtrip(brief, control.Brief.from_dict)
    roundtrip(packet.authority, lambda raw: make(control.StartAuthority, raw, "authority"))
    roundtrip(packet.spec.config, CampaignConfig.from_dict, record_dict)
    roundtrip(packet.spec.preparation_consent, DevelopmentPreparationConsent.from_dict, record_dict)
    roundtrip(packet.spec, research.ResearchSpec.from_dict, record_dict)
    roundtrip(packet.grant, research.ResearchGrant.from_dict, record_dict)
    roundtrip(request, control.AdmissionRequest.from_dict)
    if binding.policy_sha256 != research.POLICY_SHA256 or request.policy_sha256 != binding.policy_sha256 or any(
            pin.sha256 == binding.policy_sha256 for pin in binding.pinned_files.values()):
        raise PacketRefused(PacketReason.POLICY)  # research's policy is not the digest of any file the binding pins
    if (not os.path.isfile(binding.interpreter) or not os.access(binding.interpreter, os.X_OK) or
            os.path.abspath(binding.interpreter) != os.path.abspath(sys.executable) or
            sha256_file(binding.interpreter) != sha256_file(sys.executable)):
        # The runtime identity hashes the interpreter that runs the controller, and a virtual environment's interpreter can hold the
        # same bytes as the bare one it links to, so the path is compared too: the pinned interpreter is the one running, not a twin.
        raise PacketRefused(PacketReason.INTERPRETER)
    try:
        records = control.BenchResearch().decode(request.spec, request.grant)
    except (RecordIntegrityError, KeyError, TypeError, ValueError, AttributeError):
        raise PacketRefused(PacketReason.ROUNDTRIP, ["spec_and_grant"]) from None
    if not (request.route == brief.route == records.route == ROUTE):
        raise PacketRefused(PacketReason.ROUTE)
    if records.output_root.parent != binding.runs_root or records.output_root.exists() or records.product_root != binding.repository:
        raise PacketRefused(PacketReason.ROOT)
    if records.baseline != request.incumbent or records.controller_source_commit != packet.controller_source_commit:
        raise PacketRefused(PacketReason.SOURCE, ["records"])
    if records.max_attempts != control.SCHEDULED_STARTS:
        raise PacketRefused(PacketReason.ALLOCATION, ["attempts"])
    where = control.agent_paths(control.work_directory(binding, request.identity))
    try:
        control.objective_for("0" * 64, records.research_id, request.slot, brief.identity, Path(where.brief_view), Path(where.export))
    except Refused:
        raise PacketRefused(PacketReason.OBJECTIVE) from None
    try:
        control.check_accounting(binding, ledger, records, Store(binding.state_root), now)
    except Refused as error:
        raise PacketRefused(PacketReason.ACCOUNTING, [error.reason.value, *error.detail]) from None
    return records


def _check_pins(pins: Mapping[str, control.PinnedFile]) -> None:
    for name, pin in pins.items():
        if control.file_digest(Path(pin.path)) != pin.sha256:
            raise PacketRefused(PacketReason.PIN, [name])


def build_packet(inputs: Inputs, *, ledger: control.EnvelopeLedger, now: float,
                 runtime: Callable[[Path], tuple[tuple[Path, ...], Path]] = containment.rust_agent_runtime) -> Packet:
    """Construct and verify every record the first admission needs, from the inputs and a ledger refreshed just now. Nothing is written."""
    try:
        brief = control.Brief.from_dict(load(inputs.brief))
    except (RecordIntegrityError, OSError, ValueError):
        raise PacketRefused(PacketReason.BRIEF_IDENTITY, ["unreadable"]) from None
    if brief.identity != inputs.brief_identity:
        raise PacketRefused(PacketReason.BRIEF_IDENTITY)
    _check_pins(inputs.pinned_files)
    try:
        note = launch.evidence_note(inputs.evidence_note.read_text())
    except (OSError, UnicodeError):
        raise PacketRefused(PacketReason.INPUTS_INVALID, ["evidence_note"]) from None
    binding = build_binding(inputs, runtime=runtime)
    head = control._git(inputs.repository, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    faults = control.source_faults(binding, inputs.incumbent, controller=head)
    if faults:
        raise PacketRefused(PacketReason.SOURCE, faults)
    if ledger.remaining_usd is None or ledger.next_run_max_usd is None:
        raise PacketRefused(PacketReason.ACCOUNTING, ["remaining"])
    allocation = min(binding.per_run_max_usd, ledger.remaining_usd)
    if allocation < inputs.required_allocation_usd or Decimal(str(float(allocation))) != allocation:
        raise PacketRefused(PacketReason.ALLOCATION, ["below_required" if allocation < inputs.required_allocation_usd else "not_representable"])
    config = build_config(inputs, float(allocation))
    consent = DevelopmentPreparationConsent(inputs.approval_quote, str(inputs.repository), inputs.incumbent,
                                            _corpus_objects(inputs.repository, inputs.incumbent), research.TASKS, (config.output_root,), True)
    spec = research.ResearchSpec.create(config, consent, inputs.repository, inputs.incumbent, inputs.cargo, controller_source_commit=head,
                                        route=ROUTE)
    if control.CHECKPOINT_CLOSE in binding.pinned_files:
        try:
            mark = control.checkpoint_for(binding, brief, spec, now)
            spec = replace(spec, checkpoint=mark)
        except (Refused, *UNAVAILABLE, ArithmeticError, AttributeError):
            raise PacketRefused(PacketReason.SOURCE, ["checkpoint"]) from None
    grant = research.ResearchGrant(spec.identity, inputs.approval_quote, research.POLICY["maximum_iterations"], control.SCHEDULED_STARTS,
                                   float(allocation))
    authority = _authority(inputs)
    request = control.AdmissionRequest(
        inputs.study_id, inputs.slot, brief.route, brief.identity, binding.policy_sha256, authority, inputs.incumbent, binding.role,
        json.loads(canonical_json(record_dict(spec))), json.loads(canonical_json(record_dict(grant))))
    packet = Packet(binding, brief, spec, grant, authority, request, allocation, head, bytes_digest(note))
    verify_packet(packet, inputs, ledger, now)
    return packet


def packet_record(packet: Packet, inputs_sha256: str, binding_file: bytes, request_file: bytes) -> dict[str, object]:
    """The packet's own record: digests and identities that stay the same while nothing it binds changes, so a repeat of the command
    writes the same bytes. It holds no quote and no machine path. ``components`` are the digests of the programs that carry out the
    run (``control.COMPONENTS``): a changed one is a different packet."""
    return {"schema": SCHEMA, "record": PACKET_RECORD, "inputs_sha256": inputs_sha256,
            "components": control.component_digests(), "nomination_rule": SEGMENT_RULE if packet.spec.checkpoint else NOMINATION_RULE,
            "binding_sha256": bytes_digest(binding_file),
            "request_file_sha256": bytes_digest(request_file), "request_sha256": packet.request.identity,
            "brief_identity": packet.brief.identity, "evidence_note_sha256": packet.note_sha256, "research_id": packet.spec.identity,
            "grant_id": packet.grant.identity, "incumbent": packet.request.incumbent,
            "controller_source_commit": packet.controller_source_commit, "policy_sha256": packet.binding.policy_sha256,
            "vocabulary_sha256": packet.binding.vocabulary_sha256, "route_identity": packet.binding.route_identity,
            "allocation_usd": str(packet.allocation), "max_attempts": packet.grant.max_attempts,
            "authority_kind": packet.authority.kind, "authority_sha256": packet.authority.identity}


def write_packet(packet: Packet, inputs: Inputs, inputs_sha256: str) -> dict[str, object]:
    """Write the binding, the request and the packet record once under the launch root, and create the qualification probe file if it
    is missing. A packet that already exists with other bytes is a refusal: a new attempt takes a new run name."""
    root = inputs.launch_root
    private_directory(root)
    binding_file, request_file = json_bytes(packet.binding), json_bytes(packet.request)
    record = packet_record(packet, inputs_sha256, binding_file, request_file)
    missing = [name for name, value in record["components"].items() if value == control.ABSENT]
    if missing:
        raise PacketRefused(PacketReason.COMPONENTS, missing)
    try:
        if not inputs.qualification_probe.exists():
            write_once(inputs.qualification_probe, b"probe\n")
        write_once(root / "binding.json", binding_file)
        write_once(root / "request.json", request_file)
        write_once(root / "packet.json", json_bytes(record))
    except (RecordIntegrityError, OSError):
        raise PacketRefused(PacketReason.PACKET_INVALID, ["exists_with_other_bytes"]) from None
    return record


# Loading what a later command runs against ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Context:
    """The inputs and the packet written for them, checked against each other: the inputs file is byte for byte the one the packet
    froze, and the binding and request files are the ones it names."""

    inputs: Inputs
    packet: Mapping[str, object]
    binding: control.Binding
    request: control.AdmissionRequest
    brief: control.Brief

    @property
    def binding_path(self) -> Path:
        return self.inputs.launch_root / "binding.json"

    @property
    def request_path(self) -> Path:
        return self.inputs.launch_root / "request.json"

    @property
    def work(self) -> Path:
        return control.work_directory(self.binding, self.request.identity)


def load_context(inputs_path: Path) -> Context:
    try:
        data = Path(inputs_path).read_bytes()
    except OSError:
        raise PacketRefused(PacketReason.INPUTS_INVALID, ["unreadable"]) from None
    inputs = decode_inputs(data)
    try:
        packet = load(inputs.launch_root / "packet.json")
        if type(packet) is not dict or packet.get("record") != PACKET_RECORD:
            raise RecordIntegrityError("packet")
        binding_file, request_file = ((inputs.launch_root / name).read_bytes() for name in ("binding.json", "request.json"))
    except (RecordIntegrityError, OSError, ValueError):
        raise PacketRefused(PacketReason.PACKET_INVALID, ["missing"]) from None
    if packet.get("inputs_sha256") != bytes_digest(data):
        raise PacketRefused(PacketReason.INPUTS_CHANGED)
    if packet.get("binding_sha256") != bytes_digest(binding_file) or packet.get("request_file_sha256") != bytes_digest(request_file):
        raise PacketRefused(PacketReason.PACKET_INVALID, ["altered"])
    try:
        binding = control.load_binding(inputs.launch_root / "binding.json")
        request = control.AdmissionRequest.from_dict(load(inputs.launch_root / "request.json"))
        brief = control.Brief.from_dict(load(inputs.brief))
    except (RecordIntegrityError, OSError, ValueError):
        raise PacketRefused(PacketReason.PACKET_INVALID, ["undecodable"]) from None
    if request.identity != packet.get("request_sha256") or brief.identity != request.brief_sha256 or brief.identity != packet.get("brief_identity"):
        raise PacketRefused(PacketReason.PACKET_INVALID, ["identity"])
    changed = components_changed(packet.get("components"))
    if changed:
        raise PacketRefused(PacketReason.COMPONENTS, changed)
    return Context(inputs, packet, binding, request, brief)


def components_changed(named: object) -> list[str]:
    """The launch components whose bytes are not the ones ``named`` (a packet's record of them) holds: a changed file, a missing
    one, and a component the record does not name all count."""
    current = control.component_digests()
    if type(named) is not dict:
        return sorted(current)
    return sorted(name for name in {*current, *named} if current.get(name) != named.get(name) or current.get(name) == control.ABSENT)


# Admission ----------------------------------------------------------------------------------------------------------------------


@contextmanager
def explicit_environment(inputs: Inputs) -> Iterator[None]:
    """The evaluation route's account selector, set from the inputs for the length of a controller command and put back after, so that
    ``control.child_environment`` forwards this value and never one the shell happened to hold."""
    name = "CLAUDE_CONFIG_DIR"
    held = os.environ.get(name)
    os.environ[name] = str(inputs.claude_config_dir)
    try:
        yield
    finally:
        if held is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = held


def approved_environment(inputs: Inputs, source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The whole environment of a process the supervisor starts for the run: the controller's allowlisted names, with the selector from
    the inputs and not from ``source``."""
    return control.child_environment({**(os.environ if source is None else source), "CLAUDE_CONFIG_DIR": str(inputs.claude_config_dir)})


def default_ports(binding: control.Binding) -> control.Ports:
    """The ports of the launch: the controller's own, with the passive quota reader for this binding's executable and Codex home. The
    reader starts that executable under the account's existing login, which the launch is authorized to do and nothing else is."""
    return control.default_ports(binding, quota=PassiveQuotaReader.for_binding(binding))


@runtime_checkable
class ReadReporting(Protocol):
    """A quota source that can say why its latest read saw nothing: a fixed outcome and the numeric code of a rejection, never what
    the child wrote. A source without it says nothing more."""

    def read_report(self) -> Mapping[str, object] | None: ...


def admit_command(context: Context, *, ports_factory: Callable[[control.Binding], control.Ports] = default_ports,
                  err: Callable[[str], None] = lambda line: print(line, file=sys.stderr)) -> int:
    """Run the controller's admission for the packet, with the quota reader injected. What the reader saw, when it saw nothing, is also
    shown on the error stream (a fixed outcome and a numeric code), because a refusal keeps only a digest of its evidence."""
    held: list[control.Ports] = []

    def factory(binding: control.Binding) -> control.Ports:
        held.append(ports_factory(binding))
        return held[-1]

    with explicit_environment(context.inputs):
        status = control.main(["admit", "--binding", str(context.binding_path), "--request", str(context.request_path), "--brief",
                               str(context.inputs.brief)], ports_factory=factory)
    for ports in held:
        report = ports.quota.read_report() if isinstance(ports.quota, ReadReporting) else None
        if report is not None:
            err(canonical_json({"quota_read": report}))
    return status


def probe_command(context: Context, *, qualify: Callable[..., dict[str, bool]] = containment.qualify_run_agent_config) -> dict[str, bool]:
    """The sandbox probes of the admitted run, made again against the bound Codex home with the override vector the session will use.
    Admission has made the same probes before it claimed the slot, and ``start`` needs only that; this repeats them, for example right
    before a start. It starts no model session, and raises when any probe fails."""
    admitted = admitted_run(context, require=Outcome.AWAITING_GOAL)
    plan = launch.load_plan(context.work)
    where = admitted.agent
    return qualify(Path(where.config).read_text(), export=Path(where.export), scratch=Path(where.scratch),
                   protected_probe=context.binding.qualification_probe, codex=context.binding.codex, home=context.binding.codex_home,
                   overrides=plan.assignments)


# The admitted run --------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AdmittedRun:
    run: Run
    objective: str
    agent: control.AgentPaths
    state: Outcome | None


def admitted_run(context: Context, *, require: Outcome | None = None) -> AdmittedRun:
    """The run the packet's request was admitted as, read from the durable records: its objective and the agent's paths are what
    admission printed. With ``require``, a run whose latest outcome is another is refused."""
    store = Store(context.binding.state_root)
    claim = store.claim_for_request(context.request.identity)
    if claim is None:
        raise PacketRefused(PacketReason.RUN_STATE, ["not_admitted"])
    run = store.run(claim)
    latest = run.current()
    if not run.exists("objective.txt"):
        raise PacketRefused(PacketReason.RUN_STATE, ["no_objective"])
    admitted = AdmittedRun(run, (run.dir / "objective.txt").read_text(), control.agent_paths(context.work), latest.outcome if latest else None)
    if require is not None and admitted.state is not require:
        raise PacketRefused(PacketReason.RUN_STATE, [admitted.state.value if admitted.state else "none"])
    if require in OPEN_OUTCOMES:
        if run.stop_requested():
            raise PacketRefused(PacketReason.RUN_STATE, ["stopped"])
        try:
            control.verify_run(run)
            objective = control.verified_objective(run, admitted.agent)
        except (Refused, OSError, RecordIntegrityError):
            raise PacketRefused(PacketReason.PACKET_INVALID, ["admission"]) from None
        if objective != admitted.objective:
            raise PacketRefused(PacketReason.PACKET_INVALID, ["objective"])
    return admitted


# The start ---------------------------------------------------------------------------------------------------------------------


def _numbered(root: Path, template: str) -> list[Path]:
    """The records under ``root`` named by ``template`` (one of the ``{:04d}`` names above), in order."""
    return sorted(root.glob(template.replace("{:04d}", "[0-9]" * 4)))


def launch_attempts(root: Path) -> list[Path]:
    return _numbered(root, LAUNCH_ATTEMPT)


def relay_attempts(root: Path) -> list[Path]:
    return _numbered(root, RELAY_ATTEMPT)


def relay_children(root: Path) -> list[Path]:
    return _numbered(root, RELAY_CHILD)


def relay_child_of(attempt: Path) -> Path:
    """The record of the process that the relay start recorded in ``attempt`` made."""
    return attempt.with_name(RELAY_CHILD.format(int(attempt.stem.rsplit("-", 1)[1])))


def _beside(attempt: Path, suffix: str) -> Path:
    return attempt.with_name(attempt.name.replace(".json", suffix))


def attempt_typed(attempt: Path) -> bool | None:
    """Whether a launch attempt typed into the pane: False only when it is known to have typed nothing, True when it typed or
    crossed the boundary before its first send, and None when its outcome is not known (it left neither). Anything but False keeps
    the pane out of another send."""
    if _beside(attempt, ".typing.json").exists():
        return True
    result = _beside(attempt, ".result.json")
    if not result.is_file():
        return None
    typed = load(result).get("typed")
    return typed if type(typed) is bool else None


def typed_attempt(root: Path) -> dict[str, object] | None:
    """The latest launch attempt that typed into the pane, or whose outcome is not known, with its intent record, or None. An attempt
    of unknown outcome is returned too: a session may be running because of it."""
    for attempt in reversed(launch_attempts(root)):
        if attempt_typed(attempt) is not False:
            return load(attempt)
    return None


class _TypingBoundary:
    """After saving the marker, count the attempt as possibly typed even if cancellation prevents the first send."""

    def __init__(self, terminal: launch.Terminal, marker: Path, record: bytes, run: Run) -> None:
        self._terminal, self._marker, self._record = terminal, marker, record
        self._run = run
        self.crossed = False

    def __getattr__(self, name: str):
        return getattr(self._terminal, name)

    def _check_waiting(self) -> None:
        current = self._run.current()
        if current is None or current.outcome is not Outcome.AWAITING_GOAL or self._run.stop_requested():
            raise PacketRefused(PacketReason.RUN_STATE, ["launch_cancelled"])

    def send_line(self, pane, text):
        if not self.crossed:
            self._check_waiting()
            write_once(self._marker, self._record)
            self.crossed = True
        self._check_waiting()
        return self._terminal.send_line(pane, text)


def start_command(context: Context, terminal: launch.Terminal, expect: ProcessIdentity, *, clock: Callable[[], float] = time.time,
                  relaunch: Callable[..., launch.Relaunched] = launch.relaunch) -> dict[str, object]:
    """Replace the verified idle session in the left-bottom pane with the run session. The run must be admitted and waiting for its
    Goal, and admission must have qualified the sandbox against the bound home with this launch's override vector. The evidence note
    is placed beside the brief first, and its digest must be the one the packet froze; the launch script is written; every attempt is
    recorded before anything is typed, the boundary before the first send is saved before that send, and a new attempt is allowed only
    when each earlier one is known to have typed nothing."""
    admitted = admitted_run(context, require=Outcome.AWAITING_GOAL)
    _check_pins(context.binding.pinned_files)
    if not os.access(context.binding.codex, os.X_OK):
        raise PacketRefused(PacketReason.PIN, ["codex"])
    root = context.inputs.launch_root
    for earlier in launch_attempts(root):
        if attempt_typed(earlier) is not False:
            raise PacketRefused(PacketReason.ATTEMPTED, [earlier.name])
    plan = launch.load_plan(context.work)
    try:
        frozen = control.admission_evidence(Store(context.binding.state_root), admitted.run.claim)
    except (OSError, ValueError):
        raise PacketRefused(PacketReason.PACKET_INVALID, ["evidence"]) from None
    if digest(frozen) != admitted.run.claim.evidence_sha256:  # the evidence is the record the claim names
        raise PacketRefused(PacketReason.PACKET_INVALID, ["evidence"])
    if frozen.get("launch_sha256") != plan.digest:  # the plan on disk is the one admission froze
        raise PacketRefused(PacketReason.PACKET_INVALID, ["plan"])
    if not bound_home_qualified(frozen):  # the probe admission ran against this home and this override vector passed
        raise PacketRefused(PacketReason.QUALIFICATION, ["bound_home"])
    body = context.inputs.evidence_note.read_text()
    if bytes_digest(launch.evidence_note(body)) != context.packet["evidence_note_sha256"]:  # the note the packet froze, before it is placed
        raise PacketRefused(PacketReason.PACKET_INVALID, ["evidence_note"])
    note_path, note_sha256 = launch.write_evidence_note(Path(admitted.agent.brief_view).parent, body)
    checkpoint = context.request.spec.get("checkpoint")
    files = ()
    if checkpoint is not None:
        files = tuple(control._diff_facts(context.binding.repository, context.request.incumbent, checkpoint["candidate"])[1])
        if not files or not set(files) <= set(context.brief.allowed_files):
            raise PacketRefused(PacketReason.SOURCE, ["checkpoint_files"])
    prompt = launch.start_message(run_id=admitted.run.id, objective=admitted.objective, brief_view=admitted.agent.brief_view, note=str(note_path),
                                  note_sha256=note_sha256, export=admitted.agent.export, scratch=admitted.agent.scratch,
                                  client=admitted.agent.client, frozen_files=files)
    script = launch.write_launch_script(context.work, plan, prompt, stop_paths=(admitted.run.latch, admitted.run.request_latch),
                                        pins=sorted((pin.path, pin.sha256) for pin in context.binding.pinned_files.values()))
    script_sha256 = sha256_file(script)
    launched_at = clock()
    number = len(launch_attempts(root)) + 1
    attempt = root / LAUNCH_ATTEMPT.format(number)
    write_once(attempt, json_bytes({
        "run_id": admitted.run.id, "attempt": number, "launched_at": launched_at, "tab": context.inputs.pane_tab, "expect": expect,
        "script_sha256": script_sha256, "prompt_sha256": sha256_text(prompt), "note_sha256": note_sha256, "plan_sha256": plan.digest}))
    boundary = _TypingBoundary(terminal, _beside(attempt, ".typing.json"),
                               json_bytes({"run_id": admitted.run.id, "attempt": number}), admitted.run)
    try:
        sent = relaunch(boundary, tab_id=context.inputs.pane_tab, expect=expect, script=script)
    except BaseException as error:
        failure = ({"reason": error.reason_code, "detail": list(error.detail)} if isinstance(error, launch.LaunchRefused)
                   else {"reason": type(error).__name__, "detail": []})
        write_once(_beside(attempt, ".result.json"), json_bytes({"typed": boundary.crossed, **failure}))
        raise
    write_once(_beside(attempt, ".result.json"), json_bytes({"typed": True, "pane_id": sent.pane_id, "tty": sent.tty}))
    return {"run_id": admitted.run.id, "attempt": number, "pane_id": sent.pane_id, "tty": sent.tty, "previous": sent.previous,
            "launched_at": launched_at, "script_sha256": script_sha256, "note_sha256": note_sha256}


# The session and its relay -----------------------------------------------------------------------------------------------------


def relay_live(identity: ProcessIdentity) -> bool:
    """Whether a relay is still that exact process. Its PID, when another user's process now holds it, is asked of the holder."""
    return is_live(identity, process_state, process_holder)


def relay_alive(recorded: Mapping[str, object]) -> bool:
    """Whether the relay a child record names is still that exact process. A record of a start that failed names none."""
    identity = recorded.get("identity")
    return identity is not None and relay_live(make(ProcessIdentity, identity, "identity"))


def attach_command(context: Context, *, wait_seconds: float = 180.0, poll_seconds: float = 2.0, clock: Callable[[], float] = time.time,
                   sleep: Callable[[float], None] = time.sleep, find: Callable[..., launch.Session] = launch.find_session,
                   starter: Callable[..., launch.RelayChild] = launch.start_relay) -> dict[str, object]:
    """Find the thread and rollout of the launched session, then start the run's relay for them as a background child recorded by its
    process identity. A relay serves one run once and stops the run when it finds an earlier one's journal, so it is started at most
    once for a run: only when none ever bound, and every try is recorded before the child is made."""
    for name, seconds in (("wait", wait_seconds), ("poll", poll_seconds)):
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:  # an allowance that never ends is no allowance
            raise PacketRefused(PacketReason.INPUTS_INVALID, [name])
    admitted = admitted_run(context)
    root = context.inputs.launch_root
    typed = typed_attempt(root)
    if typed is None:
        raise PacketRefused(PacketReason.RUN_STATE, ["not_started"])
    began = typed["launched_at"]
    if admitted.state not in OPEN_OUTCOMES or admitted.run.stop_requested() or (admitted.run.dir / "relay" / relay.BOUND_FILE).exists():
        raise PacketRefused(PacketReason.RUN_STATE, ["relay_not_startable"])
    for earlier in relay_attempts(root):
        recorded = relay_child_of(earlier)
        if not recorded.is_file() or relay_alive(load(recorded)):
            raise PacketRefused(PacketReason.ATTEMPTED, [earlier.name])
    markers = (admitted.objective, launch.session_marker(admitted.run.id))
    deadline = clock() + wait_seconds
    while True:
        try:
            session = find(codex_home=context.binding.codex_home, export=Path(admitted.agent.export), markers=markers, launched_at=began, now=clock())
            break
        except launch.LaunchRefused as error:
            if error.reason is not launch.LaunchReason.SESSION_NOT_FOUND or clock() > deadline:
                raise
            sleep(poll_seconds)
    write_once(root / "session.json", json_bytes({"run_id": admitted.run.id, "thread_id": session.thread_id, "rollout": str(session.rollout),
                                                  "created_at": session.created_at, "cli_version": session.cli_version}))
    argv = launch.relay_argv(python=context.binding.interpreter, script=Path(__file__).resolve().with_name("relay.py"), binding=context.binding_path,
                             run_id=admitted.run.id, thread_id=session.thread_id, trace=session.rollout)
    number = len(relay_attempts(root)) + 1
    write_once(root / RELAY_ATTEMPT.format(number), json_bytes({"run_id": admitted.run.id, "attempt": number, "argv": argv, "thread_id": session.thread_id}))
    recorded = root / RELAY_CHILD.format(number)
    try:
        current = admitted.run.current()
        if current is None or current.outcome not in OPEN_OUTCOMES or admitted.run.stop_requested():
            raise PacketRefused(PacketReason.RUN_STATE, ["relay_not_startable"])
        child = starter(argv, environment=approved_environment(context.inputs), log=root / f"relay-{number:04d}.log",
                        bound=Path(admitted.agent.replies) / relay.BOUND_FILE)
    except (launch.LaunchRefused, PacketRefused) as error:
        reason = error.reason_code if isinstance(error, launch.LaunchRefused) else error.reason.value
        write_once(recorded, json_bytes({"identity": None, "failed": reason, "detail": list(error.detail)}))
        raise
    write_once(recorded, json_bytes({"identity": child.identity, "log": child.log}))
    return {"run_id": admitted.run.id, "thread_id": session.thread_id, "rollout": str(session.rollout), "relay": child.identity}


# The close ---------------------------------------------------------------------------------------------------------------------


def close_command(context: Context, run_id: str, *, ports_factory: Callable[[control.Binding], control.Ports] = control.default_ports,
                  wait_seconds: float = RELAY_EXIT_SECONDS, clock: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> tuple[int, dict[str, object]]:
    """Report any surviving relay by identity. It exits after stop or closure once its work and replies are clear."""
    admitted = admitted_run(context)
    if admitted.run.id != run_id:
        raise PacketRefused(PacketReason.RUN_STATE, ["another_run"])
    with explicit_environment(context.inputs):
        status = control.main(["close", "--binding", str(context.binding_path), "--run", run_id], ports_factory=ports_factory)
    identities = [make(ProcessIdentity, recorded["identity"], "identity") for recorded in
                  map(load, relay_children(context.inputs.launch_root)) if recorded["identity"] is not None]
    deadline = clock() + wait_seconds
    while status == 0 and any(relay_live(identity) for identity in identities) and clock() < deadline:
        sleep(0.5)
    return status, {"relay_alive": [identity for identity in identities if relay_live(identity)]}


# The summary --------------------------------------------------------------------------------------------------------------------

AUTHORIZES = {"next_run": False, "settlement": False, "adoption": False, "promotion": False}
NEXT_RUN = "a new explicit start authority, a fresh packet and a fresh admission"


def _figures(report: Mapping[str, object] | None, last: Mapping[str, object] | None) -> tuple[Mapping[str, object], str | None]:
    """The record the attempts and the charge are read from, and where it came from: the replayed report when one could be replayed,
    otherwise the controller's last advance result, and for a run that never advanced no record (``None``) and zero attempts."""
    if report is not None:
        return report, "report"
    if last is not None:
        return last, "last_advance_result"
    return {"started_attempts": 0, "completed_attempts": 0}, None


def _checkpoint_progress(spec: Mapping[str, object], figures: Mapping[str, object]) -> dict[str, object] | None:
    """An advance stores cumulative figures. Recover the current segment even if final replay failed."""
    if "checkpoint" not in spec or not figures.get("started_attempts"):
        return None
    mark = research.ResearchSpec.from_dict(spec).checkpoint
    progress = mark.progress(figures["started_attempts"], Decimal(figures["spent_api_equivalent_usd"]))
    if figures.get("checkpoint", progress) != progress:
        raise RecordIntegrityError("checkpoint disagrees with the latest trial counts")
    return progress


def _attempts_of(run: Run, figures: Mapping[str, object], source: str | None) -> dict[str, object]:
    """The attempts started and completed that ``figures`` state. A step that began and left no result is an uncertain count, said as
    such and never rounded away."""
    begun, ended = control.advance_steps(run)
    return {"started": figures.get("started_attempts"), "completed": figures.get("completed_attempts"), "source": source or "no_advance",
            "advance_steps": len(ended), "uncertain_steps": sorted(begun - ended)}


def manager_usage(run: Run, session: Mapping[str, object] | None, binding: control.Binding, chain, rollout_paths: Sequence[Path]) -> dict[str, object] | None:
    """The run session's tokens by controller-stamped phase, from ``usage.collect_usage``. The session binding is the one the controller
    saved at preflight, or, for a run that never got there, the launcher's own record of the thread. None without either."""
    session_binding = control.session_binding_of(run)
    if session_binding is None:
        if session is None:
            return None
        session_binding = usage.SessionBinding(run.id, binding.role.role, binding.role.model, binding.role.effort, str(session["thread_id"]),
                                               run.claim.brief_sha256)
    totals = usage.collect_usage(rollout_paths, [session_binding], phase_intervals(run, chain))
    return totals.bindings[0].projection() | {"unbound_rollouts": totals.unbound_rollouts}


def bound_home_qualified(evidence: Mapping[str, object]) -> bool:
    """Whether admission's evidence shows the sandbox probe passing against the bound home with this launch's override vector."""
    qualified, launched = evidence.get("qualification"), evidence.get("launch_sha256")
    return (type(qualified) is dict and qualified.get("scope") == "bound_home" and qualified.get("passed") is True and
            launched is not None and qualified.get("launch_sha256") == launched)


def session_qualification(run: Run) -> Mapping[str, object] | None:
    """The receipt the relay saved once the agent's real session was qualified (every planned operation as it must be, and the delayed
    answer shown in the rollout through ``exec``), or None when the run has none."""
    path = run.dir / "relay" / relay.QUALIFIED_FILE
    try:
        saved = load(path) if path.is_file() else None
    except (RecordIntegrityError, OSError, ValueError):
        return None
    receipt = saved.get("receipt") if type(saved) is dict else None
    checks = receipt.get("checks") if type(receipt) is dict else None
    ready = type(checks) is dict and set(checks) == set(relay.PROBES) and set(checks.values()) == {"ok"}
    return receipt if ready else None


def write_summary(context: Context, run_id: str, *, ports: control.Ports, rollouts: Sequence[Path] | None = None) -> dict[str, object]:
    """Write the qualification summary once beside ``close.json``. It reads the closed run's records, the ledger refreshed now, the
    replayed report where one can be replayed and the session's rollout; it changes none of them. It states facts and asks for
    nothing it cannot name: an unknown charge stays unknown, and every authority in it is false."""
    binding = context.binding
    admitted = admitted_run(context, require=Outcome.CLOSED)
    run = admitted.run
    if run.id != run_id or not run.exists("close.json"):
        raise PacketRefused(PacketReason.RUN_STATE, ["not_closed"])
    if run.exists(SUMMARY_FILE):
        raise PacketRefused(PacketReason.ATTEMPTED, ["summary_exists"])
    chain = control.verify_run(run)
    closing = control.CloseRecord.from_dict(run.load("close.json"))
    store = Store(binding.state_root)
    evidence = control.admission_evidence(store, run.claim)
    session_file = context.inputs.launch_root / "session.json"
    session = load(session_file) if session_file.is_file() else None
    ledger = ports.envelope()
    try:
        report = ports.research.report(control.records_of(run, ports))
    except (*UNAVAILABLE, Refused):
        report = None
    figures, source = _figures(report, control.last_advance(run))
    attempts = _attempts_of(run, figures, source)
    spent = figures.get("spent_api_equivalent_usd")
    checkpoint = _checkpoint_progress(context.request.spec, figures)
    if checkpoint:
        spent = checkpoint["new_spent_usd"]
    basis = source or "none"
    assessment = (report or {}).get("assessment")
    paths = list(rollouts) if rollouts is not None else ([Path(session["rollout"])] if session else [])
    tokens = manager_usage(run, session, binding, chain, paths)
    completed = attempts["completed"] if type(attempts["completed"]) is int else 0
    if checkpoint:
        completed -= checkpoint["count"]
        if completed < 0:
            raise RecordIntegrityError("checkpoint exceeds completed trial count")
    per_trial = None
    if tokens is not None and completed > 0:
        floor = tokens["tokens"]["at_least"]["total_tokens"]
        per_trial = {"total_tokens": round(floor / completed, 1), "exact": bool(tokens["complete"])}
    stopped = closing.terminal == "stopped"
    qualified_session = session_qualification(run)
    # Each obligation on its own, derived from the canonical close and the receipts and never contradicting them: a label the close
    # withheld, or a proof it lacks, is not made up for here.
    requirements = {
        "scientific_label_nominated": closing.scientific.label == "nominated",
        "continuation_proof_verified": closing.continuation.native_proof_sha256 is not None,
        "every_scheduled_attempt_completed": attempts["started"] == attempts["completed"] == control.SCHEDULED_STARTS,
        "sandbox_probe_of_bound_home_passed": bound_home_qualified(evidence),
        "session_qualified_before_any_trial": qualified_session is not None}
    if control.CHECKPOINT_CLOSE in binding.pinned_files:
        requirements["uninterrupted_comparison"] = False
    held = ledger.state != "accounted" or bool(ledger.faults) or ledger.unresolved_reservation_usd != 0 or run.claim.research_id not in ledger.research_ids
    summary = {
        "schema": SCHEMA, "record": "qualification_summary", "authorizes": dict(AUTHORIZES), "next_run": NEXT_RUN,
        "canonical_record": "close.json", "launch": {
            "run_id": run.id, "request_sha256": run.claim.request_sha256, "research_id": run.claim.research_id, "grant_id": run.claim.grant_id,
            "slot": run.claim.slot, "brief_sha256": run.claim.brief_sha256, "incumbent": run.claim.incumbent, "policy_sha256": run.claim.policy_sha256,
            "controller_source_commit": context.packet["controller_source_commit"], "evidence_sha256": run.claim.evidence_sha256,
            "launch_sha256": evidence.get("launch_sha256"), "effective_sha256": evidence.get("effective_sha256"),
            "relay_client_sha256": evidence.get("relay_client_sha256"), "inventory_sha256": evidence.get("inventory_sha256")},
        "host": {"codex_version": session["cli_version"] if session else None, "codex_sha256": sha256_file(binding.codex), "model": binding.role.model,
                 "effort": binding.role.effort, "run_route": binding.route_identity, "evaluation_route": run.claim.route,
                 "quota": evidence.get("quota_decision")},
        "preflight": {"passed": control.preflighted(run), "thread_id": session["thread_id"] if session else None,
                      "continuation_proof_sha256": closing.continuation.native_proof_sha256},
        "outcome": {"terminal": closing.terminal, "invalid": stopped, "reason": closing.operational.reason,
                    "scientific": jsonable(closing.scientific), "review_hold": closing.review_hold,
                    "nomination_rule": SEGMENT_RULE if control.CHECKPOINT_CLOSE in binding.pinned_files else NOMINATION_RULE,
                    # a review hold withholds the label at close, so a held run is never a nominee here
                    "nomination_eligible": not stopped and all(requirements.values())},
        "nomination_requirements": requirements,
        "qualification": {"session_receipt_sha256": digest(qualified_session) if qualified_session is not None else None},
        "attempts": attempts,
        "spend": {"raw_charged_usd": spent, "basis": basis, "capped_metric": assessment.get("cost_report") if type(assessment) is dict else None,
                  "envelope_remaining_usd": str(ledger.remaining_usd) if ledger.remaining_usd is not None else None,
                  "ledger_sha256": ledger.ledger_sha256, "usage_known": closing.accounting.usage_known},
        "ownership": {"ownership": closing.operational.ownership, "owned_survivors": closing.owned_survivors},
        "config_drift": closing.inventory,
        "manager_tokens": {"usage": tokens, "per_completed_trial": per_trial},
        "settlement_request": {"needed": stopped and held, "faults": list(ledger.faults), "ledger_state": ledger.state,
                               "unresolved_reservation_usd": str(ledger.unresolved_reservation_usd), "run_in_ledger": run.claim.research_id in ledger.research_ids,
                               "amount": None, "note": "an unknown charge stays unknown until the owner approves a settlement"}}
    if control.CHECKPOINT_CLOSE in binding.pinned_files:
        summary["recovery"] = {"uninterrupted": False, "proof_scope": "current segment only",
                               "checkpoint": checkpoint, "combined_spent_usd": figures.get("spent_api_equivalent_usd")}
    write_once(run.dir / SUMMARY_FILE, json_bytes(summary))
    return summary


# The command line ----------------------------------------------------------------------------------------------------------------


def _expect(text_: str) -> ProcessIdentity:
    try:
        pid, seconds, microseconds = (int(part) for part in text_.split(":"))
        return ProcessIdentity(pid, seconds, microseconds)
    except (ValueError, ContainmentError):
        raise argparse.ArgumentTypeError("expected PID:SECONDS:MICROSECONDS") from None


def _seconds(text_: str) -> float:
    try:
        seconds = float(text_)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a number of seconds") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a finite number of seconds above zero")
    return seconds


def main(argv: Sequence[str] | None = None, *, terminal_factory: Callable[[], launch.Terminal] = launch.WezTermTerminal,
         ports_factory: Callable[[control.Binding], control.Ports] | None = None, clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep, relaunch: Callable[..., launch.Relaunched] = launch.relaunch) -> int:
    parser = argparse.ArgumentParser(description="One qualification run: packet, admission, session start, relay, close and summary.")
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("packet", "admit", "probe", "pane", "start", "attach", "close", "summary"):
        command = commands.add_parser(name)
        command.add_argument("--inputs", type=Path, required=True)
        if name == "start":
            command.add_argument("--expect", type=_expect, required=True, help="the idle session's PID:SECONDS:MICROSECONDS, as `pane` shows it")
        if name == "attach":
            command.add_argument("--wait", type=_seconds, default=180.0)
        if name in ("close", "summary"):
            command.add_argument("--run", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "packet":
            control.print_json(packet_command(args.inputs, clock=clock))
            return 0
        context = load_context(args.inputs)
        if args.action == "admit":
            return admit_command(context, ports_factory=ports_factory or default_ports)
        if args.action == "probe":
            observed = probe_command(context)
            control.print_json(observed)
            return 0 if observed and all(observed.values()) else 1
        if args.action == "pane":
            control.print_json(launch.describe_pane(terminal_factory(), context.inputs.pane_tab))
            return 0
        if args.action == "start":
            control.print_json(start_command(context, terminal_factory(), args.expect, clock=clock, relaunch=relaunch))
            return 0
        if args.action == "attach":
            control.print_json(attach_command(context, wait_seconds=args.wait, clock=clock, sleep=sleep))
            return 0
        ports = (ports_factory or control.default_ports)(context.binding)
        if args.action == "close":
            status, shown = close_command(context, args.run, ports_factory=lambda binding: ports)
            control.print_json(shown)
            return status
        with explicit_environment(context.inputs):
            control.print_json(write_summary(context, args.run, ports=ports))
        return 0
    except (PacketRefused, Refused) as error:
        control.print_json({"refused": error.reason.value, "detail": list(error.detail)})
        return 1
    except launch.LaunchRefused as error:
        control.print_json({"refused": error.reason_code, "detail": list(error.detail)})
        return 1
    except SandboxRefused as error:
        control.print_json({"refused": error.reason_code, "detail": []})
        return 1
    except UNAVAILABLE as error:
        control.print_json({"invalid": True, "error": type(error).__name__})
        return 2


def packet_command(inputs_path: Path, *, envelope: Callable[[Inputs], control.EnvelopeLedger] | None = None, clock: Callable[[], float] = time.time,
                   runtime: Callable[[Path], tuple[tuple[Path, ...], Path]] = containment.rust_agent_runtime) -> dict[str, object]:
    """Refresh the envelope, build and verify the packet from that ledger, and write it. The refresh is the replay command the
    inputs name, and the ledger it prints is what the allocation is computed from."""
    try:
        data = Path(inputs_path).read_bytes()
    except OSError:
        raise PacketRefused(PacketReason.INPUTS_INVALID, ["unreadable"]) from None
    inputs = decode_inputs(data)
    with explicit_environment(inputs):
        ledger = (envelope or (lambda held: control.command_envelope(held.envelope_command, held.repository)()))(inputs)
    packet = build_packet(inputs, ledger=ledger, now=clock(), runtime=runtime)
    record = write_packet(packet, inputs, bytes_digest(data))
    return {"packet": record, "ledger": {"sha256": ledger.ledger_sha256, "observed_at": ledger.observed_at, "remaining_usd": ledger.remaining_usd}}


if __name__ == "__main__":
    raise SystemExit(main())
