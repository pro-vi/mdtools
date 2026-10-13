"""Read-only research replay with the source identity recorded by each run."""
from __future__ import annotations

import argparse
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
from bench.manifest import canonical_json, sha256_file
from bench.trial_records import RecordIntegrityError, decode_record_json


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


def _export_reporter(spec: research.ResearchSpec, destination: Path) -> None:
    repository = Path(spec.product_root)
    listing = _metadata_command(["git", "ls-tree", "-z", spec.initial_baseline + ":bench"],
        cwd=repository, timeout_seconds=REPORT_EXPORT_TIMEOUT_SECONDS).stdout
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
    archive = _metadata_command(["git", "archive", spec.initial_baseline, "--", *paths],
        cwd=repository, timeout_seconds=REPORT_EXPORT_TIMEOUT_SECONDS).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        for member in bundle.getmembers():
            if member.isdir() and member.name == "bench":
                continue
            if not member.isfile() or member.name not in paths:
                raise RecordIntegrityError("unsafe reporter source export")
        bundle.extractall(destination)
    if sha256_file(destination / "bench/research.py") != spec.controller_sha256:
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
        spec = research.load_research(root)
        research._audit_grant(root).assert_scope(spec)
    if (spec.controller_sha256 == sha256_file(research.__file__) and
            spec.harness_sha256 == harness.harness_source_identity()):
        return research.report_research(root)
    with tempfile.TemporaryDirectory(prefix="mdtools_reporter_") as temporary:
        source = Path(temporary).resolve()
        try:
            _export_reporter(spec, source)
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
    if type(report) is not dict or report.get("research_id") != spec.identity:
        raise RecordIntegrityError("replayed report research identity differs")
    return report


def verify_saved_report(root: Path, saved: object, *, controller_sha256: str) -> dict[str, object]:
    """Compare every saved field with a fresh replay under the claimed controller."""
    expected = replay_research(root)
    if controller_sha256 != research.load_research(root).controller_sha256:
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
