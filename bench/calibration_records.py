"""Build the attempt records the decision-rule calibration reads, from saved attempt receipts.

Argument-driven and read-only on the receipts: it takes run roots, reads every attempt result of one phase under them and
writes one record per attempt, in the order of the roots and then of the receipt paths: the task, the cost and the success
of the attempt, the run, repetition and role it belongs to and the sha256 of its receipt file. A research root keeps its
attempts under `iterations/*/<phase>/campaign/attempts`, a confirmation root under `<phase>/campaign/attempts`. A cost is
known only from a complete usage record and a success only from a graded attempt; anything else is null, never filled.

The records file is canonical JSON, so the sha256 of its bytes names exactly the data a calibration read.

    python -I bench/calibration_records.py RUN_ROOT [RUN_ROOT ...] --output RECORDS.json
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys
from typing import Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.manifest import canonical_json
from bench.trial_records import AttemptResult, RecordIntegrityError, decode_record_json

LAYOUTS = ("iterations/*/{phase}/campaign/attempts/*/result.json", "{phase}/campaign/attempts/*/result.json")
PHASES = ("assessment", "canary")


def receipts(root: Path, phase: str) -> list[Path]:
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {PHASES}")
    found = sorted({path for layout in LAYOUTS for path in root.glob(layout.format(phase=phase))})
    if any(path.is_symlink() or not path.is_file() for path in found):
        raise RecordIntegrityError("a receipt must be a regular file")
    return found


def attempt_record(root: Path, path: Path) -> dict[str, object]:
    data = path.read_bytes()
    result = AttemptResult.from_dict(decode_record_json(data))
    known = result.usage.completeness == "complete" and result.usage.estimated_usd is not None
    return {"task": result.key.task_id, "cost": float(result.usage.estimated_usd) if known else None,
            "success": {"pass": True, "fail": False}.get(result.grade.kind), "run": root.name,
            "repetition": result.key.repetition, "role": result.key.condition,
            "receipt_sha256": hashlib.sha256(data).hexdigest()}


def build_records(roots: Sequence[Path], phase: str = "assessment") -> list[dict[str, object]]:
    return [attempt_record(root, path) for root in roots for path in receipts(root, phase)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("roots", nargs="+", type=Path, help="run roots, in the order their records are written")
    parser.add_argument("--phase", choices=PHASES, default="assessment")
    parser.add_argument("--output", type=Path, required=True, help="new file; an existing one is never overwritten")
    args = parser.parse_args(argv)
    found = build_records(args.roots, args.phase)
    if not found:
        raise SystemExit("no attempt receipts found under the roots")
    data = (canonical_json(found) + "\n").encode()
    with args.output.open("xb") as stream:
        stream.write(data)
    print(canonical_json({"records": len(found), "unknown_cost": sum(row["cost"] is None for row in found),
                          "unknown_success": sum(row["success"] is None for row in found),
                          "runs": len({row["run"] for row in found}), "records_sha256": hashlib.sha256(data).hexdigest()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
