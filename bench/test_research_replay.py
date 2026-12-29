"""Report identity and field integrity across frozen controller sources."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv

import pytest

from bench import harness, research, research_replay
from bench.manifest import canonical_json, sha256_file, sha256_text
from bench.test_campaign_config import commit_synthetic_corpus
from bench.test_research import research_case
from bench.trial_records import RecordIntegrityError, record_dict


REPORT_FIELDS = (
    "state", "research_id", "exit_code", "hold", "iterations", "max_iterations",
    "baseline", "candidate", "task_ids", "started_attempts", "completed_attempts",
    "max_attempts", "spent_api_equivalent_usd", "reserved_api_equivalent_usd",
    "allocation_api_equivalent_usd", "decisions", "next_action",
    "saved_authorization_is_launch_authority", "fresh_validation", "consecutive_warmup_faults",
)


def git(source: Path, *argv: str) -> str:
    return subprocess.run(["git", *argv], cwd=source, check=True, capture_output=True).stdout.decode().strip()


@pytest.fixture(params=[False, True], ids=["current", "historical"])
def replay_case(research_case: dict, request: pytest.FixtureRequest, tmp_path: Path) -> dict:
    """A definition made by a controller. The current one runs the sources of this checkout. The historical one was made by a
    controller whose source differs from the current one and whose commit is not the product incumbent: the incumbent commit
    holds no benchmark Python at all, so only `controller_source_commit` can lead the replay to the controller."""
    case = research_case
    source = case["source"]
    bench = Path(research.__file__).parent
    for path in [*bench.glob("*.py"), bench / "requirements.lock"]:
        shutil.copyfile(path, source / "bench" / path.name)
    historical = bool(request.param)
    if historical:
        reporter = source / "bench/research.py"
        reporter.write_text(reporter.read_text() + "\n# Preserved controller fixture.\n")
    subprocess.run(["git", "add", "--", "bench"], cwd=source, check=True)
    controller_commit = case["commit"]()
    controller_tree = source
    incumbent = controller_commit
    if historical:
        controller_tree = tmp_path / "controller"
        controller_tree.mkdir()
        archive = subprocess.run(["git", "archive", controller_commit, "bench"], cwd=source, check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(controller_tree)], input=archive, check=True)
        for path in [*(source / "bench").glob("*.py"), source / "bench/requirements.lock"]:
            path.unlink()
        incumbent = case["commit"]()
        assert git(source, "ls-tree", "--name-only", f"{incumbent}:bench").split() == ["expected", "holdout", "inputs", "tasks"]
    config = replace(case["spec"].config, producer_commits={"baseline": incumbent, "candidate": incumbent})
    consent = replace(case["spec"].preparation_consent, source_commit=incumbent)
    spec = research.ResearchSpec.create(config, consent, source, incumbent, Path(case["spec"].cargo),
                                        controller_source_commit=controller_commit, route="resource")
    spec = replace(spec, controller_sha256=sha256_file(controller_tree / "bench/research.py"))
    grant = replace(case["grant"], research_id=spec.identity)
    program = (
        "import json,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "from bench import research; from bench.manifest import canonical_json; "
        "data=json.load(sys.stdin); spec=research.ResearchSpec.from_dict(data['spec']); "
        "grant=research.ResearchGrant.from_dict(data['grant']); "
        "research.initialize_research(spec,grant); "
        "print(canonical_json(research.report_research(Path(spec.config.output_root))))"
    )
    initialized = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(controller_tree)],
        input=canonical_json({"spec": record_dict(spec), "grant": record_dict(grant)}).encode(),
        capture_output=True, check=True, timeout=60)
    report = json.loads(initialized.stdout)
    assert set(report) == set(REPORT_FIELDS)
    return {"root": case["root"], "report": report, "controller": spec.controller_sha256,
            "historical": historical, "source": source, "spec": spec, "grant": grant,
            "controller_commit": controller_commit, "incumbent": incumbent, "commit": case["commit"]}


def test_report_replays_under_its_frozen_controller(replay_case: dict) -> None:
    case = replay_case
    assert research_replay.replay_research(case["root"]) == case["report"]
    assert research_replay.verify_saved_report(case["root"], case["report"],
        controller_sha256=case["controller"]) == case["report"]
    if case["historical"]:
        with pytest.raises(RecordIntegrityError, match="frozen evaluator"):
            research.report_research(case["root"])


def test_the_controller_commit_not_the_incumbent_leads_to_the_reporter(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = replay_case
    header = research_replay.read_identity_header(case["root"])
    assert header.source_commit == case["controller_commit"] == case["spec"].controller_source_commit
    assert header.identity == case["spec"].identity and header.product_root == str(case["source"])
    assert (case["controller_commit"] == case["incumbent"]) is not case["historical"]
    exported = []
    original = research_replay._export_reporter
    monkeypatch.setattr(research_replay, "_export_reporter", lambda header, destination: (exported.append(header.source_commit),
                                                                                          original(header, destination)))
    assert research_replay.replay_research(case["root"]) == case["report"]
    assert exported == ([case["controller_commit"]] if case["historical"] else [])


@pytest.mark.parametrize("field", [*REPORT_FIELDS, "unexpected_field"])
def test_changed_saved_report_is_rejected(replay_case: dict, field: str) -> None:
    case = replay_case
    changed = dict(case["report"], **{field: "altered report field"})
    with pytest.raises(RecordIntegrityError, match="saved report differs"):
        research_replay.verify_saved_report(case["root"], changed, controller_sha256=case["controller"])


def test_report_cannot_claim_another_controller(replay_case: dict) -> None:
    case = replay_case
    with pytest.raises(RecordIntegrityError, match="claimed controller"):
        research_replay.verify_saved_report(case["root"], case["report"], controller_sha256="f" * 64)


def test_edited_run_identity_is_rejected_before_source_execution(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = replay_case
    path = case["root"] / "research.json"
    raw = json.loads(path.read_bytes())
    raw["controller_sha256"] = "f" * 64
    path.write_text(canonical_json(raw))
    def forbidden(*args, **kwargs):
        pytest.fail("altered run identity reached source execution")
    monkeypatch.setattr(research_replay, "_export_reporter", forbidden)
    with pytest.raises(RecordIntegrityError, match="grant identity"):
        research_replay.replay_research(case["root"])


def remade(case: dict, **changes) -> None:
    """Rewrite the definition with `changes` and keep the saved grant bound to the new identity, as an editor of both would."""
    path = case["root"] / "research.json"
    raw = {**json.loads(path.read_bytes()), **changes}
    path.write_text(canonical_json(raw))
    evidence = case["root"] / "authorization-evidence.json"
    saved = json.loads(evidence.read_bytes())
    grant = research.ResearchGrant.from_dict({**saved["grant"], "research_id": sha256_text(canonical_json(raw))})
    evidence.write_text(canonical_json({"grant": record_dict(grant), "grant_id": grant.identity, "launch_authority": False}))


def test_a_definition_edited_together_with_its_grant_cannot_reproduce_the_saved_report(replay_case: dict) -> None:
    case = replay_case
    remade(case, cargo="/another/cargo")
    replayed = research_replay.replay_research(case["root"])
    assert replayed["research_id"] != case["report"]["research_id"]
    with pytest.raises(RecordIntegrityError, match="saved report differs"):
        research_replay.verify_saved_report(case["root"], case["report"], controller_sha256=case["controller"])


def test_a_replay_from_another_commit_refuses_when_that_commit_lacks_the_frozen_controller(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = replay_case
    if not case["historical"]:
        pytest.skip("the current controller replays in process")
    source = case["source"]
    (source / "bench").mkdir(exist_ok=True)
    (source / "bench/research.py").write_text("# an unrelated reporter\n")
    other = case["commit"]()
    remade(case, controller_source_commit=other)
    with pytest.raises(RecordIntegrityError, match="does not contain the frozen controller"):
        research_replay.replay_research(case["root"])


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
def test_isolated_reporter_names_missing_dependency(replay_case: dict,
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolated = tmp_path / "empty-python"
    venv.EnvBuilder(with_pip=False).create(isolated)
    executable = isolated / "bin/python"
    positive = subprocess.run([str(executable), "-I", "-c", "import json; print('isolated')"],
        capture_output=True, check=True, timeout=10)
    assert positive.stdout == b"isolated\n"
    monkeypatch.setattr(research_replay.sys, "executable", str(executable))
    with pytest.raises(RecordIntegrityError, match="isolated reporter missing module: tomli"):
        research_replay.replay_research(replay_case["root"])


@pytest.mark.parametrize("module", ["private-payload-sentinel", None, {"name": "private"}])
def test_dependency_diagnostic_uses_only_public_labels(module: object) -> None:
    error = research_replay.ReporterDependencyError(module)
    assert error.module == "unknown"
    assert str(error) == "isolated reporter missing module: unknown"


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
def test_historical_reporter_uses_longer_deadline(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    observed = []
    def slow_producer(argv, *, timeout_seconds=30, output_limit=1024 * 1024):
        # Virtual elapsed time makes this boundary test independent of host load.
        observed.append((timeout_seconds, output_limit))
        if 60 > timeout_seconds:
            raise ValueError("producer inspection deadline exceeded")
        return canonical_json(replay_case["report"]).encode()
    monkeypatch.setattr(research_replay, "inspect_producer", slow_producer)
    assert research_replay.replay_research(replay_case["root"]) == replay_case["report"]
    assert observed == [(3600, 1024 * 1024)]


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
def test_historical_reporter_timeout_is_bounded(replay_case: dict,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    def slow_producer(argv, *, timeout_seconds=30, output_limit=1024 * 1024):
        if 3601 > timeout_seconds:
            raise ValueError("producer inspection deadline exceeded")
        pytest.fail("historical replay admitted a producer past its fixed deadline")
    monkeypatch.setattr(research_replay, "inspect_producer", slow_producer)
    monkeypatch.setattr(sys, "argv", ["research_replay", str(replay_case["root"])])
    assert research_replay.main() == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"state": "invalid", "error": "report_replay_timeout"}
    assert captured.err == ""
    with pytest.raises(RecordIntegrityError, match="^report_replay_timeout$"):
        research_replay.replay_research(replay_case["root"])


@pytest.mark.parametrize("replay_case", [True], indirect=True, ids=["historical"])
@pytest.mark.parametrize("command", ["ls-tree", "archive"])
def test_historical_export_timeout_is_bounded(replay_case: dict, command: str,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    execute = research_replay._metadata_command
    observed = []
    def timed_out(argv, **kwargs):
        if list(argv[:2]) == ["git", command]:
            observed.append(kwargs["timeout_seconds"])
            raise subprocess.TimeoutExpired(["private-command-sentinel"], kwargs["timeout_seconds"],
                output=b"private-output-sentinel", stderr=b"private-stderr-sentinel")
        return execute(argv, **kwargs)
    monkeypatch.setattr(research_replay, "_metadata_command", timed_out)
    with pytest.raises(RecordIntegrityError, match="^report_replay_timeout$"):
        research_replay.replay_research(replay_case["root"])
    monkeypatch.setattr(sys, "argv", ["research_replay", str(replay_case["root"])])
    assert research_replay.main() == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"state": "invalid", "error": "report_replay_timeout"}
    assert captured.err == ""
    assert observed == [1800, 1800]


# Definitions an earlier controller recorded: they carry no controller_source_commit and no route, and the controller that
# wrote them is the only one that may read them. The stand-in controller below holds none of the current rules.

STAND_IN = '''"""A controller an earlier build froze; it answers for any definition it is shown."""
from pathlib import Path
from bench.manifest import canonical_json, sha256_text
from bench.trial_records import decode_record_json

def report_research(root):
    raw = decode_record_json((Path(root) / "research.json").read_bytes())
    return {"research_id": sha256_text(canonical_json(raw)), "state": "finished", "exit_code": 0, "controller": "stand-in"}
'''


@pytest.fixture
def old_definition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A repository holding the stand-in controller at one commit, and a run root whose definition names that commit as its
    `initial_baseline` the way every definition recorded before `controller_source_commit` did. The stand-in is added to the
    table of recorded controllers, as the real ones are in `HISTORICAL_CONTROLLERS`."""
    repository = tmp_path / "product"
    (repository / "bench").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    bench = Path(research.__file__).parent
    for name in ("__init__.py", "manifest.py", "trial_records.py"):
        shutil.copyfile(bench / name, repository / "bench" / name)
    (repository / "bench/research.py").write_text(STAND_IN)
    commit = commit_synthetic_corpus(repository)
    root = tmp_path / "run"
    root.mkdir(mode=0o700)
    case = {"repository": repository, "root": root, "commit": commit, "controller": sha256_file(repository / "bench/research.py"),
            "table": set(research_replay.HISTORICAL_CONTROLLERS)}
    monkeypatch.setattr(research_replay, "HISTORICAL_CONTROLLERS", case["table"])
    write_old_definition(case)
    return case


def write_old_definition(case: dict, recorded: bool = True, **changes) -> None:
    record = {"schema": "mdtools.cli-eval/1", "record": "research_spec", "product_root": str(case["repository"]),
              "initial_baseline": case["commit"], "harness_sha256": "1" * 64, "controller_sha256": case["controller"],
              "runtime_sha256": "2" * 64, "policy_sha256": "3" * 64, "cargo": "/not/used",
              "config": {"six": "tasks", "four": "repetitions"}, "preparation_consent": {"old": "shape"}, **changes}
    identity = sha256_text(canonical_json(record))
    for name in ("research.json", "authorization-evidence.json"):
        (case["root"] / name).unlink(missing_ok=True)
    harness._write_private(case["root"] / "research.json", (canonical_json(record) + "\n").encode())
    evidence = {"grant": {"research_id": identity, "max_iterations": 2}, "grant_id": "4" * 64, "launch_authority": False}
    harness._write_private(case["root"] / "authorization-evidence.json", (canonical_json(evidence) + "\n").encode())
    case["identity"] = identity
    if recorded:  # the table lists the controller and commit this legacy definition names
        case["table"].add((record["controller_sha256"], record["initial_baseline"]))


def test_an_old_definition_is_read_by_its_own_controller_without_the_current_policy(old_definition: dict) -> None:
    case = old_definition
    for decode in (research.ResearchSpec.from_dict, lambda raw: research.load_research(case["root"])):
        with pytest.raises(RecordIntegrityError):
            decode(json.loads((case["root"] / "research.json").read_bytes()))
    header = research_replay.read_identity_header(case["root"])
    assert header.source_commit == case["commit"] and header.identity == case["identity"]
    report = research_replay.replay_research(case["root"])
    assert report == {"research_id": case["identity"], "state": "finished", "exit_code": 0, "controller": "stand-in"}
    assert research_replay.verify_saved_report(case["root"], report, controller_sha256=case["controller"]) == report


def test_a_new_definition_that_names_a_controller_commit_is_exported_from_it_and_not_from_the_incumbent(old_definition: dict) -> None:
    case = old_definition
    # A definition from the current controller is not in the table of recorded ones and needs not be: admission binds it.
    write_old_definition(case, recorded=False, initial_baseline="a" * 40, controller_source_commit=case["commit"], route="resource")
    assert research_replay.read_identity_header(case["root"]).source_commit == case["commit"]
    assert research_replay.replay_research(case["root"])["controller"] == "stand-in"
    write_old_definition(case, recorded=False, initial_baseline=case["commit"], controller_source_commit="a" * 40, route="resource")
    with pytest.raises(RecordIntegrityError, match="source commit is unavailable"):
        research_replay.replay_research(case["root"])


@pytest.mark.parametrize("fields", [{"route": "resource"}, {"controller_source_commit": "c" * 40}], ids=["route only", "commit only"])
def test_a_definition_names_its_route_and_its_controller_commit_together_or_not_at_all(old_definition: dict, fields: dict,
                                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    case = old_definition
    monkeypatch.setattr(research_replay, "_export_reporter", lambda *args: pytest.fail("a half-new definition reached source execution"))
    write_old_definition(case, **fields)  # even a recorded controller and commit cannot make half a new definition legacy
    with pytest.raises(RecordIntegrityError, match="together or not at all"):
        research_replay.replay_research(case["root"])


def test_a_legacy_definition_must_name_a_controller_and_commit_that_were_recorded(old_definition: dict,
                                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    case = old_definition
    monkeypatch.setattr(research_replay, "_export_reporter", lambda *args: pytest.fail("an unrecorded controller reached source execution"))
    for changes in ({"controller_sha256": "9" * 64}, {"initial_baseline": "b" * 40}):
        write_old_definition(case, recorded=False, **changes)
        with pytest.raises(RecordIntegrityError, match="never recorded"):
            research_replay.replay_research(case["root"])
    assert (case["controller"], "b" * 40) not in case["table"]  # neither half of a recorded pair is enough alone
    write_old_definition(case)  # the recorded pair is read again
    assert research_replay.read_identity_header(case["root"]).source_commit == case["commit"]


def test_the_table_of_recorded_controllers_is_closed_and_lists_the_confirmation() -> None:
    table = research_replay.HISTORICAL_CONTROLLERS
    assert isinstance(table, frozenset) and len(table) == 15  # fifteen research runs record fourteen pairs; the confirmation is one
    for controller, commit in table:
        research_replay.require_digest(controller, "controller")
        research_replay.require_git_revision(commit)
    assert ("7c70dd5d3fae85f27a0d6a922e498ff8fd51873b4cea62655a8973000b0ecbf6", "1dd35009b4ab8865c2df83f69aedfd12bab0faf6") in table
    assert len({controller for controller, _ in table}) == 5  # four research controllers and the confirmation implementation


def test_a_recorded_controller_hash_that_the_commit_does_not_hold_is_refused(old_definition: dict) -> None:
    case = old_definition
    write_old_definition(case, controller_sha256="9" * 64)
    with pytest.raises(RecordIntegrityError, match="does not contain the frozen controller"):
        research_replay.replay_research(case["root"])


def test_a_reporter_that_answers_for_another_run_is_refused(old_definition: dict) -> None:
    case = old_definition
    repository = case["repository"]
    (repository / "bench/research.py").write_text(STAND_IN.replace('sha256_text(canonical_json(raw))', '"9" * 64'))
    commit = commit_synthetic_corpus(repository)
    write_old_definition(case, initial_baseline=commit, controller_sha256=sha256_file(repository / "bench/research.py"))
    with pytest.raises(RecordIntegrityError, match="research identity differs"):
        research_replay.replay_research(case["root"])


@pytest.mark.parametrize("commit", ["a" * 40, "0" * 40])
def test_a_recorded_commit_that_does_not_exist_is_a_refusal_and_not_a_crash(old_definition: dict, commit: str) -> None:
    case = old_definition
    write_old_definition(case, initial_baseline=commit)
    with pytest.raises(RecordIntegrityError, match="source commit is unavailable"):
        research_replay.replay_research(case["root"])


def test_a_missing_source_repository_is_a_refusal_and_not_a_crash(old_definition: dict, tmp_path: Path) -> None:
    case = old_definition
    write_old_definition(case, product_root=str(tmp_path / "moved"))
    with pytest.raises(RecordIntegrityError, match="source commit is unavailable"):
        research_replay.replay_research(case["root"])


def test_a_commit_without_the_reporter_is_refused(old_definition: dict) -> None:
    case = old_definition
    subprocess.run(["git", "rm", "-q", "bench/research.py"], cwd=case["repository"], check=True)
    commit = commit_synthetic_corpus(case["repository"])
    write_old_definition(case, initial_baseline=commit)
    with pytest.raises(RecordIntegrityError, match="no research reporter"):
        research_replay.replay_research(case["root"])


def test_an_export_that_is_not_regular_files_is_refused_before_anything_runs(old_definition: dict,
        monkeypatch: pytest.MonkeyPatch) -> None:
    case = old_definition
    repository = case["repository"]
    os.symlink("/etc/hosts", repository / "bench/evil.py")
    commit = commit_synthetic_corpus(repository)
    write_old_definition(case, initial_baseline=commit)
    monkeypatch.setattr(research_replay, "inspect_producer", lambda *args, **kwargs: pytest.fail("ran unsafe source"))
    with pytest.raises(RecordIntegrityError, match="regular files"):
        research_replay.replay_research(case["root"])


@pytest.mark.parametrize("change", [
    {"controller_sha256": "xyz"}, {"harness_sha256": 5}, {"product_root": "relative/path"}, {"product_root": "/a/../b"},
    {"product_root": "/"}, {"product_root": ""}, {"initial_baseline": "abc"}, {"initial_baseline": "A" * 40},
    {"controller_source_commit": "abc", "route": "resource"}, {"controller_source_commit": None, "route": "resource"},
    {"controller_source_commit": "abc"}, {"route": "resource"}, {"record": "other"}, {"schema": "other/1"}])
def test_the_identity_header_is_parsed_strictly(old_definition: dict, change: dict,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    case = old_definition
    write_old_definition(case, **change)
    monkeypatch.setattr(research_replay, "_export_reporter", lambda *args: pytest.fail("a bad header reached source execution"))
    with pytest.raises(RecordIntegrityError):
        research_replay.replay_research(case["root"])


@pytest.mark.parametrize("evidence", [
    {"launch_authority": True}, {"extra": 1}, {"grant": [1]}, {"grant": {"research_id": "5" * 64}}, {"grant": {}}])
def test_the_saved_grant_must_name_the_definition_before_any_source_runs(old_definition: dict, evidence: dict,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    case = old_definition
    path = case["root"] / "authorization-evidence.json"
    saved = json.loads(path.read_bytes())
    path.write_text(canonical_json({**saved, **evidence}))
    monkeypatch.setattr(research_replay, "_export_reporter", lambda *args: pytest.fail("a bad grant reached source execution"))
    with pytest.raises(RecordIntegrityError):
        research_replay.replay_research(case["root"])


def test_a_definition_duplicating_a_key_or_through_a_symlink_is_refused(old_definition: dict, tmp_path: Path) -> None:
    case = old_definition
    path = case["root"] / "research.json"
    text = path.read_text()
    path.write_text(text.replace('{"cargo"', '{"cargo":"/other","cargo"', 1))
    with pytest.raises(RecordIntegrityError):
        research_replay.replay_research(case["root"])
    path.write_text(text)
    alias = tmp_path / "alias"
    alias.symlink_to(case["root"], target_is_directory=True)
    with pytest.raises(ValueError):
        research_replay.replay_research(alias)
