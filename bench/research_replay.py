"""Read-only research replay with the source identity recorded by each run.

A saved run is routed before anything validates it: a strictly parsed identity header (which controller, which harness, which
source commit) selects the controller that wrote it, and that controller verifies the whole specification, grant and report. The
current policy is never applied to a run that an earlier controller recorded.

A definition recorded before `controller_source_commit` and `route` existed (a legacy one) names neither, and runs code from the
commit it does name, so it is accepted only for a controller and commit that were actually used: `HISTORICAL_CONTROLLERS`. A
definition from the current controller names both fields together and is bound by admission and by the controller hash check.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import io
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import harness, research
from bench.command_policy import inspect_producer, _metadata_command
from bench.process_lifecycle import ControllerStepTimeout, operation_deadline
from bench.manifest import canonical_json, require_git_revision, sha256_file, sha256_text
from bench.trial_records import SCHEMA, RecordIntegrityError, decode_record_json, require_digest, require_text


# The (controller sha256, source commit) pairs of every definition recorded before `controller_source_commit` existed: the
# fifteen research runs (two of them share a pair), whose reporter is exported from their `initial_baseline`, and the
# confirmation, whose reporter is exported from its `implementation_commit`. The set is closed. A legacy definition, or a
# legacy confirmation, that is not in it is refused before any of its source runs.
HISTORICAL_CONTROLLERS = frozenset((
    ("be97e42feccf83b38d194db0566d46a4f545cd8210afd1b50247b76e5c39cd5a", "7ae01574bfa0e931f00410bc0fa3653d2159d9a4"),
    ("be97e42feccf83b38d194db0566d46a4f545cd8210afd1b50247b76e5c39cd5a", "cdb3dee60461a23e87a29aa7c3aa751383e0753e"),
    ("be97e42feccf83b38d194db0566d46a4f545cd8210afd1b50247b76e5c39cd5a", "6e4788aa2c2accf90cc654036656b50f0f450321"),
    ("be97e42feccf83b38d194db0566d46a4f545cd8210afd1b50247b76e5c39cd5a", "756fbfc31a7416a2439962ea8c6cab29ebfebc74"),
    ("cb5de423ac9e54c99fbe0b4e22b63eee51a2fa36ec7997f1551d010e9c99770b", "3e9b3c1716c846e272e1abe1f33f213b13938906"),
    ("cb5de423ac9e54c99fbe0b4e22b63eee51a2fa36ec7997f1551d010e9c99770b", "eb27af794c3c13385bf81735e6e2d00e21242818"),
    ("cb5de423ac9e54c99fbe0b4e22b63eee51a2fa36ec7997f1551d010e9c99770b", "cb8668acb0540b5e79d352f758705d1374a2ecf8"),
    ("cb5de423ac9e54c99fbe0b4e22b63eee51a2fa36ec7997f1551d010e9c99770b", "6207d79c6a5f736a083c151792d18c42d123d6cb"),
    ("d1276e1f88f0e5f8502dcc16deb7888687e82aa9ba781315d8b7d7e17ee467e4", "25d0412fe91243d5c7d911885aa48ace3f859f48"),
    ("d1276e1f88f0e5f8502dcc16deb7888687e82aa9ba781315d8b7d7e17ee467e4", "f1a673c0de36a3d4be5be3fd1ecafae1af42c4f3"),
    ("d1276e1f88f0e5f8502dcc16deb7888687e82aa9ba781315d8b7d7e17ee467e4", "287da9756201c3144635d27c713f53f556b3cc13"),
    ("badf807dd50c661ccfa5c1c8c7537167083a96e603b53c404ea15eddb52f638c", "1aa8cb26307c7b718bdeb47438f40e9f7b2d9d91"),
    ("badf807dd50c661ccfa5c1c8c7537167083a96e603b53c404ea15eddb52f638c", "62de5a12e658f7b2dc0cbd16b0296581ef99d0ec"),
    ("badf807dd50c661ccfa5c1c8c7537167083a96e603b53c404ea15eddb52f638c", "d72f1993a95350db80353f95c76a1fb3fa6f9282"),
    ("7c70dd5d3fae85f27a0d6a922e498ff8fd51873b4cea62655a8973000b0ecbf6", "1dd35009b4ab8865c2df83f69aedfd12bab0faf6"),
))
DEPENDENCY_MODULES = frozenset(("tomli", "markdown_it", "mdurl", "pytest", "exceptiongroup",
    "iniconfig", "packaging", "pluggy", "pygments", "typing_extensions"))
HISTORICAL_REPORT_TIMEOUT_SECONDS = 3600
REPORT_EXPORT_TIMEOUT_SECONDS = 1800


class ReporterTimeoutError(RecordIntegrityError):
    """A fixed reason that never includes a child command or captured output."""
    def __init__(self) -> None:
        super().__init__("report_replay_timeout")


class ReporterDependencyError(RecordIntegrityError):
    """A fixed public module label, never the child exception's private text."""
    def __init__(self, module: object) -> None:
        self.module = module if isinstance(module, str) and module in DEPENDENCY_MODULES else "unknown"
        super().__init__("isolated reporter missing module: " + self.module)


@dataclass(frozen=True)
class IdentityHeader:
    """The fields of a saved definition that pick its controller, and nothing else about it.

    `source_commit` is the commit that holds the controller sources: `controller_source_commit` for a definition that
    names one, otherwise (a legacy definition, which must be a recorded one) the `initial_baseline` an earlier controller
    exported its reporter from.
    """
    identity: str
    product_root: str
    controller_sha256: str
    harness_sha256: str
    source_commit: str


def read_identity_header(root: Path) -> IdentityHeader:
    """Parse the header strictly from the saved definition and bind it to the saved grant, with no policy applied."""
    raw = research.read_record(root, "research.json")
    if type(raw) is not dict or raw.get("record") != "research_spec" or raw.get("schema") != SCHEMA:
        raise RecordIntegrityError("unknown research definition")
    for name in ("controller_sha256", "harness_sha256"):
        require_digest(raw.get(name), "research identity")
    require_text(raw.get("product_root"), "research location")
    location = Path(raw["product_root"])
    if not location.is_absolute() or ".." in location.parts or raw["product_root"] == "/":
        raise RecordIntegrityError("research requires safe absolute locations")
    if ("route" in raw) != ("controller_source_commit" in raw):
        raise RecordIntegrityError("a definition names its route and its controller source commit together or not at all")
    legacy = "route" not in raw
    commit = raw.get("initial_baseline") if legacy else raw["controller_source_commit"]
    require_git_revision(commit)
    if legacy and (raw["controller_sha256"], commit) not in HISTORICAL_CONTROLLERS:
        raise RecordIntegrityError("a legacy definition names a controller that was never recorded")
    identity = sha256_text(canonical_json(raw))
    authorization = research.read_record(root, "authorization-evidence.json")
    if (type(authorization) is not dict or set(authorization) != {"grant", "grant_id", "launch_authority"} or
            authorization["launch_authority"] is not False):
        raise RecordIntegrityError("invalid research authorization evidence")
    if type(authorization["grant"]) is not dict or authorization["grant"].get("research_id") != identity:
        raise RecordIntegrityError("research grant identity or allocation mismatch")
    return IdentityHeader(identity, raw["product_root"], raw["controller_sha256"], raw["harness_sha256"], commit)


def _export_reporter(header: IdentityHeader, destination: Path) -> None:
    repository = Path(header.product_root)
    try:
        listing = _metadata_command(["git", "ls-tree", "-z", header.source_commit + ":bench"],
            cwd=repository, timeout_seconds=REPORT_EXPORT_TIMEOUT_SECONDS).stdout
    except (subprocess.CalledProcessError, OSError):
        raise RecordIntegrityError("recorded source commit is unavailable") from None
    paths = []
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        if name.endswith(b".py") or name == b"requirements.lock":
            if metadata.split()[0] not in (b"100644", b"100755") or b"/" in name:
                raise RecordIntegrityError("reporter source must contain regular files")
            paths.append("bench/" + name.decode("utf-8"))
    if "bench/research.py" not in paths:
        raise RecordIntegrityError("recorded source has no research reporter")
    try:
        archive = _metadata_command(["git", "archive", header.source_commit, "--", *paths],
            cwd=repository, timeout_seconds=REPORT_EXPORT_TIMEOUT_SECONDS).stdout
    except (subprocess.CalledProcessError, OSError):
        raise RecordIntegrityError("recorded source commit is unavailable") from None
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        for member in bundle.getmembers():
            if member.isdir() and member.name == "bench":
                continue
            if not member.isfile() or member.name not in paths:
                raise RecordIntegrityError("unsafe reporter source export")
        bundle.extractall(destination)
    if sha256_file(destination / "bench/research.py") != header.controller_sha256:
        raise RecordIntegrityError("recorded commit does not contain the frozen controller")


def replay_research(root: Path) -> dict[str, object]:
    """Recompute receipts; never substitute a cached report or grant new authority."""
    try:
        with operation_deadline("report", HISTORICAL_REPORT_TIMEOUT_SECONDS):
            return _replay_research(root)
    except ControllerStepTimeout:
        raise ReporterTimeoutError() from None


def _replay_research(root: Path) -> dict[str, object]:
    with research._locked(root) as root:
        header = read_identity_header(root)
    if (header.controller_sha256 == sha256_file(research.__file__) and
            header.harness_sha256 == harness.harness_source_identity()):
        return research.report_research(root)
    with tempfile.TemporaryDirectory(prefix="mdtools_reporter_") as temporary:
        source = Path(temporary).resolve()
        try:
            _export_reporter(header, source)
        except subprocess.TimeoutExpired:
            raise ReporterTimeoutError() from None
        program = f"""import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
try:
    from bench import research
    from bench.manifest import canonical_json
    print(canonical_json(research.report_research(Path(sys.argv[2]))))
except ModuleNotFoundError as error:
    module = error.name if error.name in {sorted(DEPENDENCY_MODULES)!r} else 'unknown'
    print(json.dumps({{'replay_error': 'missing_dependency', 'module': module}}))
"""
        try:
            raw = inspect_producer([sys.executable, "-I", "-B", "-c", program, str(source), str(root)],
                                   timeout_seconds=HISTORICAL_REPORT_TIMEOUT_SECONDS)
            report = decode_record_json(raw)
        except (OSError, ValueError) as error:
            if isinstance(error, ValueError) and str(error) == "producer inspection deadline exceeded":
                raise ReporterTimeoutError() from None
            raise RecordIntegrityError("frozen research reporter refused replay") from error
    if type(report) is dict and report.get("replay_error") == "missing_dependency":
        raise ReporterDependencyError(report.get("module"))
    if type(report) is not dict or report.get("research_id") != header.identity:
        raise RecordIntegrityError("replayed report research identity differs")
    return report


def verify_saved_report(root: Path, saved: object, *, controller_sha256: str) -> dict[str, object]:
    """Compare every saved field with a fresh replay under the claimed controller."""
    expected = replay_research(root)
    with research._locked(root) as locked:
        frozen = read_identity_header(locked).controller_sha256
    if controller_sha256 != frozen:
        raise RecordIntegrityError("claimed controller differs from the frozen report identity")
    if canonical_json(saved) != canonical_json(expected):
        raise RecordIntegrityError("saved report differs from fresh identity-bound replay")
    return expected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--saved-report", type=Path)
    parser.add_argument("--controller-sha256")
    args = parser.parse_args()
    if bool(args.saved_report) != bool(args.controller_sha256):
        parser.error("--saved-report and --controller-sha256 must be supplied together")
    try:
        if args.saved_report:
            saved = decode_record_json(args.saved_report.read_bytes())
            report = verify_saved_report(args.root, saved, controller_sha256=args.controller_sha256)
        else:
            report = replay_research(args.root)
    except ReporterTimeoutError:
        print(canonical_json({"state": "invalid", "error": "report_replay_timeout"}))
        return 2
    except ReporterDependencyError as error:
        print(canonical_json({"state": "invalid", "error": "missing_dependency", "module": error.module}))
        return 2
    except (OSError, ValueError, subprocess.SubprocessError, RecordIntegrityError):
        print(canonical_json({"state": "invalid", "error": "research replay refused"}))
        return 2
    print(canonical_json(report))
    return int(report.get("exit_code", 0))


if __name__ == "__main__":
    raise SystemExit(main())
