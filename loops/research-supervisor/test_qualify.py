"""The qualification run's packet, admission wiring, session start, relay, close and summary, on synthetic data.

The product repository, the toolchain double and the research controller are those of ``bench/test_research.py`` (the
``research_case`` fixture); the launch controller's doubles are those of ``test_control.py``. Nothing here starts Codex or a provider,
reads a credential, touches a real terminal or Codex home, or runs the envelope replay: the replay, the quota read, the terminal and
the relay's start are ports that the tests give doubles.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import containment  # noqa: E402
import control  # noqa: E402
import launch  # noqa: E402
import qualify  # noqa: E402
import quota_reader  # noqa: E402
import records  # noqa: E402
from bench import research  # noqa: E402
from bench.claude_shell import ContainmentError, ProcessIdentity  # noqa: E402
from bench.manifest import CORPUS_PATHS, canonical_json, sha256_file, sha256_text  # noqa: E402
from bench.test_research import research_case  # noqa: E402,F401  (the fixture)
from bench.trial_records import record_dict  # noqa: E402
from qualify import PacketReason, PacketRefused  # noqa: E402
from quota import QuotaObservation  # noqa: E402
from quota_reader import PassiveQuotaReader, QuotaRead, QuotaReadOutcome  # noqa: E402
from records import Outcome, Refusal  # noqa: E402
from test_control import NOW, SETTLEMENT, machine_ports, make_ledger, observe  # noqa: E402
from test_control_research import git  # noqa: E402
from test_launch import IDLE, SHIM, THREAD, Clock, Sessions, Terminal, reader_for  # noqa: E402

CANDIDATE_FILE = "src/data.rs"
SECRET = "SECRET-SENTINEL-77c1"
OWNER_WORDS = "OWNER-WORDS-SENTINEL-3e9a"


class Rig:
    """The synthetic product, the machine around it and the supervisor's inputs file for one run."""

    def __init__(self, case: dict, tmp_path: Path) -> None:
        self.root = Path(os.path.realpath(tmp_path))
        self.repo: Path = case["source"]
        for name in ("CHANGELOG.md", "LICENSE"):  # the product allowlist names them, and git archive needs each to exist
            (self.repo / name).write_text("synthetic\n")
        git("add", "CHANGELOG.md", "LICENSE", cwd=self.repo)
        self.incumbent = case["commit"]()
        self.cargo = Path(case["spec"].cargo)
        root = self.root
        for name in ("runs", "home", "cc2", "bin", "toolchain-root", "toolchain-bin", "codex-home", "pins"):
            (root / name).mkdir()
        self.codex = root / "bin" / "codex"
        self.codex.write_text("#!/bin/sh\necho synthetic\n")
        self.codex.chmod(0o755)
        (root / "codex-home" / "config.toml").write_text('model = "model-x"\n')
        (root / "codex-home" / "AGENTS.md").write_text("Use the brief.\n")
        self.claude = root / "claude"
        self.claude.write_text("synthetic runner\n")
        self.claude.chmod(0o755)
        self.watcher, self.policy_file = root / "pins" / "watcher.py", root / "pins" / "envelope-policy.json"
        self.watcher.write_text("watcher\n")
        self.policy_file.write_text('{"envelope": "policy"}\n')
        self.note = root / "note.txt"
        self.note.write_text("The earlier runs of this family were rejected for cost.\n")
        self.brief = control.Brief(
            "output_shape", "cli_output", "decrease", "Add a data file the product build does not read.", "resource",
            control.Forecast("cost_difference", "percent", -30, -5), control.Falsifier("success_difference", "points", "lt", -5),
            (CANDIDATE_FILE,), ("cli_data",), (), (), None)
        self.brief_path = root / "brief.json"
        records.write_once(self.brief_path, records.json_bytes(self.brief))
        self.machine = launch.Machine.rooted(root / "machine")
        self.tools = (root / "toolchain-root",), root / "toolchain-bin"
        self.inputs_path = root / "inputs.json"
        self.raw = {
            "schema": "mdtools.cli-eval/1", "record": "qualification_inputs", "repository": str(self.repo), "state_root": str(root / "state"),
            "work_root": str(root / "work"), "runs_root": str(root / "runs"), "launch_root": str(root / "launch"),
            "qualification_probe": str(root / "probe" / "probe.txt"), "brief": str(self.brief_path), "brief_identity": self.brief.identity,
            "evidence_note": str(self.note), "run_name": "run-a", "study_id": "study-a", "envelope_id": "env-a", "slot": 1,
            "incumbent": self.incumbent, "authority_quote": OWNER_WORDS + " (authority)", "approval_quote": OWNER_WORDS + " (approval)",
            "accepted_settlements_sha256": SETTLEMENT, "required_allocation_usd": "10",
            "pinned_files": {"watcher": {"path": str(self.watcher), "sha256": sha256_file(self.watcher)},
                             "envelope_policy": {"path": str(self.policy_file), "sha256": sha256_file(self.policy_file)}},
            "envelope_command": ["/bin/echo", "replay"], "interpreter": sys.executable, "claude_executable": str(self.claude),
            "claude_config_dir": str(root / "cc2"), "cargo": str(self.cargo), "codex": str(self.codex), "codex_home": str(root / "codex-home"),
            "account_id": "account-1", "window_minutes": 10080, "agent_environment": {"HOME": str(root / "home")}, "protected_paths": [],
            "pane_tab": "3"}
        self.ledger = make_ledger()
        self.advanced: list[list[str]] = []

    def write_inputs(self, **changes) -> bytes:
        raw = {**self.raw, **changes}
        data = (json.dumps(raw, sort_keys=True) + "\n").encode()
        self.inputs_path.write_bytes(data)
        return data

    @property
    def inputs(self) -> qualify.Inputs:
        return qualify.decode_inputs(self.write_inputs())

    def runtime(self, cargo):
        return self.tools

    def packet(self, **changes) -> qualify.Packet:
        inputs = qualify.decode_inputs(self.write_inputs(**changes))
        return qualify.build_packet(inputs, ledger=self.ledger, now=NOW, runtime=self.runtime)

    def written(self, **changes) -> qualify.Context:
        data = self.write_inputs(**changes)
        inputs = qualify.decode_inputs(data)
        packet = qualify.build_packet(inputs, ledger=self.ledger, now=NOW, runtime=self.runtime)
        qualify.write_packet(packet, inputs, records.bytes_digest(data))
        return qualify.load_context(self.inputs_path)

    def observation(self, binding: control.Binding) -> QuotaObservation:
        return observe(account=binding.account_id, route=binding.route_identity, minutes=binding.window_minutes)

    def ports(self, binding: control.Binding, **changes) -> control.Ports:
        ports = control.Ports(
            research=control.BenchResearch(), envelope=lambda: self.ledger, quota=lambda route: self.observation(binding),
            **machine_ports(binding, self.machine), qualify=lambda *a, **k: {"export_writable": True}, clock=lambda: NOW)
        return replace(ports, **changes)


@pytest.fixture
def rig(research_case: dict, tmp_path: Path) -> Rig:
    return Rig(research_case, tmp_path)


def sources(*names: str) -> str:
    return "\n".join((Path(__file__).with_name(name)).read_text() for name in names)


# --- The inputs ---------------------------------------------------------------------------------------------------------------


def test_the_inputs_decode_strictly_and_a_refusal_names_the_field_and_never_a_value(rig: Rig) -> None:
    inputs = rig.inputs
    assert inputs.run_name == "run-a" and inputs.required_allocation_usd == Decimal("10") and inputs.pane_tab == "3"
    for name in rig.raw:
        if name in ("schema", "record"):
            continue
        with pytest.raises(PacketRefused) as missing:
            qualify.decode_inputs(json.dumps({key: value for key, value in rig.raw.items() if key != name}).encode())
        assert missing.value.reason is PacketReason.INPUTS_INVALID and missing.value.detail == (f"missing:{name}",), name
    with pytest.raises(PacketRefused) as unknown:
        qualify.decode_inputs(json.dumps({**rig.raw, SECRET: 1}).encode())
    assert unknown.value.detail == ("unknown_fields",) and SECRET not in str(unknown.value.detail)
    text_ = json.dumps(rig.raw)
    assert text_.count('"slot": 1,') == 1 and qualify.decode_inputs(text_.encode()).slot == 1
    with pytest.raises(PacketRefused) as duplicate:  # every value is valid, but a key twice is not an input
        qualify.decode_inputs(text_.replace('"slot": 1,', '"slot": 1, "slot": 1,').encode())
    assert duplicate.value.reason is PacketReason.INPUTS_INVALID
    for change in ({"extra": 1}, {"slot": 0}, {"envelope_command": ["relative-python", "x"]}, {"envelope_command": ["/bin/echo", 5]}, {"slot": "1"}, {"repository": "relative"}, {"incumbent": "abc"}, {"brief_identity": "x"},
                   {"run_name": "has space"}, {"run_name": "../escape"}, {"pane_tab": "three"}, {"required_allocation_usd": "0"},
                   {"accepted_settlements_sha256": "short"}, {"envelope_command": []}, {"agent_environment": {"PATH": "/x"}},
                   {"agent_environment": {"CARGO_BUILD_JOBS": "9"}}, {"agent_environment": {"bad name": "x"}}, {"interpreter": "python"},
                   {"authority_quote": ""}, {"authority_quote": "x" * 2001}, {"protected_paths": ["relative"]}, {"window_minutes": 0},
                   {"pinned_files": {"watcher": {"path": "relative", "sha256": "0" * 64}}}, {"schema": "other"}, {"record": "other"}):
        with pytest.raises(PacketRefused) as caught:
            qualify.decode_inputs(json.dumps({**rig.raw, **change}).encode())
        assert caught.value.reason is PacketReason.INPUTS_INVALID, change
    with pytest.raises(PacketRefused) as secret:
        qualify.decode_inputs(json.dumps({**rig.raw, "account_id": 5, "approval_quote": SECRET}).encode())
    assert SECRET not in str(secret.value.detail) and "account-1" not in str(secret.value.detail)
    with pytest.raises(PacketRefused):
        qualify.decode_inputs(b"not json")


NEW_MODULES = ("qualify.py", "launch.py", "relay.py", "relay_client.py", "quota_reader.py")


def test_tracked_code_holds_no_home_path_owner_words_account_or_unit_vocabulary() -> None:
    for name in NEW_MODULES:
        code = Path(__file__).with_name(name).read_text()
        assert "/".join(("", "Users", "")) not in code and "/".join(("", "home", "")) not in code, name
        assert re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", code) is None, name  # an email address; a decorator or a pragma is not one
        assert not re.search(r"\b(U\d{1,2}|C\d|R\d|round \d)\b", code), name
        for private in ("".join(("bra", "id")), "".join(("pro", "vi")) + "zhang", "".join(("pro", "vi")) + "/"):  # a private project and the owner
            assert private not in code.lower(), name


# --- The packet ---------------------------------------------------------------------------------------------------------------


def test_the_packet_builds_the_records_with_their_own_constructors_and_every_one_round_trips(rig: Rig) -> None:
    packet = rig.packet()
    binding, spec, grant, request = packet.binding, packet.spec, packet.grant, packet.request
    assert binding.policy_sha256 == research.POLICY_SHA256 == request.policy_sha256 and binding.vocabulary_sha256 == control.VOCABULARY_SHA256
    assert binding.slots == records.STUDY_SLOTS and binding.role == control.RoleBinding("run", "gpt-6.1-sol", "xhigh")
    assert (binding.minimum_remaining_usd, binding.per_run_max_usd) == (Decimal("1.50"), Decimal("10"))
    assert spec.route == request.route == "resource" and spec.config.development_study and spec.config.task_ids == research.TASKS
    assert (spec.config.repetitions, spec.config.retry_allowance, spec.config.guidance) == (8, 0, "reference")
    assert (spec.config.model, spec.config.effort, spec.config.thinking_policy) == ("claude-haiku-4-5-20251001", None, "disabled")
    assert (spec.config.timeout_seconds, spec.config.max_turns, spec.config.attempt_usd) == (180, 30, 0.1)
    assert Path(spec.config.output_root) == rig.root / "runs" / "run-a" and spec.config.pin_root == str(rig.root / "runs/run-a/pins")
    assert spec.config.claude_executable == str(rig.claude) and spec.config.endpoint is None
    assert (grant.max_iterations, grant.max_attempts, grant.max_usd) == (1, 386, 10.0) and grant.research_id == spec.identity
    assert request.authority == control.StartAuthority("explicit", OWNER_WORDS + " (authority)", "study-a", "env-a", None)
    assert request.brief_sha256 == rig.brief.identity != sha256_file(rig.brief_path) and request.slot == 1
    assert request.spec == json.loads(canonical_json(record_dict(spec))) and request.grant == json.loads(canonical_json(record_dict(grant)))
    assert packet.allocation == Decimal("10") and packet.controller_source_commit == rig.incumbent == spec.initial_baseline


def test_the_packet_record_names_the_programs_that_carry_out_the_run_and_with_them_the_reader_revision(rig: Rig) -> None:
    data = rig.write_inputs()
    record = qualify.packet_record(rig.packet(), records.bytes_digest(data), b"b", b"r")
    here = Path(qualify.__file__).resolve().parent
    assert set(record["components"]) == set(control.COMPONENTS) >= {"control.py", "relay.py", "relay_client.py", "quota_reader.py"}
    assert all(record["components"][name] == sha256_file(here / name) for name in record["components"])
    assert "quota_reader_revision" not in record  # the revision is the first twelve characters of the reader's digest, which is named above
    assert re.fullmatch(r"r[0-9a-f]{12}", quota_reader.READER_REVISION)
    assert quota_reader.READER_REVISION == "r" + record["components"]["quota_reader.py"][:12]


def test_the_consent_names_the_exact_corpus_objects_and_every_exposed_task_and_holds_no_answer(rig: Rig) -> None:
    consent = rig.packet().spec.preparation_consent
    assert dict(consent.corpus_objects) == {path: git("rev-parse", f"{rig.incumbent}:{path}", cwd=rig.repo) for path in CORPUS_PATHS}
    assert consent.task_ids == research.TASKS and consent.source_commit == rig.incumbent and consent.prior_exposure_acknowledged is True
    assert consent.output_roots == (str(rig.root / "runs/run-a"),) and consent.source_root == str(rig.repo)
    expected = (rig.repo / "bench/expected/output.md").read_text()  # the synthetic gold
    assert expected not in canonical_json(record_dict(consent)) and expected not in records.json_bytes(rig.packet().request).decode()


def test_the_controller_source_is_the_final_head_and_the_incumbent_is_a_separate_input(rig: Rig) -> None:
    packet = rig.packet()
    assert packet.spec.controller_source_commit == git("rev-parse", "HEAD", cwd=rig.repo)
    assert packet.spec.initial_baseline == packet.request.incumbent == rig.incumbent
    other = "1" * 40  # an incumbent that is not the checkout's head is refused before anything is written
    with pytest.raises(PacketRefused) as caught:
        rig.packet(incumbent=other)
    assert caught.value.reason is PacketReason.SOURCE and "head" in caught.value.detail


@pytest.mark.parametrize("make", [
    lambda rig: (rig.repo / "src" / "stray.rs").write_text("stray\n"),
    lambda rig: (rig.repo / "src" / "protocol.rs").write_text("edited\n"),
])
def test_a_checkout_with_product_edits_is_refused_before_a_packet_is_made(rig: Rig, make) -> None:
    make(rig)
    with pytest.raises(PacketRefused) as caught:
        rig.packet()
    assert caught.value.reason is PacketReason.SOURCE


def test_the_grant_allocates_the_smaller_of_the_cap_and_the_remainder_from_the_fresh_ledger(rig: Rig) -> None:
    assert rig.packet().grant.max_usd == 10.0
    rig.ledger = replace(rig.ledger, remaining_usd=Decimal("8.25"), next_run_max_usd=Decimal("8.25"))
    packet = rig.packet(required_allocation_usd="8")
    assert packet.allocation == Decimal("8.25") and packet.grant.max_usd == 8.25 == packet.spec.config.campaign_usd
    with pytest.raises(PacketRefused) as short:  # the remainder cannot carry the declared schedule: a partial run is not disguised
        rig.packet()
    assert short.value.reason is PacketReason.ALLOCATION and short.value.detail == ("below_required",)
    rig.ledger = replace(rig.ledger, remaining_usd=Decimal("9.1938999999999997429"), next_run_max_usd=Decimal("9.1938999999999997429"))
    with pytest.raises(PacketRefused) as inexact:  # a grant's float could not equal the ledger's figure
        rig.packet(required_allocation_usd="9")
    assert inexact.value.reason is PacketReason.ALLOCATION and inexact.value.detail == ("not_representable",)
    rig.ledger = replace(rig.ledger, remaining_usd=Decimal("80"), next_run_max_usd=Decimal("7"))  # the ledger's own next-run maximum
    with pytest.raises(PacketRefused) as mismatch:
        rig.packet()
    assert mismatch.value.reason is PacketReason.ACCOUNTING and "allocation_mismatch" in mismatch.value.detail
    rig.ledger = replace(rig.ledger, remaining_usd=Decimal("1.2"), next_run_max_usd=Decimal("1.2"))
    with pytest.raises(PacketRefused) as low:
        rig.packet(required_allocation_usd="1")
    assert low.value.reason is PacketReason.ACCOUNTING and "allocation_mismatch" in low.value.detail  # under the start minimum


@pytest.mark.parametrize("change, detail", [
    ({"observed_at": NOW - control.LEDGER_MAX_AGE_SECONDS - 1}, "accounting_stale"),
    ({"observed_at": NOW + 3600}, "accounting_stale"),
    ({"state": "held"}, "accounting_unresolved"),
    ({"faults": ("missing_attempt_start",)}, "accounting_unresolved"),
    ({"unresolved_reservation_usd": Decimal("0.1")}, "accounting_unresolved"),
    ({"budget_accounted": False}, "accounting_unresolved"),
    ({"envelope_id": "another"}, "accounting_unresolved"),
    ({"settlements_sha256": sha256_text("another settlement")}, "settlement_unaccepted"),
    ({"settlements_sha256": None}, "settlement_unaccepted"),
    ({"research_ids": frozenset()}, None),
])
def test_a_stale_or_unresolved_ledger_is_refused_with_the_controllers_own_reason(rig: Rig, change: dict, detail) -> None:
    rig.ledger = replace(rig.ledger, **change)
    if detail is None:  # nothing in the store yet, so a ledger without runs is fine
        assert rig.packet().allocation == Decimal("10")
        return
    with pytest.raises(PacketRefused) as caught:
        rig.packet()
    assert caught.value.reason is PacketReason.ACCOUNTING and detail in caught.value.detail


def test_a_settlement_is_accepted_only_when_the_inputs_say_so_and_never_read_from_the_ledger(rig: Rig) -> None:
    with pytest.raises(PacketRefused) as caught:
        rig.packet(accepted_settlements_sha256=None)
    assert caught.value.reason is PacketReason.ACCOUNTING and "settlement_unaccepted" in caught.value.detail
    rig.ledger = replace(rig.ledger, usage_known=True, settlements_sha256=None)
    assert rig.packet(accepted_settlements_sha256=None).allocation == Decimal("10")  # known usage needs no settlement


def test_the_brief_must_be_the_one_the_inputs_name_by_identity(rig: Rig) -> None:
    other = replace(rig.brief, mechanism="A different mechanism text.")
    changed = rig.root / "other-brief.json"
    records.write_once(changed, records.json_bytes(other))
    for path in (changed,):
        with pytest.raises(PacketRefused) as caught:
            rig.packet(brief=str(path))
        assert caught.value.reason is PacketReason.BRIEF_IDENTITY
    with pytest.raises(PacketRefused):
        rig.packet(brief=str(rig.root / "absent.json"))
    assert rig.packet().request.brief_sha256 == rig.brief.identity  # the record identity, not the digest of the file's bytes
    assert rig.brief.identity != hashlib.sha256(rig.brief_path.read_bytes()).hexdigest()


def test_a_changed_pin_or_evidence_note_is_refused(rig: Rig) -> None:
    rig.watcher.write_text("changed\n")
    with pytest.raises(PacketRefused) as caught:
        rig.packet()
    assert caught.value.reason is PacketReason.PIN and caught.value.detail == ("watcher",)
    rig.watcher.write_text("watcher\n")
    with pytest.raises(PacketRefused) as note:
        rig.packet(evidence_note=str(rig.root / "absent.txt"))
    assert note.value.reason is PacketReason.INPUTS_INVALID
    rig.note.write_text("   \n")
    with pytest.raises(launch.LaunchRefused):
        rig.packet()


def test_the_interpreter_must_be_the_one_that_runs_the_controller(rig: Rig) -> None:
    other = rig.root / "other-python"
    other.write_bytes(Path("/bin/ls").read_bytes())
    other.chmod(0o755)
    with pytest.raises(PacketRefused) as caught:
        rig.packet(interpreter=str(other))
    assert caught.value.reason is PacketReason.INTERPRETER
    with pytest.raises(PacketRefused):
        rig.packet(interpreter=str(rig.root / "absent-python"))
    assert rig.packet(interpreter=sys.executable).binding.interpreter == sys.executable


def test_an_interpreter_with_the_same_bytes_at_another_path_is_not_the_pinned_one(rig: Rig) -> None:
    """A virtual environment's interpreter is the bare interpreter's bytes under another path: matching bytes alone would let the
    bare one pass for the pinned one."""
    twin = rig.root / "twin-python"
    shutil.copyfile(sys.executable, twin)
    twin.chmod(0o755)
    assert sha256_file(twin) == sha256_file(sys.executable)
    with pytest.raises(PacketRefused) as caught:
        rig.packet(interpreter=str(twin))
    assert caught.value.reason is PacketReason.INTERPRETER
    link = rig.root / "link-python"
    link.symlink_to(sys.executable)
    with pytest.raises(PacketRefused):
        rig.packet(interpreter=str(link))


def verified(rig: Rig, packet: qualify.Packet) -> control.RunRecords:
    return qualify.verify_packet(packet, rig.inputs, rig.ledger, NOW)


def test_a_policy_that_is_the_digest_of_a_pinned_file_is_refused_here_and_by_admission(rig: Rig) -> None:
    """The envelope policy file's digest is not research's policy; a binding that carries it must stop before and at admission."""
    packet = rig.packet()
    wrong = sha256_file(rig.policy_file)
    assert wrong != research.POLICY_SHA256
    binding = replace(packet.binding, policy_sha256=wrong)
    request = replace(packet.request, policy_sha256=wrong)
    with pytest.raises(PacketRefused) as caught:
        verified(rig, replace(packet, binding=binding, request=request))
    assert caught.value.reason is PacketReason.POLICY
    refused = control.admit(request, packet.brief, binding=binding, ports=rig.ports(binding))
    assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason == "binding_mismatch" and refused.detail == ("spec_policy",)
    with pytest.raises(PacketRefused) as half:  # a binding that is right while the request is wrong is also refused
        verified(rig, replace(packet, request=request))
    assert half.value.reason is PacketReason.POLICY


def test_the_route_must_be_the_same_in_the_brief_the_request_and_the_spec(rig: Rig) -> None:
    packet = rig.packet()
    with pytest.raises(PacketRefused) as caught:
        verified(rig, replace(packet, request=replace(packet.request, route="correctness")))
    assert caught.value.reason is PacketReason.ROUTE
    other = replace(packet.spec, route="correctness")
    grant = replace(packet.grant, research_id=other.identity)
    request = replace(packet.request, spec=json.loads(canonical_json(record_dict(other))), grant=json.loads(canonical_json(record_dict(grant))))
    with pytest.raises(PacketRefused) as spec:
        verified(rig, replace(packet, spec=other, grant=grant, request=request))
    assert spec.value.reason is PacketReason.ROUTE


def test_the_output_root_must_be_a_new_child_of_the_runs_root(rig: Rig) -> None:
    packet = rig.packet()
    (rig.root / "runs" / "run-a").mkdir()
    with pytest.raises(PacketRefused) as exists:
        verified(rig, packet)
    assert exists.value.reason is PacketReason.ROOT
    (rig.root / "runs" / "run-a").rmdir()
    with pytest.raises(PacketRefused) as outside:
        verified(rig, replace(packet, binding=replace(packet.binding, runs_root=rig.root / "elsewhere")))
    assert outside.value.reason is PacketReason.ROOT
    other = replace(packet.spec, product_root=str(rig.root / "another-product"))
    grant = replace(packet.grant, research_id=other.identity)
    with pytest.raises(PacketRefused) as product:
        verified(rig, replace(packet, spec=other, grant=grant, request=replace(
            packet.request, spec=json.loads(canonical_json(record_dict(other))), grant=json.loads(canonical_json(record_dict(grant))))))
    assert product.value.reason is PacketReason.ROOT


def test_a_work_root_that_would_make_the_objective_unsafe_is_refused(rig: Rig) -> None:
    packet = rig.packet()
    unsafe = replace(packet.binding, work_root=rig.root / "work&here")
    with pytest.raises(PacketRefused) as caught:
        verified(rig, replace(packet, binding=unsafe))
    assert caught.value.reason is PacketReason.OBJECTIVE


def test_a_record_that_does_not_decode_to_itself_is_refused_before_admission(rig: Rig, monkeypatch) -> None:
    packet = rig.packet()
    real = control.AdmissionRequest.from_dict
    monkeypatch.setattr(control.AdmissionRequest, "from_dict", classmethod(lambda cls, raw: replace(real(raw), slot=2)))
    with pytest.raises(PacketRefused) as caught:
        verified(rig, packet)
    assert caught.value.reason is PacketReason.ROUNDTRIP and caught.value.detail == ("AdmissionRequest",)
    monkeypatch.undo()
    monkeypatch.setattr(research.ResearchGrant, "from_dict", classmethod(lambda cls, raw: (_ for _ in ()).throw(ValueError("x"))))
    with pytest.raises(PacketRefused) as undecodable:
        verified(rig, packet)
    assert undecodable.value.reason is PacketReason.ROUNDTRIP


def test_the_binding_lists_the_silent_interpreters_tree_as_a_read_root_and_the_generated_profile_grants_it(rig: Rig) -> None:
    binding = rig.packet().binding
    assert Path(launch.AGENT_PYTHON_ROOT) in binding.runtime_roots and rig.tools[0][0] in binding.runtime_roots
    assert binding.agent_environment == {"HOME": str(rig.root / "home"), "PATH": f"{rig.tools[1]}:/usr/bin:/bin", "CARGO_BUILD_JOBS": "1"}
    config = containment.run_agent_config(export=rig.root / "e", scratch=rig.root / "s", runtime=binding.runtime_roots,
                                          environment=binding.agent_environment, profile=containment.PROFILE_NAME)
    assert f'"{launch.AGENT_PYTHON_ROOT}" = "read"' in config


def test_the_route_identity_derives_from_the_executable_home_model_and_effort_alone(rig: Rig) -> None:
    first = rig.packet().binding.route_identity
    assert re.fullmatch(r"[0-9a-f]{64}", first) and rig.packet().binding.route_identity == first
    named = {"codex_sha256": sha256_file(rig.codex), "codex_home": os.path.realpath(rig.root / "codex-home"), "model": qualify.RUN_MODEL,
             "effort": qualify.RUN_EFFORT}
    assert first == sha256_text(json.dumps(named, sort_keys=True, separators=(",", ":"), ensure_ascii=False))  # the digest of those four words
    rig.codex.write_text("#!/bin/sh\necho another\n")
    assert rig.packet().binding.route_identity != first
    assert "account-1" not in first and rig.packet(account_id="account-2").binding.route_identity == rig.packet().binding.route_identity


def test_the_packet_is_written_once_and_a_repeat_writes_the_same_bytes(rig: Rig) -> None:
    data = rig.write_inputs()
    inputs = qualify.decode_inputs(data)
    packet = qualify.build_packet(inputs, ledger=rig.ledger, now=NOW, runtime=rig.runtime)
    first = qualify.write_packet(packet, inputs, records.bytes_digest(data))
    files = {name: (inputs.launch_root / name).read_bytes() for name in ("binding.json", "request.json", "packet.json")}
    again = qualify.build_packet(inputs, ledger=replace(rig.ledger, observed_at=NOW + 5, ledger_sha256=sha256_text("later")), now=NOW + 5,
                                 runtime=rig.runtime)
    assert qualify.write_packet(again, inputs, records.bytes_digest(data)) == first
    assert {name: (inputs.launch_root / name).read_bytes() for name in files} == files
    assert inputs.qualification_probe.read_bytes() == b"probe\n" and (inputs.launch_root.stat().st_mode & 0o077) == 0
    assert OWNER_WORDS not in files["packet.json"].decode() and str(rig.root) not in files["packet.json"].decode()
    rig.ledger = replace(rig.ledger, remaining_usd=Decimal("9"), next_run_max_usd=Decimal("9"))
    changed = qualify.build_packet(replace(inputs, required_allocation_usd=Decimal("9")), ledger=rig.ledger, now=NOW, runtime=rig.runtime)
    with pytest.raises(PacketRefused) as caught:
        qualify.write_packet(changed, inputs, records.bytes_digest(data))
    assert caught.value.reason is PacketReason.PACKET_INVALID
    assert {name: (inputs.launch_root / name).read_bytes() for name in files} == files  # nothing was replaced by the refused attempt


def test_the_authority_is_one_explicit_start_and_a_recurring_one_cannot_be_made(rig: Rig) -> None:
    packet = rig.packet()
    assert packet.authority.kind == "explicit" and packet.authority.expires_at is None
    with pytest.raises(records.RecordIntegrityError):
        control.StartAuthority("recurring", "x", "study-a", "env-a", None)  # the control record refuses what the packet never builds
    assert "recurring" not in sources("qualify.py")


def test_a_packet_admits_through_the_real_research_port_and_a_used_authority_never_starts_another_run(rig: Rig) -> None:
    context = rig.written()
    binding, request, brief = context.binding, context.request, context.brief
    admitted = control.admit(request, brief, binding=binding, ports=rig.ports(binding))
    assert admitted.outcome is Outcome.AWAITING_GOAL, admitted
    assert (rig.root / "runs/run-a/research.json").is_file() and admitted.agent is not None
    run = records.Store(binding.state_root).run(records.Store(binding.state_root).claim_for_run(admitted.run_id))
    assert run.claim.research_id == research.ResearchSpec.from_dict(request.spec).identity
    assert records.json_bytes(brief) == (Path(admitted.agent.brief_view)).read_bytes()  # the brief's bytes and identity are the packet's
    config = Path(admitted.agent.config).read_text()
    assert f'"{launch.AGENT_PYTHON_ROOT}" = "read"' in config and containment.run_profile_name(request.identity) in config
    # no next automatic run: the explicit authority is spent, so the same instruction admits nothing else
    second = replace(request, slot=2)
    refused = control.admit(second, brief, binding=binding, ports=rig.ports(binding))
    assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason in ("authority_used", "concurrent_run")
    assert len(records.Store(binding.state_root).claims()) == 1


# --- Admission wiring -----------------------------------------------------------------------------------------------------------


def wiring(rig: Rig, context: qualify.Context, seen: dict):
    """Ports for ``admit_command``: the launch's own (with the passive reader for the binding), the outside systems replaced."""

    def envelope():
        seen["selector"] = os.environ.get("CLAUDE_CONFIG_DIR")
        return rig.ledger

    def factory(binding: control.Binding) -> control.Ports:
        return replace(qualify.default_ports(binding), envelope=envelope, **machine_ports(binding, rig.machine),
                       qualify=lambda *a, **k: {"export_writable": True}, clock=lambda: NOW)

    return factory


def test_admit_runs_the_controller_with_the_passive_reader_and_the_selector_from_the_inputs(rig: Rig, monkeypatch, capsys) -> None:
    context = rig.written()
    seen: dict = {}

    def read(route, *, codex, codex_home, environment, clock, timeout_seconds):
        seen.update(route=route, codex=codex, home=codex_home)
        return QuotaRead(QuotaReadOutcome.OBSERVED, rig.observation(context.binding))

    monkeypatch.setattr(quota_reader, "read_quota", read)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited/selector")
    status = qualify.admit_command(context, ports_factory=wiring(rig, context, seen))
    printed = json.loads(capsys.readouterr().out)
    assert status == 0 and printed["outcome"] == "awaiting_goal" and printed["objective"] and printed["agent"]["client"].endswith("relay_client.py")
    assert seen["selector"] == str(rig.root / "cc2")  # the inputs' value, not the shell's
    assert os.environ["CLAUDE_CONFIG_DIR"] == "/inherited/selector"  # and the shell's own is put back
    assert (seen["codex"], seen["home"], seen["route"]) == (context.binding.codex, context.binding.codex_home, context.binding.quota_route)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")


def test_the_selector_is_set_when_the_shell_has_none_and_removed_after(rig: Rig, monkeypatch) -> None:
    inputs = rig.inputs
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    with qualify.explicit_environment(inputs):
        assert os.environ["CLAUDE_CONFIG_DIR"] == str(inputs.claude_config_dir)
        assert control.child_environment()["CLAUDE_CONFIG_DIR"] == str(inputs.claude_config_dir)
    assert "CLAUDE_CONFIG_DIR" not in os.environ
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited")
    assert qualify.approved_environment(inputs)["CLAUDE_CONFIG_DIR"] == str(inputs.claude_config_dir)
    assert qualify.approved_environment(inputs, {"PATH": "/x", "SECRET_TOKEN": SECRET})["PATH"] == "/x"
    assert SECRET not in json.dumps(qualify.approved_environment(inputs, {"SECRET_TOKEN": SECRET}))  # nothing off the allowlist is forwarded
    assert qualify.approved_environment(inputs)["CARGO_BUILD_JOBS"] == "1"


@pytest.mark.parametrize("outcome, code", [(QuotaReadOutcome.TIMEOUT, None), (QuotaReadOutcome.REJECTED, -32601)])
def test_a_read_that_saw_nothing_refuses_admission_and_says_why_on_the_error_stream(rig: Rig, monkeypatch, capsys, outcome, code) -> None:
    context = rig.written()
    monkeypatch.setattr(quota_reader, "read_quota", lambda *a, **k: QuotaRead(outcome, error_code=code))
    lines: list[str] = []
    status = qualify.admit_command(context, ports_factory=wiring(rig, context, {}), err=lines.append)
    printed = json.loads(capsys.readouterr().out)
    assert status == 1 and printed["outcome"] == "refused_before_start" and printed["reason"] == "quota_unavailable"
    assert lines == [canonical_json({"quota_read": {"outcome": outcome.value, "error_code": code}})]
    assert records.Store(context.binding.state_root).claims() == [] and not (rig.root / "runs/run-a").exists()


def test_the_default_ports_carry_the_passive_reader_and_no_other_quota_source(rig: Rig) -> None:
    ports = qualify.default_ports(rig.packet().binding)
    assert isinstance(ports.quota, PassiveQuotaReader) and ports.prepare_launch is not None and ports.inventory is not None


def test_a_changed_inputs_file_or_packet_stops_every_later_command(rig: Rig) -> None:
    context = rig.written()
    assert context.packet["inputs_sha256"] == records.bytes_digest(rig.inputs_path.read_bytes())
    rig.write_inputs(pane_tab="4")
    with pytest.raises(PacketRefused) as caught:
        qualify.load_context(rig.inputs_path)
    assert caught.value.reason is PacketReason.INPUTS_CHANGED
    rig.write_inputs()
    binding_path = context.inputs.launch_root / "binding.json"
    original = binding_path.read_bytes()
    binding_path.write_bytes(original.replace(b'"account_id":"account-1"', b'"account_id":"account-2"'))  # still a binding that decodes
    assert control.load_binding(binding_path).account_id == "account-2"
    with pytest.raises(PacketRefused) as altered:
        qualify.load_context(rig.inputs_path)
    assert altered.value.reason is PacketReason.PACKET_INVALID and altered.value.detail == ("altered",)
    binding_path.write_bytes(b"{}")
    with pytest.raises(PacketRefused) as broken:
        qualify.load_context(rig.inputs_path)
    assert broken.value.reason is PacketReason.PACKET_INVALID
    with pytest.raises(PacketRefused):
        qualify.load_context(rig.root / "absent.json")


def test_the_packet_replay_recomputes_the_digest_of_every_launch_component(rig: Rig, monkeypatch) -> None:
    rig.written()
    real = control.component_digests
    for name in control.COMPONENTS:
        monkeypatch.setattr(control, "component_digests", lambda name=name: {**real(), name: "0" * 64})
        with pytest.raises(PacketRefused) as changed:
            qualify.load_context(rig.inputs_path)
        assert changed.value.reason is PacketReason.COMPONENTS and changed.value.detail == (name,), name
    monkeypatch.setattr(control, "component_digests", lambda: {key: value for key, value in real().items() if key != "relay.py"})
    with pytest.raises(PacketRefused) as missing:  # a component that is gone refuses, exactly as an altered one does
        qualify.load_context(rig.inputs_path)
    assert missing.value.reason is PacketReason.COMPONENTS and missing.value.detail == ("relay.py",)
    monkeypatch.setattr(control, "component_digests", lambda: {**real(), "relay.py": control.ABSENT})
    with pytest.raises(PacketRefused) as absent:
        qualify.load_context(rig.inputs_path)
    assert absent.value.detail == ("relay.py",)
    monkeypatch.undo()
    assert qualify.load_context(rig.inputs_path).packet["components"] == control.component_digests()


def test_a_packet_is_not_written_for_a_launch_with_a_missing_component(rig: Rig, monkeypatch) -> None:
    data = rig.write_inputs()
    inputs = qualify.decode_inputs(data)
    packet = qualify.build_packet(inputs, ledger=rig.ledger, now=NOW, runtime=rig.runtime)
    real = control.component_digests
    monkeypatch.setattr(control, "component_digests", lambda: {**real(), "relay.py": control.ABSENT})
    with pytest.raises(PacketRefused) as caught:
        qualify.write_packet(packet, inputs, records.bytes_digest(data))
    assert caught.value.reason is PacketReason.COMPONENTS and caught.value.detail == ("relay.py",)
    assert not (inputs.launch_root / "packet.json").exists()


def test_every_command_needs_a_packet_that_was_written(rig: Rig, capsys) -> None:
    rig.write_inputs()
    for action in ("admit", "probe", "pane", "attach"):
        assert qualify.main([action, "--inputs", str(rig.inputs_path)]) == 1
        assert json.loads(capsys.readouterr().out) == {"refused": "packet_invalid", "detail": ["missing"]}
    assert qualify.main(["close", "--inputs", str(rig.inputs_path), "--run", "0" * 64]) == 1
    assert qualify.main(["packet", "--inputs", str(rig.root / "none.json")]) == 1


# --- The packet command ---------------------------------------------------------------------------------------------------------


def test_the_packet_command_refreshes_the_envelope_once_and_prints_the_packet_and_the_ledger_it_used(rig: Rig, capsys) -> None:
    data = rig.write_inputs()
    asked = []
    shown = qualify.packet_command(rig.inputs_path, envelope=lambda inputs: asked.append(inputs.envelope_command) or rig.ledger,
                                   clock=lambda: NOW, runtime=rig.runtime)
    assert asked == [("/bin/echo", "replay")] and shown["ledger"]["sha256"] == rig.ledger.ledger_sha256
    assert shown["packet"]["inputs_sha256"] == records.bytes_digest(data) and shown["packet"]["allocation_usd"] == "10"
    assert shown["packet"]["max_attempts"] == 386 and shown["packet"]["authority_kind"] == "explicit"
    assert qualify.load_context(rig.inputs_path).packet == shown["packet"]
    stale = replace(rig.ledger, observed_at=NOW - 10_000)
    with pytest.raises(PacketRefused) as caught:
        qualify.packet_command(rig.inputs_path, envelope=lambda inputs: stale, clock=lambda: NOW, runtime=rig.runtime)
    assert caught.value.reason is PacketReason.ACCOUNTING and "accounting_stale" in caught.value.detail


def test_the_replay_of_the_packet_command_sees_the_selector_from_the_inputs(rig: Rig, monkeypatch) -> None:
    rig.write_inputs()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited/selector")
    seen = []
    qualify.packet_command(rig.inputs_path, envelope=lambda inputs: seen.append(os.environ["CLAUDE_CONFIG_DIR"]) or rig.ledger,
                           clock=lambda: NOW, runtime=rig.runtime)
    assert seen == [str(rig.root / "cc2")] and os.environ["CLAUDE_CONFIG_DIR"] == "/inherited/selector"


def test_the_packet_command_runs_the_replay_the_inputs_name_and_decodes_its_ledger(rig: Rig, tmp_path: Path) -> None:
    replay = rig.root / "replay.py"
    replay.write_text("print('not a ledger')\n")
    rig.write_inputs(envelope_command=[sys.executable, "-I", str(replay)])
    with pytest.raises(Refused_) as caught:
        qualify.packet_command(rig.inputs_path, clock=lambda: NOW, runtime=rig.runtime)
    assert caught.value.reason is Refusal.ACCOUNTING_UNRESOLVED


Refused_ = records.Refused


# --- The start of the run session -----------------------------------------------------------------------------------------------

import functools  # noqa: E402
import shlex  # noqa: E402


def tab_pane(pane_id: str, left: int, top: int, process=IDLE) -> launch.Pane:
    return launch.Pane(pane_id, "3", left, top, f"/dev/ttys{pane_id}", process)


def admitted_context(rig: Rig) -> tuple[qualify.Context, records.Run, control.Admission]:
    context = rig.written()
    result = control.admit(context.request, context.brief, binding=context.binding, ports=rig.ports(context.binding))
    assert result.outcome is Outcome.AWAITING_GOAL, result
    store = records.Store(context.binding.state_root)
    return context, store.run(store.claim_for_run(result.run_id)), result


def start(context: qualify.Context, terminal: Terminal, *, at: float = 1000.0, wait: float = 60.0):
    clock = Clock()
    relaunch = functools.partial(launch.relaunch, reader=reader_for(terminal), clock=clock, sleep=clock.sleep, wait_seconds=wait)
    return qualify.start_command(context, terminal, IDLE, clock=lambda: at, relaunch=relaunch)


def second_start_is_refused(context: qualify.Context) -> None:
    """After an attempt that typed, or may have, a new start is refused as already attempted and types nothing."""
    again = Terminal([tab_pane("5", 0, 30)])
    with pytest.raises(PacketRefused) as caught:
        start(context, again)
    assert caught.value.reason is PacketReason.ATTEMPTED and again.sent == []


def test_the_start_places_the_note_writes_the_script_and_relaunches_the_verified_pane(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    view = Path(admission.agent.brief_view).parent
    brief_bytes = Path(admission.agent.brief_view).read_bytes()
    terminal = Terminal([tab_pane("5", 0, 30), tab_pane("6", 0, 0, None), tab_pane("7", 100, 30, None)])
    shown = start(context, terminal)
    script = context.work / "launch.sh"
    assert terminal.sent == [("5", "/quit"), ("5", f"/bin/sh {script}")] and shown["pane_id"] == "5" and shown["previous"] == IDLE
    assert script.stat().st_mode & 0o777 == 0o700
    command = shlex.split(script.read_text().split("exec ", 1)[1])
    prompt = command[-1]
    assert command[:2] == ["/usr/bin/env", f"CODEX_HOME={context.binding.codex_home}"] and command[2] == context.binding.codex
    assert prompt.startswith(f"mdtools run {run.id}\n") and f"\n{admission.objective}\n" in prompt
    assert f"{launch.AGENT_PYTHON} -I -B {admission.agent.client} preflight_start --reading <file>" in prompt
    assert not SHIM.search(prompt) and not SHIM.search(script.read_text())
    note = view / launch.NOTE_FILE
    assert hashlib.sha256(note.read_bytes()).hexdigest() == context.packet["evidence_note_sha256"] == shown["note_sha256"]
    assert f"SHA-256 {shown['note_sha256']}" in prompt and str(note) in prompt and oct(note.stat().st_mode & 0o777) == "0o444"
    # the brief's bytes and identity are what admission put there; the note sits beside it
    assert Path(admission.agent.brief_view).read_bytes() == brief_bytes
    assert control.Brief.from_dict(records.load(Path(admission.agent.brief_view))).identity == rig.brief.identity
    attempt = records.load(context.inputs.launch_root / "launch-attempt-0001.json")
    assert attempt["launched_at"] == 1000.0 and attempt["tab"] == "3" and attempt["expect"] == {"pid": 4242, "seconds": 100, "microseconds": 5}
    assert attempt["script_sha256"] == shown["script_sha256"] == sha256_file(script)  # the digest of the script as it was written, named twice
    assert records.load(context.inputs.launch_root / "launch-attempt-0001.result.json")["typed"] is True


def test_admission_qualified_the_bound_home_with_the_launch_override_vector_and_the_start_needs_that_evidence(rig: Rig, monkeypatch) -> None:
    probed: list[dict] = []

    def probe(config, **kwargs):
        probed.append(kwargs)
        return {"export_writable": True}

    context = rig.written()
    ports = replace(rig.ports(context.binding), qualify=probe)
    result = control.admit(context.request, context.brief, binding=context.binding, ports=ports)
    assert result.outcome is Outcome.AWAITING_GOAL, result
    plan = launch.load_plan(context.work)
    assert len(probed) == 1 and probed[0]["home"] == context.binding.codex_home and probed[0]["codex"] == context.binding.codex
    assert probed[0]["overrides"] == [f"{key}={text}" for key, text in plan.overrides]
    store = records.Store(context.binding.state_root)
    run = store.run(store.claim_for_run(result.run_id))
    evidence_path = store.evidence_path(run.claim.evidence_sha256)
    evidence = json.loads(evidence_path.read_text())
    assert evidence["qualification"] == {"scope": "bound_home", "launch_sha256": plan.digest, "passed": True}
    assert records.digest(evidence) == run.claim.evidence_sha256  # the evidence is the record the claim names
    original = evidence_path.read_text()
    altered = {key: value for key, value in evidence.items() if key != "qualification"}
    evidence_path.write_text(json.dumps(altered))  # an evidence record that is not the one the claim names
    terminal = Terminal([tab_pane("5", 0, 30)])
    with pytest.raises(PacketRefused) as caught:
        start(context, terminal)
    assert caught.value.reason is PacketReason.PACKET_INVALID and caught.value.detail == ("evidence",) and terminal.sent == []
    evidence_path.write_text(original)
    monkeypatch.setattr(qualify, "bound_home_qualified", lambda held: False)  # the start asks the question and obeys the answer
    with pytest.raises(PacketRefused) as missing:
        start(context, terminal)
    assert missing.value.reason is PacketReason.QUALIFICATION and missing.value.detail == ("bound_home",) and terminal.sent == []
    assert not list(context.inputs.launch_root.glob("launch-attempt-*"))
    monkeypatch.undo()
    assert start(context, Terminal([tab_pane("5", 0, 30)]))["attempt"] == 1


@pytest.mark.parametrize("change, qualified", [
    ({}, True), ({"qualification": None}, False), ({"qualification": {"scope": "throwaway_home", "launch_sha256": "L", "passed": True}}, False),
    ({"qualification": {"scope": "bound_home", "launch_sha256": "other", "passed": True}}, False),
    ({"qualification": {"scope": "bound_home", "launch_sha256": "L", "passed": False}}, False),
    ({"qualification": {"scope": "bound_home", "launch_sha256": "L"}}, False), ({"launch_sha256": None}, False)])
def test_only_a_probe_of_the_bound_home_that_passed_for_this_launch_counts(change: dict, qualified: bool) -> None:
    evidence = {"launch_sha256": "L", "qualification": {"scope": "bound_home", "launch_sha256": "L", "passed": True}}
    evidence = {key: value for key, value in {**evidence, **change}.items() if value is not None or key == "launch_sha256"}
    assert qualify.bound_home_qualified(evidence) is qualified


def test_a_second_start_is_refused_after_one_that_typed_and_types_nothing(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]))
    second_start_is_refused(context)


def test_a_pane_that_is_busy_or_not_the_stated_session_is_left_alone_and_the_start_may_be_tried_again(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    busy = Terminal([tab_pane("5", 0, 30)], idle=False)
    with pytest.raises(launch.LaunchRefused) as caught:
        start(context, busy)
    assert caught.value.reason is launch.LaunchReason.PANE_BUSY and busy.sent == []
    assert records.load(context.inputs.launch_root / "launch-attempt-0001.result.json")["typed"] is False
    wrong = Terminal([tab_pane("5", 0, 30, ProcessIdentity(9999, 1, 1))])
    with pytest.raises(launch.LaunchRefused) as other:
        start(context, wrong)
    assert other.value.reason is launch.LaunchReason.PANE_NOT_EXPECTED and wrong.sent == []
    ready = Terminal([tab_pane("5", 0, 30)])
    assert start(context, ready)["attempt"] == 3 and len(ready.sent) == 2


def test_a_session_that_would_not_quit_keeps_the_start_closed_because_the_quit_went(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    stuck = Terminal([tab_pane("5", 0, 30)], exits=False)
    with pytest.raises(launch.LaunchRefused) as caught:
        start(context, stuck, wait=5.0)
    assert caught.value.reason is launch.LaunchReason.QUIT_TIMEOUT and stuck.sent == [("5", "/quit")]
    assert records.load(context.inputs.launch_root / "launch-attempt-0001.result.json")["typed"] is True
    second_start_is_refused(context)


def test_a_start_needs_a_run_that_waits_for_its_goal_and_the_plan_admission_froze(rig: Rig) -> None:
    with pytest.raises(PacketRefused) as none:
        start(rig.written(), Terminal([tab_pane("5", 0, 30)]))
    assert none.value.reason is PacketReason.RUN_STATE
    context, run, admission = admitted_context(rig)
    plan = context.work / launch.PLAN_FILE
    plan.write_text(plan.read_text().replace("gpt-6.1-sol", "gpt-6.1-lib"))
    terminal = Terminal([tab_pane("5", 0, 30)])
    with pytest.raises(PacketRefused) as changed:
        start(context, terminal)
    assert changed.value.reason is PacketReason.PACKET_INVALID and changed.value.detail == ("plan",) and terminal.sent == []
    assert not (context.work / launch.SCRIPT_FILE).exists() and not list(context.inputs.launch_root.glob("launch-attempt-*"))


def test_a_stopped_run_is_not_started(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    records.request_stop(run, reason="agent_stop", sequence=1, ending=rig.ports(context.binding))
    terminal = Terminal([tab_pane("5", 0, 30)])
    with pytest.raises(PacketRefused) as caught:
        start(context, terminal)
    assert caught.value.reason is PacketReason.RUN_STATE and terminal.sent == []


def test_a_note_that_is_not_the_one_the_packet_froze_is_never_placed(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    rig.note.write_text("A different summary.\n")
    terminal = Terminal([tab_pane("5", 0, 30)])
    with pytest.raises(PacketRefused) as caught:
        start(context, terminal)
    assert caught.value.reason is PacketReason.PACKET_INVALID and caught.value.detail == ("evidence_note",)
    assert not (Path(admission.agent.brief_view).parent / launch.NOTE_FILE).exists() and terminal.sent == []


def test_the_idle_pane_is_described_with_the_identity_the_start_expects(rig: Rig, capsys) -> None:
    rig.written()
    terminal = Terminal([tab_pane("5", 0, 30), tab_pane("6", 0, 0, None)])
    assert qualify.main(["pane", "--inputs", str(rig.inputs_path)], terminal_factory=lambda: terminal) == 0
    assert json.loads(capsys.readouterr().out) == {"pane_id": "5", "tab_id": "3", "tty": "/dev/ttys5", "idle": True,
                                                  "process": {"pid": 4242, "seconds": 100, "microseconds": 5}}
    assert terminal.sent == []


def test_the_expected_identity_is_given_as_three_numbers_and_the_start_runs_through_the_command_line(rig: Rig, capsys) -> None:
    context, run, admission = admitted_context(rig)
    terminal = Terminal([tab_pane("5", 0, 30)])
    clock = Clock()
    relaunch = functools.partial(launch.relaunch, reader=reader_for(terminal), clock=clock, sleep=clock.sleep)
    assert qualify.main(["start", "--inputs", str(rig.inputs_path), "--expect", "4242:100:5"], terminal_factory=lambda: terminal,
                        clock=lambda: 1000.0, relaunch=relaunch) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["run_id"] == run.id and shown["attempt"] == 1 and terminal.sent[0] == ("5", "/quit")
    assert qualify._expect("4242:100:5") == IDLE
    for bad in ("4242-100", "4242:100", "a:b:c", "1:2:3", "4242:-1:5"):
        with pytest.raises(Exception):
            qualify._expect(bad)
    with pytest.raises(SystemExit):
        qualify.main(["start", "--inputs", str(rig.inputs_path), "--expect", "4242-100"], terminal_factory=lambda: terminal)
    capsys.readouterr()


@pytest.mark.parametrize("fail, raises", [("paste", launch.LaunchRefused), ("shell_ready", launch.LaunchRefused),
                                          ("second_send", launch.LaunchRefused), ("unexpected_error", RuntimeError),
                                          ("interrupt", KeyboardInterrupt)])
def test_a_failure_from_the_first_send_on_leaves_the_attempt_typed_and_closes_the_start(rig: Rig, fail: str, raises: type) -> None:
    """A terminal that raises after delivering part of a line has typed, and so has a process that was stopped from the first send
    on: the record says so, whatever the refusal's detail holds, and an attach goes on looking for the session."""
    context, run, admission = admitted_context(rig)

    class Failing(Terminal):
        def shell_ready(self, pane):
            if fail == "shell_ready":
                raise launch.LaunchRefused(launch.LaunchReason.TERMINAL_FAILED, "a terminal command failed")
            return super().shell_ready(pane)

        def send_line(self, pane, text):
            if fail == "interrupt":
                raise KeyboardInterrupt  # not an exception the start catches by name
            super().send_line(pane, text)
            if fail == "paste" or (text != "/quit" and fail == "second_send"):
                raise launch.LaunchRefused(launch.LaunchReason.TERMINAL_FAILED, "a terminal command failed")  # no quit_sent in the detail
            if text != "/quit" and fail == "unexpected_error":
                raise RuntimeError("the terminal went away")

    terminal = Failing([tab_pane("5", 0, 30), tab_pane("6", 0, 0, None)])
    with pytest.raises(raises):
        start(context, terminal)
    root = context.inputs.launch_root
    if fail == "paste":
        assert terminal.sent == [("5", "/quit")]
    assert records.load(root / "launch-attempt-0001.result.json")["typed"] is True and (root / "launch-attempt-0001.typing.json").is_file()
    second_start_is_refused(context)  # an uncertain delivery never authorizes another send
    found = launch.Session(THREAD, rig.root / "codex-home" / "sessions" / "r.jsonl", "2026-10-16T00:00:00.000Z", containment.CODEX_VERSION)
    starter = Starter()
    attach(context, find=lambda **kw: found, starter=starter)  # a session may be running: the relay is not refused as "not_started"
    assert len(starter.calls) == 1
    (root / "launch-attempt-0001.result.json").unlink()  # the process that wrote it was killed first: only the boundary stands
    assert qualify.typed_attempt(root) is not None
    second_start_is_refused(context)


def test_a_refusal_before_the_first_send_is_still_the_only_kind_of_attempt_that_may_be_repeated(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    busy = Terminal([tab_pane("5", 0, 30)], idle=False)
    with pytest.raises(launch.LaunchRefused):
        start(context, busy)
    root = context.inputs.launch_root
    assert records.load(root / "launch-attempt-0001.result.json")["typed"] is False and not (root / "launch-attempt-0001.typing.json").exists()
    assert qualify.typed_attempt(root) is None
    assert start(context, Terminal([tab_pane("5", 0, 30)]))["attempt"] == 2


@pytest.mark.parametrize("wait", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0, "180", None])
def test_an_attach_allowance_that_never_ends_or_is_not_a_positive_number_is_refused_before_anything_is_looked_for(rig: Rig, wait) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30), tab_pane("6", 0, 0, None)]))
    asked, starter = [], Starter()

    def find(**kwargs):
        asked.append(kwargs)
        assert len(asked) < 4, "the allowance was never checked: the wait did not end"  # so an unbounded wait fails here and does not hang
        raise launch.LaunchRefused(launch.LaunchReason.SESSION_NOT_FOUND, "none yet")

    with pytest.raises(PacketRefused) as caught:
        attach(context, wait_seconds=wait, find=find, starter=starter)
    assert caught.value.reason is PacketReason.INPUTS_INVALID and caught.value.detail == ("wait",)
    assert asked == [] and starter.calls == []
    with pytest.raises(PacketRefused):
        attach(context, poll_seconds=float("nan"), find=find, starter=starter)


@pytest.mark.parametrize("wait", ["nan", "inf", "-inf", "0", "-3", "soon"])
def test_the_command_line_rejects_a_wait_that_is_not_a_finite_positive_number(rig: Rig, wait: str) -> None:
    rig.written()
    with pytest.raises(SystemExit):
        qualify.main(["attach", "--inputs", str(rig.inputs_path), "--wait", wait])


# --- The session and the relay --------------------------------------------------------------------------------------------------


def rollout_for(rig: Rig, context: qualify.Context, admission: control.Admission, began: float) -> Sessions:
    """A rollout of the launched session under the rig's Codex home, written the way Codex 0.162.0 names and fills one."""
    sessions = Sessions.__new__(Sessions)
    sessions.home, sessions.export = rig.root / "codex-home", Path(admission.agent.export)
    sessions.launched_at, sessions.now = began, began + 10
    (sessions.home / "sessions").mkdir(exist_ok=True)
    return sessions


class Starter:
    def __init__(self, identity: ProcessIdentity = ProcessIdentity(4321, 77, 8)) -> None:
        self.calls: list[dict] = []
        self.identity = identity

    def __call__(self, argv, *, environment, log, bound):
        self.calls.append({"argv": list(argv), "environment": dict(environment), "log": log, "bound": bound})
        return launch.RelayChild(self.identity, str(log))


def attach(context: qualify.Context, **options):
    clock = Clock()
    clock.now = options.pop("now", 1004.0)
    arguments = dict(wait_seconds=30.0, poll_seconds=2.0, clock=clock, sleep=clock.sleep, starter=Starter())
    arguments.update(options)
    return qualify.attach_command(context, **arguments)


def test_attach_finds_the_launched_sessions_rollout_and_starts_the_relay_bound_to_it_once(rig: Rig, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited/selector")
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    markers = (admission.objective, f"mdtools run {run.id}")
    sessions = rollout_for(rig, context, admission, 1000.0)
    wanted = sessions.write(THREAD, created=1001.0, texts=["\n".join(markers)], mtime=1002.0)
    sessions.write("0199aaaa-bbbb-7ccc-8ddd-eeeeffff0009", created=1001.5, cwd=str(rig.root / "another-export"), texts=["\n".join(markers)], mtime=1002.0)
    starter = Starter()
    clock = Clock()
    clock.now = 1004.0
    shown = qualify.attach_command(context, wait_seconds=30.0, clock=clock, sleep=clock.sleep, starter=starter)
    assert shown["thread_id"] == THREAD and shown["rollout"] == str(wanted) and shown["relay"] == starter.identity
    (call,) = starter.calls
    assert call["argv"] == [context.binding.interpreter, "-I", "-B", str(Path(qualify.__file__).resolve().with_name("relay.py")), "serve",
                           "--binding", str(context.binding_path), "--run", run.id, "--thread", THREAD, "--trace", str(wanted)]
    assert call["environment"]["CLAUDE_CONFIG_DIR"] == str(rig.root / "cc2")  # explicit, not the shell's
    assert call["bound"] == Path(admission.agent.replies) / "bound.json"
    root = context.inputs.launch_root
    assert records.load(root / "session.json")["thread_id"] == THREAD and records.load(root / "session.json")["cli_version"] == containment.CODEX_VERSION
    assert records.load(root / "relay-child-0001.json")["identity"] == {"pid": 4321, "seconds": 77, "microseconds": 8}
    assert records.load(root / "relay-start-0001.json")["argv"] == call["argv"]  # the record of the start holds the command line it made


def test_attach_waits_for_a_rollout_that_is_not_there_yet_and_gives_up_after_the_bound(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    clock = Clock()
    clock.now = 1004.0
    starter = Starter()
    asked = []

    def find(**kwargs):
        asked.append(kwargs)
        raise launch.LaunchRefused(launch.LaunchReason.SESSION_NOT_FOUND, "none yet")

    with pytest.raises(launch.LaunchRefused) as caught:
        qualify.attach_command(context, wait_seconds=10.0, poll_seconds=2.0, clock=clock, sleep=clock.sleep, find=find, starter=starter)
    assert caught.value.reason is launch.LaunchReason.SESSION_NOT_FOUND and 5 <= len(asked) <= 7 and starter.calls == []
    assert all(call["launched_at"] == 1000.0 and call["export"] == Path(admission.agent.export) for call in asked)
    assert asked[0]["markers"] == (admission.objective, f"mdtools run {run.id}")
    assert not list(context.inputs.launch_root.glob("relay-start-*")) and not (context.inputs.launch_root / "session.json").exists()


def test_attach_does_not_wait_out_an_ambiguous_choice_and_starts_nothing(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    calls = []

    def find(**kwargs):
        calls.append(kwargs)
        raise launch.LaunchRefused(launch.LaunchReason.SESSION_AMBIGUOUS, "two")

    starter = Starter()
    with pytest.raises(launch.LaunchRefused) as caught:
        attach(context, find=find, starter=starter)
    assert caught.value.reason is launch.LaunchReason.SESSION_AMBIGUOUS and len(calls) == 1 and starter.calls == []


def test_attach_needs_a_start_that_typed_and_a_run_whose_relay_never_bound(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    with pytest.raises(PacketRefused) as early:
        attach(context)
    assert early.value.reason is PacketReason.RUN_STATE and early.value.detail == ("not_started",)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    found = launch.Session(THREAD, rig.root / "codex-home" / "sessions" / "r.jsonl", "2026-10-16T00:00:00.000Z", containment.CODEX_VERSION)
    starter = Starter()
    attach(context, find=lambda **kw: found, starter=starter)
    again = Starter()
    attach(context, find=lambda **kw: found, starter=again)  # the first child is gone and nothing ever bound: another try is safe
    assert len(again.calls) == 1 and (context.inputs.launch_root / "relay-start-0002.json").is_file()
    (run.dir / "relay").mkdir(exist_ok=True)
    (run.dir / "relay" / "bound.json").write_text("{}")  # a relay bound once: a second one would find its journal and stop the run
    refused = Starter()
    with pytest.raises(PacketRefused) as caught:
        attach(context, find=lambda **kw: found, starter=refused)
    assert caught.value.reason is PacketReason.RUN_STATE and refused.calls == []


def test_a_relay_pid_another_users_process_took_is_not_alive_unless_its_holder_may_be_the_relay(monkeypatch) -> None:
    recorded = {"identity": {"pid": 4242, "seconds": 1, "microseconds": 1}}

    def unreadable(pid):
        raise ContainmentError("cannot establish process identity")

    monkeypatch.setattr(qualify, "process_state", unreadable)
    monkeypatch.setattr(qualify, "process_holder", lambda pid: ProcessIdentity(4242, 2, 1))
    assert not qualify.relay_alive(recorded)
    monkeypatch.setattr(qualify, "process_holder", lambda pid: ProcessIdentity(4242, 1, 1))
    with pytest.raises(ContainmentError):
        qualify.relay_alive(recorded)


def test_attach_refuses_a_second_relay_while_the_first_is_alive_or_unrecorded(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    found = launch.Session(THREAD, rig.root / "codex-home" / "sessions" / "r.jsonl", "2026-10-16T00:00:00.000Z", containment.CODEX_VERSION)
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        live = records.process_state(child.pid).identity
        attach(context, find=lambda **kw: found, starter=Starter(live))
        second = Starter()
        with pytest.raises(PacketRefused) as caught:
            attach(context, find=lambda **kw: found, starter=second)
        assert caught.value.reason is PacketReason.ATTEMPTED and second.calls == []
    finally:
        child.kill()
        child.wait(timeout=30)
    root = context.inputs.launch_root
    (root / "relay-start-0003.json").write_text("{}")  # an attempt that left no child record: it may have made one
    third = Starter()
    with pytest.raises(PacketRefused):
        attach(context, find=lambda **kw: found, starter=third)
    assert third.calls == []


# --- The sandbox probe -----------------------------------------------------------------------------------------------------------


def test_the_probe_runs_against_the_bound_home_with_the_override_vector_the_session_will_use(rig: Rig, capsys) -> None:
    context, run, admission = admitted_context(rig)
    plan = launch.load_plan(context.work)
    seen: dict = {}

    def qualify_stub(config, **kwargs):
        seen.update(config=config, **kwargs)
        return {"export_writable": True, "network_not_reachable": True}

    observed = qualify.probe_command(context, qualify=qualify_stub)
    assert observed == {"export_writable": True, "network_not_reachable": True}
    assert seen["config"] == Path(admission.agent.config).read_text() and seen["home"] == context.binding.codex_home
    assert seen["overrides"] == [f"{key}={value}" for key, value in plan.overrides] and seen["codex"] == context.binding.codex
    assert (seen["export"], seen["scratch"], seen["protected_probe"]) == (Path(admission.agent.export), Path(admission.agent.scratch),
                                                                        context.binding.qualification_probe)


def test_the_probe_of_the_admitted_run_passes_on_a_stub_codex_that_applies_the_same_layers(rig: Rig) -> None:
    from test_launch import write_stub
    write_stub(rig.codex)
    context, run, admission = admitted_context(rig)
    before = {path.name: path.read_bytes() for path in context.binding.codex_home.iterdir()}
    observed = qualify.probe_command(context)
    assert observed and all(observed.values())
    assert {path.name: path.read_bytes() for path in context.binding.codex_home.iterdir() if path.name != "stub-record.jsonl"} == before


def test_the_probe_needs_a_run_that_is_waiting_for_its_goal(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    records.request_stop(run, reason="agent_stop", sequence=1, ending=rig.ports(context.binding))
    with pytest.raises(PacketRefused) as caught:
        qualify.probe_command(context, qualify=lambda *a, **k: {})
    assert caught.value.reason is PacketReason.RUN_STATE


def test_a_probe_the_sandbox_failed_is_printed_as_a_refusal(rig: Rig, monkeypatch, capsys) -> None:
    from bench.candidate_sandbox import Reason, SandboxRefused
    admitted_context(rig)

    def failing(context):
        raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "the profile failed: network_not_reachable")

    monkeypatch.setattr(qualify, "probe_command", failing)
    assert qualify.main(["probe", "--inputs", str(rig.inputs_path)]) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": Reason.CODEX_UNQUALIFIED.value, "detail": []}


def test_the_probe_command_reports_failure_by_its_exit_status(rig: Rig, monkeypatch, capsys) -> None:
    context, run, admission = admitted_context(rig)
    monkeypatch.setattr(qualify, "probe_command", lambda context: {"export_writable": True, "network_not_reachable": False})
    assert qualify.main(["probe", "--inputs", str(rig.inputs_path)]) == 1
    assert json.loads(capsys.readouterr().out) == {"export_writable": True, "network_not_reachable": False}
    monkeypatch.setattr(qualify, "probe_command", lambda context: {"export_writable": True})
    assert qualify.main(["probe", "--inputs", str(rig.inputs_path)]) == 0


# --- The close and the summary ---------------------------------------------------------------------------------------------------


def tree_digest(*roots: Path, skip: tuple[str, ...] = ()) -> dict[str, str]:
    found = {}
    for root in roots:
        for path in sorted(root.rglob("*")) if root.exists() else []:
            if path.is_file() and not any(name in path.parts or path.name == name for name in skip) and path.name != "run.lock":
                found[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def stopped_closed(rig: Rig, *, ledger_changes: dict | None = None):
    context, run, admission = admitted_context(rig)
    ports = rig.ports(context.binding)
    records.request_stop(run, reason="agent_stop", sequence=1, ending=ports)
    status, shown = qualify.close_command(context, run.id, ports_factory=lambda binding: ports, wait_seconds=0.0)
    assert status == 0 and run.current().outcome is Outcome.CLOSED
    rig.ledger = replace(rig.ledger, research_ids=frozenset({run.claim.research_id}), **(ledger_changes or {}))
    return context, run, admission, ports, shown


def test_close_runs_the_controllers_close_for_this_run_only_and_reports_the_relay(rig: Rig, capsys) -> None:
    context, run, admission = admitted_context(rig)
    ports = rig.ports(context.binding)
    records.request_stop(run, reason="agent_stop", sequence=1, ending=ports)
    with pytest.raises(PacketRefused) as other:
        qualify.close_command(context, "0" * 64, ports_factory=lambda binding: ports)
    assert other.value.reason is PacketReason.RUN_STATE and not run.exists("close.json")
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        live = records.process_state(child.pid).identity
        records.write_once(context.inputs.launch_root / "relay-child-0001.json", records.json_bytes({"identity": live, "log": "x"}))
        status, shown = qualify.close_command(context, run.id, ports_factory=lambda binding: ports, wait_seconds=0.2, sleep=lambda s: None,
                                              clock=iter([0.0, 0.0, 1.0, 2.0]).__next__)
        assert status == 0 and shown == {"relay_alive": [live]}
        assert records.is_live(live, records.process_state)  # reported, never stopped by this command
    finally:
        child.kill()
        child.wait(timeout=30)
    printed = capsys.readouterr().out
    assert json.loads(printed.splitlines()[0])["accepted"] is True


def test_a_stopped_close_with_unknown_accounting_is_summarized_as_invalid_with_nothing_invented(rig: Rig) -> None:
    context, run, admission, ports, _ = stopped_closed(rig, ledger_changes={"faults": ("missing_attempt_start",), "usage_known": False})
    summary = qualify.write_summary(context, run.id, ports=ports)
    path = run.dir / qualify.SUMMARY_FILE
    assert json.loads(path.read_text()) == json.loads(records.json_bytes(summary)) and path.parent == (run.dir / "close.json").parent
    assert summary["outcome"]["terminal"] == "stopped" and summary["outcome"]["invalid"] is True and summary["outcome"]["reason"] == "agent_stop"
    assert summary["outcome"]["scientific"] == {"label": None, "forecast": "unknown", "falsifier": "unknown", "route": "resource"}
    assert summary["outcome"]["nomination_eligible"] is False and summary["spend"]["usage_known"] is None
    request = summary["settlement_request"]
    assert request["needed"] is True and request["amount"] is None and request["faults"] == ["missing_attempt_start"]
    assert "unknown charge stays unknown" in request["note"]
    assert summary["authorizes"] == {"next_run": False, "settlement": False, "adoption": False, "promotion": False}
    assert summary["next_run"] == qualify.NEXT_RUN and summary["canonical_record"] == "close.json"
    assert summary["launch"]["run_id"] == run.id and summary["launch"]["launch_sha256"] and summary["launch"]["relay_client_sha256"]
    assert summary["host"]["run_route"] == context.binding.route_identity and summary["host"]["model"] == "gpt-6.1-sol"
    assert summary["preflight"]["passed"] is False and summary["config_drift"]["ok"] is True


@pytest.mark.parametrize("changes, needed", [
    ({}, False), ({"state": "held"}, True), ({"unresolved_reservation_usd": Decimal("0.1")}, True),
    ({"faults": ("usage_unresolved",)}, True), ({"research_ids": frozenset()}, True)])
def test_a_stopped_run_asks_for_a_settlement_only_when_the_ledger_shows_something_unresolved(rig: Rig, changes: dict, needed: bool) -> None:
    context, run, admission, ports, _ = stopped_closed(rig)
    rig.ledger = replace(rig.ledger, **changes)
    summary = qualify.write_summary(context, run.id, ports=ports)
    assert summary["settlement_request"]["needed"] is needed and summary["settlement_request"]["amount"] is None
    assert summary["spend"]["envelope_remaining_usd"] == "80" and summary["authorizes"]["settlement"] is False


def test_the_summary_changes_no_record_and_never_writes_the_close(rig: Rig) -> None:
    context, run, admission, ports, _ = stopped_closed(rig)
    close_bytes = (run.dir / "close.json").read_bytes()
    before = tree_digest(context.binding.state_root, context.binding.runs_root, context.work, rig.root / "launch")
    summary_path = run.dir / qualify.SUMMARY_FILE
    qualify.write_summary(context, run.id, ports=ports)
    after = tree_digest(context.binding.state_root, context.binding.runs_root, context.work, rig.root / "launch")
    assert set(after) - set(before) == {str(summary_path)} and {name: after[name] for name in before} == before
    assert (run.dir / "close.json").read_bytes() == close_bytes and summary_path.name != "close.json"
    assert stat_mode(summary_path) == 0o600
    with pytest.raises(PacketRefused) as again:  # a second summary never replaces the first
        qualify.write_summary(context, run.id, ports=ports)
    assert again.value.reason is PacketReason.ATTEMPTED and tree_digest(context.binding.state_root) == {
        name: digest for name, digest in after.items() if name.startswith(str(context.binding.state_root))}
    control.verify_run(run)  # the run's records still verify, summary beside them


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


@pytest.mark.parametrize("moment", ["request", "run", "after_quit"])
def test_stop_blocks_the_next_terminal_send(rig: Rig, moment: str) -> None:
    context, run, _ = admitted_context(rig)
    terminal = Terminal([tab_pane("5", 0, 30), tab_pane("6", 0, 0, None), tab_pane("7", 100, 30, None)])
    if moment == "after_quit":
        send = terminal.send_line

        def stop_after_quit(pane, line):
            send(pane, line)
            if line == "/quit":
                stopped = records.request_stop(run, reason="agent_stop", sequence=7, ending=rig.ports(context.binding))
                assert stopped.accepted and stopped.outcome is Outcome.STOPPED

        terminal.send_line = stop_after_quit
    else:
        target = run.latch if moment == "run" else run.store.request_latch(run.claim.request_sha256)
        marker = records.StopReceipt(run.id if moment == "run" else "0" * 64, run.claim.request_sha256, 7, "agent_stop")
        records.write_latch(target, marker)
    with pytest.raises(PacketRefused) as refusal:
        start(context, terminal)
    assert refusal.value.reason is PacketReason.RUN_STATE
    assert terminal.sent == ([("5", "/quit")] if moment == "after_quit" else [])
    if moment == "after_quit":
        assert qualify.attempt_typed(qualify.launch_attempts(context.inputs.launch_root)[0])


def test_a_stop_while_the_typing_marker_is_written_prevents_the_first_send(rig: Rig, monkeypatch) -> None:
    context, run, _ = admitted_context(rig)
    terminal = Terminal([tab_pane("5", 0, 30)])
    write = qualify.write_once

    def stop_on_marker(path, data, **kw):
        result = write(path, data, **kw)
        if path.name.endswith(".typing.json"):
            assert records.request_stop(run, reason="agent_stop", sequence=6, ending=rig.ports(context.binding)).accepted
        return result

    monkeypatch.setattr(qualify, "write_once", stop_on_marker)
    with pytest.raises(PacketRefused) as error:
        start(context, terminal)
    assert error.value.reason is PacketReason.RUN_STATE and run.current().outcome is Outcome.STOPPED
    assert terminal.sent == []


@pytest.mark.parametrize("changed", ["codex", "companion"])
def test_a_delayed_launch_rechecks_pinned_executables(rig: Rig, changed: str) -> None:
    companion = rig.codex.with_name("companion with 'spaces'")
    companion.write_bytes(rig.codex.read_bytes())
    companion.chmod(0o700)
    binaries = {"codex": rig.codex, "companion": companion}
    for name, file in binaries.items():
        rig.raw["pinned_files"][name] = {"path": str(file), "sha256": sha256_file(file)}
    context, _, _ = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]))
    script = ["/bin/sh", str(context.work / "launch.sh")]
    assert subprocess.run(script, capture_output=True, check=True).stdout == b"synthetic\n"
    binaries[changed].write_text("#!/bin/sh\necho changed\n")
    result = subprocess.run(script, capture_output=True)
    assert result.returncode != 0 and not result.stdout


def test_an_objective_different_from_the_admitted_request_cannot_be_sent(rig: Rig) -> None:
    context, run, _ = admitted_context(rig)
    (run.dir / "objective.txt").write_text("A different objective.")
    terminal = Terminal([tab_pane("5", 0, 30)])
    with pytest.raises(PacketRefused) as error:
        start(context, terminal)
    assert error.value.reason is PacketReason.PACKET_INVALID and terminal.sent == []
    replay = control.admit(context.request, context.brief, binding=context.binding, ports=rig.ports(context.binding))
    assert replay.slot == run.claim.slot and replay.objective is None and not control._succeeded(replay)


def test_cancellation_after_recording_the_relay_attempt_accounts_for_no_child(rig: Rig, monkeypatch) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    sessions = rollout_for(rig, context, admission, 1000.0)
    sessions.write(THREAD, created=1001.0, texts=[f"{launch.session_marker(run.id)}\n{admission.objective}"], mtime=1002.0)
    starter, write = Starter(), qualify.write_once

    def cancel(path, data, **kw):
        result = write(path, data, **kw)
        if path.name == qualify.RELAY_ATTEMPT.format(1):
            assert records.request_stop(run, reason="agent_stop", sequence=5, ending=rig.ports(context.binding)).accepted
        return result

    monkeypatch.setattr(qualify, "write_once", cancel)
    with pytest.raises(PacketRefused) as refused:
        attach(context, starter=starter)
    assert refused.value.reason is PacketReason.RUN_STATE and not starter.calls
    saved = records.load(context.inputs.launch_root / qualify.RELAY_CHILD.format(1))
    assert saved["identity"] is None and saved["failed"] == PacketReason.RUN_STATE.value


def test_a_symlink_pin_refuses_the_packet_before_admission(rig: Rig) -> None:
    link = rig.root / "linked-watcher"
    link.symlink_to(rig.watcher)
    rig.raw["pinned_files"]["watcher"]["path"] = str(link)
    with pytest.raises(PacketRefused) as refused:
        rig.packet()
    assert refused.value.reason is PacketReason.PIN and refused.value.detail == ("watcher",)
    assert not (rig.root / "state/claims").exists()


@pytest.mark.parametrize("changed", ["linked_pin", "codex_bytes"])
def test_pinned_inputs_cannot_drift_between_packet_and_claim(rig: Rig, changed: str) -> None:
    context = rig.written()
    if changed == "linked_pin":
        original = rig.watcher.with_name("watcher-original")
        rig.watcher.rename(original)
        rig.watcher.symlink_to(original)
    else:
        rig.codex.write_text("#!/bin/sh\necho changed\n")
    result = control.admit(context.request, context.brief, binding=context.binding, ports=rig.ports(context.binding))
    assert result.outcome is Outcome.REFUSED_BEFORE_START and result.reason == "identity_changed"
    assert records.Store(context.binding.state_root).claims() == []


def test_the_quota_route_executable_is_checked_again_by_the_delayed_script(rig: Rig) -> None:
    context, _, _ = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]))
    script = ["/bin/sh", str(context.work / "launch.sh")]
    assert subprocess.run(script, capture_output=True, check=True).stdout == b"synthetic\n"
    rig.codex.write_text("#!/bin/sh\necho changed\n")
    result = subprocess.run(script, capture_output=True)
    assert result.returncode != 0 and not result.stdout


@pytest.mark.parametrize("moment", ["packet", "admission", "start", "delayed"])
def test_loss_of_execute_permission_refuses_the_next_launch_step(rig: Rig, moment: str) -> None:
    if moment == "packet":
        rig.codex.chmod(0o600)
        with pytest.raises(PacketRefused) as refused:
            rig.packet()
        assert refused.value.reason is PacketReason.PIN
    elif moment == "admission":
        context = rig.written()
        rig.codex.chmod(0o600)
        result = control.admit(context.request, context.brief, binding=context.binding, ports=rig.ports(context.binding))
        assert result.outcome is Outcome.REFUSED_BEFORE_START and not records.Store(context.binding.state_root).claims()
    else:
        context, _, _ = admitted_context(rig)
        terminal = Terminal([tab_pane("5", 0, 30)])
        if moment == "start":
            rig.codex.chmod(0o600)
            with pytest.raises(PacketRefused) as refused:
                start(context, terminal)
            assert refused.value.reason is PacketReason.PIN and not terminal.sent
        else:
            start(context, terminal)
            rig.codex.chmod(0o600)
            result = subprocess.run(["/bin/sh", str(context.work / "launch.sh")], capture_output=True)
            assert result.returncode == 1 and not result.stdout and not result.stderr


def test_an_input_that_changed_after_admission_is_refused_before_quitting(rig: Rig) -> None:
    context, _, _ = admitted_context(rig)
    rig.watcher.write_text("changed\n")
    terminal = Terminal([tab_pane("5", 0, 30)])
    with pytest.raises(PacketRefused) as refused:
        start(context, terminal)
    assert refused.value.reason is PacketReason.PIN and not terminal.sent


def test_a_failed_relay_log_open_records_that_no_child_started(rig: Rig) -> None:
    context, _, _ = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]))
    found = launch.Session(THREAD, rig.root / "codex-home" / "sessions" / "r.jsonl", "2026-10-16T00:00:00.000Z", containment.CODEX_VERSION)
    root = context.inputs.launch_root
    (root / "relay-0001.log").mkdir()

    def no_spawn(*args, **kwargs):
        pytest.fail("unexpected relay launch")

    starter = functools.partial(launch.start_relay, popen=no_spawn)
    with pytest.raises(launch.LaunchRefused) as refused:
        attach(context, find=lambda **kw: found, starter=starter)
    assert refused.value.reason is launch.LaunchReason.RELAY_FAILED
    assert records.load(root / "relay-child-0001.json")["identity"] is None
    retry = Starter()
    attach(context, find=lambda **kw: found, starter=retry)
    assert len(retry.calls) == 1


def test_a_delayed_terminal_command_cannot_start_a_cancelled_session(rig: Rig) -> None:
    context, run, _ = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]))
    script = ["/bin/sh", str(context.work / "launch.sh")]
    assert subprocess.run(script, capture_output=True, check=True).stdout == b"synthetic\n"
    assert records.request_stop(run, reason="agent_stop", sequence=4, ending=rig.ports(context.binding)).accepted
    cancelled = subprocess.run(script, capture_output=True)
    assert cancelled.returncode != 0 and not cancelled.stdout


def test_stop_during_session_discovery_prevents_relay_start(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    sessions = rollout_for(rig, context, admission, 1000.0)
    sessions.write(THREAD, created=1001.0, texts=[f"{launch.session_marker(run.id)}\n{admission.objective}"], mtime=1002.0)
    starter = Starter()

    def cancel_on_discovery(**options):
        session = launch.find_session(**options)
        assert records.request_stop(run, reason="agent_stop", sequence=5, ending=rig.ports(context.binding)).accepted
        return session

    with pytest.raises(PacketRefused) as refused:
        attach(context, find=cancel_on_discovery, starter=starter)
    assert refused.value.reason is PacketReason.RUN_STATE
    assert not starter.calls


def test_the_summary_refuses_a_close_draft_without_a_terminal_outcome(world) -> None:
    from test_control import ready_to_close
    run, _ = ready_to_close(world)
    record = control._close_record(run, run.outcomes(), world.binding, world.ports)
    run.publish("close.json", record)
    request = control.AdmissionRequest.from_dict(run.load("request.json"))
    context = qualify.Context(placeholder_inputs(world.root), {"controller_source_commit": world.incumbent}, world.binding,
                              request, control.brief_of(run))
    for expected in (Outcome.ACTIVE, Outcome.STOPPED):
        assert run.current().outcome is expected
        with pytest.raises(PacketRefused) as refused:
            qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
        assert refused.value.reason is PacketReason.RUN_STATE and not run.exists(qualify.SUMMARY_FILE)
        if expected is Outcome.ACTIVE:
            assert records.request_stop(run, reason="agent_stop", sequence=6, ending=world.ports).accepted


def test_the_summary_needs_a_closed_run_of_this_packet(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    ports = rig.ports(context.binding)
    with pytest.raises(PacketRefused) as open_run:
        qualify.write_summary(context, run.id, ports=ports)
    assert open_run.value.reason is PacketReason.RUN_STATE
    with pytest.raises(PacketRefused):
        qualify.write_summary(context, "0" * 64, ports=ports)
    assert not (run.dir / qualify.SUMMARY_FILE).exists()


def reading_for(objective: str) -> dict:
    return {"goal": {"status": "active", "objective": objective, "threadId": THREAD, "createdAt": 1, "updatedAt": 2, "tokensUsed": 0,
                     "timeUsedSeconds": 0}, "remainingTokens": None, "completionBudgetReport": None}


def test_a_refused_preflight_starts_zero_attempts_and_the_summary_says_so(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    ports = rig.ports(context.binding)
    trace = rig.root / "codex-home" / "junk.jsonl"
    trace.write_text('{"line": 1}\n')
    refused = control.preflight_start(run.id, goal_reading=reading_for(admission.objective), trace=trace, binding=context.binding, ports=ports)
    assert not refused.accepted and refused.reason is Refusal.PREFLIGHT_REFUSED and run.current().outcome is Outcome.AWAITING_GOAL
    records.request_stop(run, reason="agent_stop", sequence=1, ending=ports)
    assert qualify.close_command(context, run.id, ports_factory=lambda binding: ports, wait_seconds=0.0)[0] == 0
    rig.ledger = replace(rig.ledger, research_ids=frozenset({run.claim.research_id}))
    summary = qualify.write_summary(context, run.id, ports=ports)
    assert summary["attempts"] == {"started": 0, "completed": 0, "source": "report", "advance_steps": 0, "uncertain_steps": []}
    assert summary["preflight"]["passed"] is False and summary["spend"]["raw_charged_usd"] == "0"
    assert not any((rig.root / "runs/run-a/iterations").iterdir()) and not (run.dir / "advance").exists()


def test_a_step_that_began_and_left_no_result_is_an_uncertain_count_and_not_a_zero(rig: Rig) -> None:
    context, run, admission, ports, _ = stopped_closed(rig)
    records.write_once(run.dir / "advance" / "0001-started.json", records.json_bytes({"sequence": 1}))
    summary = qualify.write_summary(context, run.id, ports=ports)
    assert summary["attempts"]["uncertain_steps"] == ["0001"] and summary["attempts"]["advance_steps"] == 0


# --- A completed run's summary ---------------------------------------------------------------------------------------------------

from test_control import (admitted, advance, close as control_close, finish_report, hexed, make_brief, make_request,  # noqa: E402
                          preflight, submit_exact, world)  # noqa: E402,F401
from test_usage import Rollout  # noqa: E402

FINISHED = ("import json; print(json.dumps({'state': 'finished', 'hold': None, 'started_attempts': 3, 'completed_attempts': 3, "
            "'spent_api_equivalent_usd': '2.9'}))")  # the last advance result; the replayed report below says more, and is believed


def placeholder_inputs(root: Path) -> qualify.Inputs:
    raw = {"schema": "mdtools.cli-eval/1", "record": "qualification_inputs", "repository": str(root / "repo"), "state_root": str(root / "state"),
           "work_root": str(root / "work"), "runs_root": str(root / "runs"), "launch_root": str(root / "launch"),
           "qualification_probe": str(root / "probe.txt"), "brief": str(root / "brief.json"), "brief_identity": "a" * 64,
           "evidence_note": str(root / "note.txt"), "run_name": "run-w", "study_id": "study-a", "envelope_id": "env-a", "slot": 1,
           "incumbent": "b" * 40, "authority_quote": "authority", "approval_quote": "approval", "accepted_settlements_sha256": None,
           "required_allocation_usd": "10", "pinned_files": {}, "envelope_command": ["/usr/bin/true"], "interpreter": sys.executable,
           "claude_executable": str(root / "claude"), "claude_config_dir": str(root / "cc2"), "cargo": str(root / "cargo"),
           "codex": str(root / "codex"), "codex_home": str(root / "codex-home"), "account_id": "account-1", "window_minutes": 10080,
           "agent_environment": {}, "protected_paths": [], "pane_tab": "3"}
    return qualify.decode_inputs(json.dumps(raw).encode())


def session_receipt(**checks: str) -> dict:
    """The receipt the relay saves once the agent's session is qualified; ``checks`` replace the outcome of single operations."""
    import relay
    return {"marker": "0" * 32, "delay_seconds": relay.QUALIFY_DELAY_SECONDS, "checks": {**{name: "ok" for name in relay.PROBES}, **checks}}


def save_session_qualification(run: records.Run, receipt: dict | None = None) -> None:
    records.write_once(run.dir / "relay" / "qualified.json", records.json_bytes({"receipt": receipt or session_receipt(), "request": "0003-" + "0" * 16}))


def world_run(world, *, verdict: str = "inconclusive", spawner: str = FINISHED, adjust=None, before_close=None, attempts: int = 4,
              session: bool = False):
    """A run of the controller's doubles taken to a completed close, and the context the summary reads it through. ``session``: the
    relay saved the receipt of a qualified session."""
    brief = make_brief(world)
    grant = {"grant_id": hexed("a grant"), "max_usd": "10", "max_attempts": max(100, attempts)}
    request = make_request(world, brief, grant=grant)
    run = admitted(world, brief, grant=grant)
    if session:
        save_session_qualification(run)
    preflight(world, run)
    candidate = submit_exact(world, run).detail["candidate"]
    advance(world, run, 2)
    world.spawner.script = spawner
    finish_report(run, candidate, world, verdict=verdict)
    world.research.report_value.update(started_attempts=attempts, completed_attempts=attempts)
    if adjust is not None:
        adjust(world.research.report_value)
    advance(world, run, 3)
    world.tick(5)
    if before_close is not None:
        before_close()
    assert control_close(world, run).accepted
    inputs = placeholder_inputs(world.root)
    return qualify.Context(inputs, {"controller_source_commit": world.incumbent}, world.binding, request, brief), run


def rollout_with(path: Path, *, drop: bool = False) -> Path:
    rollout = Rollout("thread-1")
    rollout.turn(1, "t1")
    rollout.response(2, "r1", "t1", (100, 60, 20, 5))
    rollout.response(3, "r2", "t1", (100, 60, 20, 5), drop=drop)
    rollout.response(4, "r3", "t1", (100, 60, 20, 5))
    return rollout.write(path)


def test_a_completed_runs_summary_gives_attempts_spend_the_capped_metric_apart_and_manager_tokens(world) -> None:
    capped = {"metric": "capped_development_utility", "cap_usd": "0.1", "arms": {"baseline": {"capped_mean_cost_usd": "0.05"}}}
    context, run = world_run(world, adjust=lambda report: report.update(assessment={"route": "resource", "cost_report": capped, "per_task": {"T1": 1}}))
    path = rollout_with(world.root / "rollout-thread-1.jsonl")
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[path])
    assert summary["outcome"] == {"terminal": "completed", "invalid": False, "reason": None, "review_hold": False, "nomination_eligible": False,
                                  "nomination_rule": qualify.NOMINATION_RULE,
                                  "scientific": {"label": "inconclusive", "forecast": "inside", "falsifier": "false", "route": "resource"}}
    assert summary["attempts"]["started"] == summary["attempts"]["completed"] == 4 and summary["attempts"]["source"] == "report"
    assert records.load(run.dir / "advance" / "0003-result.json")["started_attempts"] == 3  # the report's count is the one believed
    assert summary["spend"]["raw_charged_usd"] == "3.2" and summary["spend"]["basis"] == "report" and summary["spend"]["capped_metric"] == capped
    assert summary["spend"]["envelope_remaining_usd"] == "80" and summary["spend"]["usage_known"] is False
    assert "per_task" not in canonical_json(summary)  # no per-task result is carried into the summary
    manager = summary["manager_tokens"]
    assert manager["usage"]["tokens"]["at_least"]["total_tokens"] == 360 and manager["usage"]["complete"] is True
    assert manager["per_completed_trial"] == {"total_tokens": 90.0, "exact": True}
    assert manager["usage"]["run"] == run.id and manager["usage"]["model"] == "model-x" and set(manager["usage"]["by_bucket"]) >= {"evaluation", "mixed"}
    assert summary["preflight"]["passed"] is True and summary["preflight"]["continuation_proof_sha256"]
    assert summary["ownership"] == {"ownership": "clean", "owned_survivors": 0} and summary["config_drift"]["ok"] is True


def test_a_gap_in_the_usage_makes_the_per_trial_figure_a_floor_and_says_so(world) -> None:
    context, run = world_run(world)
    path = rollout_with(world.root / "rollout-thread-1.jsonl", drop=True)
    manager = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[path])["manager_tokens"]
    assert manager["usage"]["complete"] is False and manager["usage"]["tokens"]["exact"] is None and manager["usage"]["gaps"]
    assert manager["per_completed_trial"]["exact"] is False


def test_without_a_rollout_the_manager_usage_is_a_gap_and_not_zero(world) -> None:
    context, run = world_run(world)
    manager = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])["manager_tokens"]
    assert manager["usage"]["complete"] is False and {gap["reason"] for gap in manager["usage"]["gaps"]} == {"no_rollout"}
    assert manager["usage"]["tokens"]["at_least"]["total_tokens"] == 0 and manager["per_completed_trial"] == {"total_tokens": 0.0, "exact": False}


def test_a_nominee_is_eligible_only_for_independent_validation_and_only_with_every_obligation_met(world) -> None:
    context, run = world_run(world, verdict="nominated", attempts=control.SCHEDULED_STARTS, session=True)
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["outcome"]["scientific"]["label"] == "nominated" and summary["outcome"]["nomination_eligible"] is True
    assert set(summary["nomination_requirements"].values()) == {True}
    assert summary["qualification"] == {"session_receipt_sha256": records.digest(session_receipt())}  # the booleans are in the requirements only
    assert "marker" not in canonical_json(summary["qualification"])
    assert summary["authorizes"]["adoption"] is False and summary["authorizes"]["promotion"] is False and summary["authorizes"]["next_run"] is False
    assert summary["outcome"]["nomination_rule"] == qualify.NOMINATION_RULE and "independent validation only" == qualify.NOMINATION_RULE["eligible_for"]


def test_a_nominated_run_without_the_session_qualification_receipt_is_not_eligible_and_the_close_is_not_contradicted(world) -> None:
    """The label is the close's, and so are the proof and the counts; what the summary adds is only the receipts it requires."""
    context, run = world_run(world, verdict="nominated", attempts=control.SCHEDULED_STARTS)
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["outcome"]["scientific"]["label"] == "nominated" == records.load(run.dir / "close.json")["scientific"]["label"]
    assert summary["outcome"]["nomination_eligible"] is False and summary["qualification"] == {"session_receipt_sha256": None}
    assert {name for name, met in summary["nomination_requirements"].items() if not met} == {"session_qualified_before_any_trial"}


@pytest.mark.parametrize("receipt, saved", [
    ({"checks": {}}, True), (None, False), ("not a receipt", True),
    (session_receipt(network="failed:reached"), True), (session_receipt(outside_write="failed:written"), True),
])
def test_a_session_receipt_that_is_missing_partial_or_not_all_ok_qualifies_nothing(world, receipt, saved: bool) -> None:
    context, run = world_run(world, verdict="nominated", attempts=control.SCHEDULED_STARTS)
    if saved:
        save_session_qualification(run, receipt)
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["outcome"]["nomination_eligible"] is False and summary["nomination_requirements"]["session_qualified_before_any_trial"] is False
    assert summary["qualification"] == {"session_receipt_sha256": None}


@pytest.mark.parametrize("change", [
    lambda evidence: evidence.pop("qualification"),
    lambda evidence: evidence["qualification"].update(scope="throwaway_home"),
    lambda evidence: evidence["qualification"].update(passed=False),
    lambda evidence: evidence["qualification"].update(launch_sha256="0" * 64),
])
def test_a_nominated_run_whose_admission_shows_no_probe_of_the_bound_home_is_not_eligible(world, change) -> None:
    context, run = world_run(world, verdict="nominated", attempts=control.SCHEDULED_STARTS, session=True)
    path = world.store().evidence_path(run.claim.evidence_sha256)
    evidence = json.loads(path.read_text())
    change(evidence)
    path.write_text(json.dumps(evidence))
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["outcome"]["nomination_eligible"] is False
    assert summary["nomination_requirements"]["sandbox_probe_of_bound_home_passed"] is False


def test_a_nominated_label_without_every_scheduled_attempt_completed_is_not_eligible(world) -> None:
    context, run = world_run(world, verdict="nominated", attempts=control.SCHEDULED_STARTS - 2, session=True)
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["outcome"]["scientific"]["label"] == "nominated" and summary["outcome"]["nomination_eligible"] is False


def test_the_packet_freezes_the_nomination_rule_before_anything_is_spent(rig: Rig) -> None:
    record = qualify.packet_record(rig.packet(), "0" * 64, b"b", b"r")
    assert record["nomination_rule"] == qualify.NOMINATION_RULE
    assert set(record["nomination_rule"]["never"]) == {"adoption", "promotion", "release"} and len(record["nomination_rule"]["requires"]) == 6
    assert any("sandbox probe of the bound home" in item for item in record["nomination_rule"]["requires"])
    assert any("session was qualified" in item and "exec" in item for item in record["nomination_rule"]["requires"])


def test_a_review_hold_keeps_a_nominated_run_from_being_eligible(world) -> None:
    context, run = world_run(world, verdict="nominated", attempts=control.SCHEDULED_STARTS, session=True,
                             before_close=lambda: (world.codex_home / "AGENTS.md").write_text("Edited after the last advance.\n"))
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["outcome"]["review_hold"] is True and summary["outcome"]["scientific"]["label"] is None
    assert summary["outcome"]["nomination_eligible"] is False and "agents-md" in canonical_json(summary["config_drift"])


def test_the_summary_command_runs_through_the_command_line_with_the_explicit_selector(rig: Rig, capsys, monkeypatch) -> None:
    context, run, admission, ports, _ = stopped_closed(rig)
    seen = {}
    original = ports.envelope

    def envelope():
        seen["selector"] = os.environ.get("CLAUDE_CONFIG_DIR")
        return original()

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited/selector")
    assert qualify.main(["summary", "--inputs", str(rig.inputs_path), "--run", run.id], ports_factory=lambda binding: replace(ports, envelope=envelope)) == 0
    assert seen["selector"] == str(rig.root / "cc2") and json.loads(capsys.readouterr().out.splitlines()[-1])["launch"]["run_id"] == run.id
    assert qualify.main(["summary", "--inputs", str(rig.inputs_path), "--run", run.id], ports_factory=lambda binding: ports) == 1  # once only
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["refused"] == "already_attempted"


def test_a_relay_that_failed_to_start_leaves_a_record_and_a_later_try_stays_open_until_one_binds(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    start(context, Terminal([tab_pane("5", 0, 30)]), at=1000.0)
    found = launch.Session(THREAD, rig.root / "codex-home" / "sessions" / "r.jsonl", "2026-10-16T00:00:00.000Z", containment.CODEX_VERSION)

    def failing(argv, *, environment, log, bound):
        raise launch.LaunchRefused(launch.LaunchReason.RELAY_FAILED, "the relay ended or did not bind", ["exited"])

    with pytest.raises(launch.LaunchRefused):
        attach(context, find=lambda **kw: found, starter=failing)
    root = context.inputs.launch_root
    assert records.load(root / "relay-child-0001.json") == {"identity": None, "failed": "launch_relay_failed", "detail": ["exited"]}
    retry = Starter()
    attach(context, find=lambda **kw: found, starter=retry)
    assert len(retry.calls) == 1 and (root / "relay-start-0002.json").is_file()
    ports = rig.ports(context.binding)
    records.request_stop(run, reason="agent_stop", sequence=1, ending=ports)
    assert qualify.close_command(context, run.id, ports_factory=lambda binding: ports, wait_seconds=0.0)[0] == 0  # a failed start names no process


def test_a_refusal_from_the_controller_is_printed_as_a_refusal_and_not_a_traceback(rig: Rig, capsys) -> None:
    context, run, admission, ports, _ = stopped_closed(rig)

    def broken():
        raise records.Refused(Refusal.ACCOUNTING_UNRESOLVED)

    assert qualify.main(["summary", "--inputs", str(rig.inputs_path), "--run", run.id], ports_factory=lambda binding: replace(ports, envelope=broken)) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"refused": "accounting_unresolved", "detail": []}
    assert not (run.dir / qualify.SUMMARY_FILE).exists()


def test_a_binding_or_request_that_lacks_a_field_cannot_be_decoded_or_admitted(rig: Rig) -> None:
    context = rig.written()
    binding_raw = json.loads((rig.root / "launch" / "binding.json").read_text())
    request_raw = json.loads((rig.root / "launch" / "request.json").read_text())
    for name in binding_raw:
        with pytest.raises(records.RecordIntegrityError):
            control.Binding.from_dict({key: value for key, value in binding_raw.items() if key != name})
    for name in request_raw:
        with pytest.raises(records.RecordIntegrityError):
            control.AdmissionRequest.from_dict({key: value for key, value in request_raw.items() if key != name})
    spec, grant = request_raw["spec"], request_raw["grant"]
    for name in spec:  # the research definition and grant inside the request are decoded by the research controller's own decoders
        broken = replace(context.request, spec={key: value for key, value in spec.items() if key != name})
        refused = control.admit(broken, context.brief, binding=context.binding, ports=rig.ports(context.binding))
        assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason == "request_invalid", name
    for name in grant:
        broken = replace(context.request, grant={key: value for key, value in grant.items() if key != name})
        assert control.admit(broken, context.brief, binding=context.binding, ports=rig.ports(context.binding)).reason == "request_invalid"
    assert records.Store(context.binding.state_root).claims() == [] and not (rig.root / "runs/run-a").exists()


def test_admitting_the_same_packet_again_returns_the_run_it_made_and_claims_nothing_new(rig: Rig) -> None:
    context, run, admission = admitted_context(rig)
    again = control.admit(context.request, context.brief, binding=context.binding, ports=rig.ports(context.binding))
    assert again.replayed is True and again.run_id == run.id and again.objective == admission.objective
    assert len(records.Store(context.binding.state_root).claims()) == 1
    # a next packet is not even built while the ledger lacks the first run, and one built later carries a spent authority
    with pytest.raises(PacketRefused) as lagging:
        rig.written(run_name="run-b", launch_root=str(rig.root / "launch-b"))
    assert lagging.value.reason is PacketReason.ACCOUNTING and "accounting_stale" in lagging.value.detail
    rig.ledger = replace(rig.ledger, research_ids=frozenset({run.claim.research_id}))
    other = rig.written(run_name="run-b", launch_root=str(rig.root / "launch-b"))
    refused = control.admit(other.request, other.brief, binding=other.binding, ports=rig.ports(other.binding))
    assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason == "slot_consumed"
    later = rig.written(run_name="run-c", launch_root=str(rig.root / "launch-c"), slot=2)  # another slot, the same spent instruction
    refused = control.admit(later.request, later.brief, binding=later.binding, ports=rig.ports(later.binding))
    assert refused.outcome is Outcome.REFUSED_BEFORE_START and refused.reason == "authority_used"
    assert len(records.Store(other.binding.state_root).claims()) == 1 and not (rig.root / "runs/run-b").exists()
    assert not (rig.root / "runs/run-c").exists()


def test_without_a_replayable_report_the_attempts_are_the_last_advance_results_and_the_charge_is_not_invented(world) -> None:
    run = admitted(world)
    brief = make_brief(world)
    request = make_request(world, brief)
    preflight(world, run)
    assert submit_exact(world, run).accepted and advance(world, run, 2).accepted  # the default child reports one attempt and no spend
    records.request_stop(run, reason="agent_stop", sequence=3, ending=world.ports)
    assert control_close(world, run).accepted
    context = qualify.Context(placeholder_inputs(world.root), {"controller_source_commit": world.incumbent}, world.binding, request, brief)
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["attempts"] == {"started": 1, "completed": 1, "source": "last_advance_result", "advance_steps": 1, "uncertain_steps": []}
    assert summary["spend"]["raw_charged_usd"] is None and summary["spend"]["basis"] == "last_advance_result"
    assert summary["outcome"]["terminal"] == "stopped" and summary["outcome"]["invalid"] is True


def test_without_a_report_and_without_an_advance_the_attempts_are_zero_and_the_charge_is_not_invented(world) -> None:
    run = admitted(world)
    brief = make_brief(world)
    request = make_request(world, brief)
    preflight(world, run)
    records.request_stop(run, reason="agent_stop", sequence=1, ending=world.ports)
    assert control_close(world, run).accepted and not (run.dir / "advance").exists() and world.research.report_value is None
    context = qualify.Context(placeholder_inputs(world.root), {"controller_source_commit": world.incumbent}, world.binding, request, brief)
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert summary["attempts"] == {"started": 0, "completed": 0, "source": "no_advance", "advance_steps": 0, "uncertain_steps": []}
    assert summary["spend"]["raw_charged_usd"] is None and summary["spend"]["basis"] == "none"


def test_the_controller_commit_and_the_attempt_allowance_of_the_records_are_checked(rig: Rig) -> None:
    packet = rig.packet()
    with pytest.raises(PacketRefused) as commit:
        verified(rig, replace(packet, controller_source_commit="1" * 40))
    assert commit.value.reason is PacketReason.SOURCE
    small = replace(packet.grant, max_attempts=100)
    request = replace(packet.request, grant=json.loads(canonical_json(record_dict(small))))
    with pytest.raises(PacketRefused) as attempts:
        verified(rig, replace(packet, grant=small, request=request))
    assert attempts.value.reason is PacketReason.ALLOCATION and attempts.value.detail == ("attempts",)


def test_a_report_that_counts_attempts_no_advance_result_shows_is_believed(world) -> None:
    run = admitted(world)
    brief = make_brief(world)
    request = make_request(world, brief)
    preflight(world, run)
    records.request_stop(run, reason="agent_stop", sequence=1, ending=world.ports)
    assert control_close(world, run).accepted and not (run.dir / "advance").exists()
    world.research.report_value = {"research_id": run.claim.research_id, "state": "held", "started_attempts": 5, "completed_attempts": 4,
                                   "spent_api_equivalent_usd": "0.5"}
    context = qualify.Context(placeholder_inputs(world.root), {"controller_source_commit": world.incumbent}, world.binding, request, brief)
    summary = qualify.write_summary(context, run.id, ports=world.ports, rollouts=[])
    assert (summary["attempts"]["started"], summary["attempts"]["completed"], summary["attempts"]["source"]) == (5, 4, "report")
    assert summary["spend"]["raw_charged_usd"] == "0.5" and summary["spend"]["basis"] == "report"
