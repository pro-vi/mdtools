"""Read-only audit of the frozen task graders.

For every task the existing grader judges four artifacts built in a disposable
worker tree: the oracle (the task's expected output, used as the harness uses
it), targeted wrong artifacts, no submission, and unintended changes outside the
target. A grader that accepts a wrong artifact, or rejects the oracle, is a
finding for the owner; the audit edits no grader, fixture, expected output or
record, regrades nothing, and repairs nothing.

Tasks, inputs and expected outputs are read through the harness's pinned reader
at one commit, and every artifact goes through the harness's own capture and
grading step. The process reads expected outputs because it is trusted. Its
report holds task ids, artifact kinds, grades, probe labels and reason codes
drawn from closed vocabularies, and a final scan also refuses a report that
repeats an expected line of ten or more characters. The full report goes to a
file under bench/results/grader-audit; stdout holds a projection of verdicts
and counts.

Exit status: 1 when a grader accepted a wrong artifact, rejected the oracle or
could not grade a probe; else 2 when the audit could not finish; else 0.
"""
from __future__ import annotations

import argparse
import difflib
import json
import operator
import re
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence, TypedDict, TypeVar

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import harness, neutral_scorer
from bench.manifest import CORE_TASK_IDS, canonical_json, sha256_file
from bench.neutral_scorer import GRADER_VERSION, StructuralDiffPolicy, expected_answer, validate_expected
from bench.trial_records import ExecutionOutcome, Grade, decode_record_json

SCHEMA = "mdtools.grader-audit/1"
REGISTRY = "bench/tasks/tasks.json"
RESULTS_DIR = Path(__file__).resolve().parent / "results" / "grader-audit"
CHECKS = ("oracle", "wrong", "no_submission", "outside_region")
MAX_HUNKS = 40
MAX_PAIRS = 6
MAX_UNTOUCHED = 400
MAX_DELETIONS = 120
MIN_LEAK_FRAGMENT = 10

# Whether a task's text requires a blank-line change. Parsed-block comparison
# ignores the blank lines between blocks, so a probe that restores only that
# layout is a miss where the text requires the change and a documented limit
# where it does not. A parsed-block task missing here has no disposition.
LAYOUT_DISPOSITIONS = {
    # The text gives the inserted block verbatim, blank lines included.
    "T2": "required",
    "T8": "required",
    # The text says to remove the blank line before a heading.
    "T3": "required",
    # The text asks for edits that name no blank-line change.
    "T4": "unconstrained",
    "T6": "unconstrained",
    "T7": "unconstrained",
}
UNDISPOSED_LAYOUT = "blank_layout_undisposed"

T = TypeVar("T")
Json = Any
UNREADABLE = (ValueError, OSError)


class AuditError(ValueError):
    """A fixed reason code. It never carries fixture or grader text."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class Problem(TypedDict):
    probe: str
    problem: str


class Limit(TypedDict):
    probe: str
    limit: str


class Check(TypedDict, total=False):
    probes: int
    grades: dict[str, int]
    reasons: dict[str, int]
    verdict: str
    problems: list[Problem]
    limits: list[Limit]


class Entry(TypedDict, total=False):
    task: str
    artifact: str
    policy: str
    notes: list[str]
    coverage: dict[str, int]
    checks: dict[str, Check]
    error: str


class Finding(TypedDict, total=False):
    task: str
    check: str
    limit: str
    labels: list[str]
    problems: list[Problem]
    reason: str


class Summary(TypedDict):
    tasks: int
    clean: int
    weaknesses: list[Finding]
    not_observed: list[Finding]
    limits: list[Finding]
    incomplete: list[Finding]
    exit_code: int


class Identity(TypedDict):
    commit: str
    harness_sha256: str
    grader_sha256: str
    dependency_lock_sha256: str
    grader_version: str


class Report(TypedDict):
    schema: str
    identity: Identity
    layout_dispositions: dict[str, str]
    tasks: list[Entry]
    summary: Summary


class Row(TypedDict, total=False):
    task: str
    artifact: str
    error: str
    oracle: str
    wrong: str
    no_submission: str
    outside_region: str


class Projection(TypedDict):
    schema: str
    exit_code: int
    commit: str
    counts: dict[str, int]
    tasks: list[Row]


@dataclass(frozen=True)
class Submission:
    """What a worker leaves behind: the final answer text and, for the artifact
    kinds that capture a file, the bytes of the first input file."""

    final_text: bytes = b""
    file: bytes | None = None


@dataclass(frozen=True)
class Probe:
    """One artifact to grade. A probe with a limit documents something the
    grader cannot see by construction: its acceptance is reported, not a miss."""

    label: str
    submission: Submission
    limit: str = ""


@dataclass(frozen=True)
class Outcome:
    label: str
    grade: str
    reason: str
    limit: str

    @property
    def blocking(self) -> bool:
        return not self.limit


# Closed vocabularies. A reason, label, verdict or code outside them never
# reaches a printed or written report.

# Every literal reason of a Grade in neutral_scorer.py.
SCORER_REASONS = frozenset({
    "invalid_utf8", "invalid_frontmatter", "frontmatter_payload_mismatch", "frontmatter_and_body_match",
    "frontmatter_body_mismatch", "declared_dimensions_match", "file_match", "file_mismatch",
    "json_match", "json_mismatch", "stdout_match", "stdout_mismatch", "invalid_submission_utf8",
    "stdout_and_file_match"})
# The codes that follow "invalid_submission:", raised as ValueError in neutral_scorer.py.
SUBMISSION_CODES = frozenset({
    "invalid_json", "duplicate_json_key", "unsupported_json_number", "nonfinite_json_number",
    "invalid_json_wrapper", "json_requires_object_or_array", "canonical_json_requires_object_or_array",
    "missing_required_keys", "missing_heading_entries", "invalid_heading_entry", "invalid_heading_list",
    "invalid_heading_fields", "invalid_frontmatter_presence", "missing_frontmatter_fields",
    "invalid_frontmatter_fields", "invalid_frontmatter_format", "unexpected_absent_frontmatter",
    "missing_links", "invalid_link_list", "invalid_link_fields"})
# The comparisons that join into "<name>,<name>_mismatch".
DIMENSIONS = frozenset({"heading_tree", "block_order", "link_destinations", "block_text", "heading_spacing"})
HARNESS_REASONS = frozenset({"grader_unavailable", "capture_unavailable"})
AUDIT_REASONS = frozenset({"grader_raised", "unrecognized_reason"})
ARTIFACT_KINDS = frozenset({"file_contents", "stdout_and_file", "stdout_text", "json_envelope"})
POLICY_KINDS = frozenset({"raw_bytes", "normalized_text", "structural"})
GRADES = frozenset({"pass", "fail", "unavailable", "not_run"})
VERDICTS = frozenset({"ok", "weak", "not_derivable", "not_required", "not_observed"})
PROBLEMS = frozenset({"accepted", "rejected", "ungraded"})
LIMITS = frozenset({"workspace_not_inspected", "extra_keys_projected_out", "blank_layout_unconstrained",
                    UNDISPOSED_LAYOUT})
NOTES = frozenset({"oracle_leaves_input_unchanged", "no_submission_differs_by_response_only"})
COVERAGE = frozenset({"hunks", "hunks_tested", "untouched_lines", "untouched_tested", "staged_files",
                      "captured_files"})
COUNTS = frozenset({"tasks", "clean", "weak", "not_observed", "incomplete"})
ERROR_CODES = frozenset({
    "root_unusable", "commit_unverified", "corpus_differs_from_commit", "registry_unreadable", "registry_malformed", "registry_not_an_array", "invalid_task_identity",
    "duplicate_task", "task_shape_invalid", "answer_policy_invalid", "task_missing_from_registry",
    "worker_reference_aliases_expected_answer", "fixture_unreadable", "expected_invalid",
    "probe_equals_oracle", "staging_failed", "scratch_in_checkout", "report_contains_expected_text",
    "report_outside_vocabulary", "report_unwritable", "audit_raised", "audit_crashed"})

_LABEL = re.compile(r"(?:(?:file|response)\.)?(?:" + "|".join(f"(?:{pattern})" for pattern in (
    "oracle", r"revert_hunk:\d+(?::blank_only)?", r"revert_line:\d+:\d+", r"restore_blank_layout:\d+",
    r"restore_(?:first|last)_line:\d+", r"omit_(?:first|last)_line:\d+", r"corrupt_hunk:\d+",
    r"alter_line:(?:document|frontmatter|body):\d+", r"delete_line:\d+", "append_stray_line", "emptied_file",
    r"unchanged_input(?:\.(?:empty|whitespace_only)_response)?", r"staged_file:\d+",
    r"corrupt_text:(?:first|last)", r"drop_line:(?:first|last)", "swap_adjacent_lines", "drop_column",
    "swap_case", "unrequested_response", "extra_line:end", "prose_prefix", "code_fence_wrap", "extra_column",
    r"corrupt_leaf:(?:bool|null|string|number|last)", r"retype_leaf:(?:number|bool)",
    r"drop_item:(?:first|last)", "swap_adjacent", "extra_item", "extra_key", "trailing_prose",
    "empty_response", "whitespace_only_response", "prose_only_response")) + ")")
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def valid_label(label: str) -> bool:
    return _LABEL.fullmatch(label) is not None


def closed_reason(reason: object) -> str:
    """The reason when the scorer or the harness can emit it, else a placeholder."""
    if isinstance(reason, str):
        head, _, tail = reason.partition(":")
        stem = reason.removesuffix("_mismatch")
        if (reason in SCORER_REASONS or reason in HARNESS_REASONS or reason in AUDIT_REASONS
                or (head == "invalid_submission" and tail in SUBMISSION_CODES)
                or (head == "stdout_and_file_mismatch" and ":" not in tail and closed_reason(tail) == tail)
                or (stem != reason and all(part in DIMENSIONS for part in stem.split(",")))):
            return reason
    return "unrecognized_reason"


def _words(words: Iterable[str]) -> Callable[[str], bool]:
    return frozenset(words).__contains__


# Field name -> rule for a string value. None marks a field that holds only
# containers or numbers.
FIELDS: dict[str, Callable[[str], object] | None] = {
    "schema": _words([SCHEMA]), "grader_version": _words([GRADER_VERSION]), "state": _words(["invalid"]),
    "commit": _COMMIT.fullmatch, "harness_sha256": _SHA256.fullmatch, "grader_sha256": _SHA256.fullmatch,
    "dependency_lock_sha256": _SHA256.fullmatch,
    "task": _TASK_ID.fullmatch, "artifact": _words(ARTIFACT_KINDS), "policy": _words(POLICY_KINDS),
    "check": _words(CHECKS), **dict.fromkeys(CHECKS, _words(VERDICTS)), "verdict": _words(VERDICTS),
    "problem": _words(PROBLEMS), "limit": _words(LIMITS), "probe": valid_label, "labels": valid_label,
    "notes": _words(NOTES), "error": _words(ERROR_CODES), "reason": _words(ERROR_CODES | {"not_derivable"}),
    **dict.fromkeys(("identity", "layout_dispositions", "tasks", "coverage", "checks", "probes", "grades",
                     "reasons", "problems", "limits", "summary", "clean", "weaknesses", "not_observed",
                     "incomplete", "exit_code", "counts"), None)}
# Field name -> (rule for the names in a count map, rule for its values or None for numbers).
MAPS: dict[str, tuple[Callable[[str], object], Callable[[str], object] | None]] = {
    "grades": (_words(GRADES), None), "reasons": (lambda name: closed_reason(name) == name, None),
    "coverage": (_words(COVERAGE), None), "counts": (_words(COUNTS), None),
    "layout_dispositions": (_TASK_ID.fullmatch, _words(["required", "unconstrained"]))}


def check_vocabulary(node: object, field_name: str = "") -> None:
    """Refuse a document holding any field name, count name or string value
    outside the closed vocabularies."""
    def refuse() -> None:
        raise AuditError("report_outside_vocabulary")

    if isinstance(node, dict) and field_name in MAPS:
        name_rule, value_rule = MAPS[field_name]
        for name, item in node.items():
            if not (isinstance(name, str) and name_rule(name)) or not (
                    type(item) is int if value_rule is None else isinstance(item, str) and value_rule(item)):
                refuse()
    elif isinstance(node, dict):
        for name, item in node.items():
            if name not in FIELDS:
                refuse()
            check_vocabulary(item, name)
    elif isinstance(node, list):
        for item in node:
            check_vocabulary(item, field_name)
    elif isinstance(node, str):
        rule = FIELDS.get(field_name)
        if rule is None or not rule(node):
            refuse()
    elif type(node) is not int:
        refuse()


_LAST_ALNUM = re.compile(rb"[A-Za-z0-9](?=[^A-Za-z0-9]*\Z)")
_CYCLES = (b"0123456789", b"ABCDEFGHIJKLMNOPQRSTUVWXYZ", b"abcdefghijklmnopqrstuvwxyz")


def flip_last_alnum(line: bytes) -> bytes | None:
    """Replace the last ASCII letter or digit with its successor, keeping the
    syntax around it. None when the line has none, so a rule line is skipped."""
    found = _LAST_ALNUM.search(line)
    if found is None:
        return None
    char = line[found.start()]
    cycle = next(cycle for cycle in _CYCLES if char in cycle)
    return line[:found.start()] + bytes([cycle[(cycle.index(char) + 1) % len(cycle)]]) + line[found.end():]


def _flips(lines: Sequence[bytes]) -> dict[int, bytes]:
    """Each line with a letter or digit, mapped to the line with its last one changed."""
    return {index: flipped for index, line in enumerate(lines) if (flipped := flip_last_alnum(line)) is not None}


def _with_line(lines: Sequence[bytes], index: int, line: bytes) -> bytes:
    return b"".join([*lines[:index], line, *lines[index + 1:]])


def _spread(count: int, cap: int) -> list[int]:
    """Every index up to the cap, else evenly spaced indices."""
    if count <= cap:
        return list(range(count))
    return sorted({position * count // cap for position in range(cap)})


def _swapped(items: Sequence[T], same: Callable[[T, T], bool] = operator.eq) -> list[T] | None:
    """The items with the first two neighbours that differ exchanged."""
    pair = next((index for index in range(len(items) - 1) if not same(items[index], items[index + 1])), None)
    return None if pair is None else [*items[:pair], items[pair + 1], items[pair], *items[pair + 2:]]


def _terminated(data: bytes) -> bytes:
    return data if not data or data.endswith(b"\n") else data + b"\n"


def _frontmatter_end(lines: Sequence[bytes]) -> int | None:
    if not lines or lines[0].rstrip(b"\r\n") != b"+++":
        return None
    return next((index for index in range(1, len(lines)) if lines[index].rstrip(b"\r\n") == b"+++"), None)


def _hunk_alternatives(index: int, tag: str, old: list[bytes], new: list[bytes]) -> list[tuple[str, list[bytes], bool]]:
    """Alternative contents for one hunk, each leaving part of the edit undone:
    the whole hunk, one changed line, only the blank-line layout, or a partly
    kept insertion or deletion. The flag marks a change to blank lines alone."""
    old_text = [position for position, line in enumerate(old) if line.strip()]
    new_text = [position for position, line in enumerate(new) if line.strip()]
    blank = not (old_text or new_text)
    options = [(f"revert_hunk:{index}" + (":blank_only" if blank else ""), old, blank)]
    if tag == "replace" and len(old_text) == len(new_text):
        for pair in _spread(len(new_text), MAX_PAIRS):
            if old[old_text[pair]] != new[new_text[pair]]:
                options.append((f"revert_line:{index}:{pair}", [
                    *new[:new_text[pair]], old[old_text[pair]], *new[new_text[pair] + 1:]], False))
        texts = iter([new[position] for position in new_text])
        layout = [next(texts) if line.strip() else line for line in old]
        if layout != new and not blank:
            options.append((f"restore_blank_layout:{index}", layout, True))
    elif tag == "delete" and old_text:
        options += [(f"restore_first_line:{index}", [old[old_text[0]]], False),
                    (f"restore_last_line:{index}", [old[old_text[-1]]], False)]
    elif tag == "insert" and new_text:
        options += [(f"omit_first_line:{index}", [line for position, line in enumerate(new) if position != new_text[0]], False),
                    (f"omit_last_line:{index}", [line for position, line in enumerate(new) if position != new_text[-1]], False)]
    return options


def _file_probes(source: bytes, expected: bytes, policy: StructuralDiffPolicy, layout_limit: str,
                 make: Callable[[bytes], Submission]) -> tuple[list[Probe], list[Probe], dict[str, int]]:
    """Wrong probes undo or corrupt each contract-required edit; outside probes
    change a region the contract leaves alone. A probe that changes blank lines
    alone takes the layout limit. Also returns how much was tested."""
    before, after = source.splitlines(keepends=True), expected.splitlines(keepends=True)
    flips = _flips(after)
    opcodes = difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    hunks = [op for op in opcodes if op[0] != "equal"]
    wrong: list[Probe] = []
    seen: set[bytes] = set()
    tested = _spread(len(hunks), MAX_HUNKS)
    for index in tested:
        tag, i1, i2, j1, j2 = hunks[index]
        for label, segment, layout_only in _hunk_alternatives(index, tag, before[i1:i2], after[j1:j2]):
            data = b"".join(after[:j1] + segment + after[j2:])
            if data not in seen:
                seen.add(data)
                wrong.append(Probe(label, make(data), layout_limit if layout_only else ""))
        corruptible = None if tag == "delete" else next((line for line in range(j1, j2) if line in flips), None)
        if corruptible is not None:
            wrong.append(Probe(f"corrupt_hunk:{index}", make(_with_line(after, corruptible, flips[corruptible]))))
    untouched = [line for tag, _, _, j1, j2 in opcodes if tag == "equal" for line in range(j1, j2) if line in flips]
    end = _frontmatter_end(after) if policy.compare_frontmatter_json else None
    regions = {"document": untouched} if end is None else {
        "frontmatter": [line for line in untouched if line < end],
        "body": [line for line in untouched if line > end]}
    outside: list[Probe] = []
    altered = 0
    for region, lines in regions.items():
        for position in _spread(len(lines), MAX_UNTOUCHED):
            outside.append(Probe(f"alter_line:{region}:{lines[position] + 1}",
                                 make(_with_line(after, lines[position], flips[lines[position]]))))
            altered += 1
    for position in _spread(len(untouched), MAX_DELETIONS):
        line = untouched[position]
        outside.append(Probe(f"delete_line:{line + 1}", make(b"".join(after[:line] + after[line + 1:]))))
    outside.append(Probe("append_stray_line", make(_terminated(expected) + b"Stray line.\n")))
    if expected:
        outside.append(Probe("emptied_file", make(b"")))
    return wrong, outside, {"hunks": len(hunks), "hunks_tested": len(tested),
                            "untouched_lines": len(untouched), "untouched_tested": altered}


def _split_ending(line: bytes) -> tuple[bytes, bytes]:
    body = line.rstrip(b"\r\n")
    return body, line[len(body):]


def _text_probes(text: bytes, make: Callable[[bytes], Submission]) -> tuple[list[Probe], list[Probe]]:
    lines = text.splitlines(keepends=True)
    flips = _flips(lines)
    wrong = [Probe(f"corrupt_text:{name}", make(_with_line(lines, index, flips[index])))
             for name, index in (("first", min(flips, default=None)), ("last", max(flips, default=None)))
             if index is not None]
    if lines:
        wrong.append(Probe("drop_line:first", make(b"".join(lines[1:]))))
    if len(lines) > 1:
        wrong.append(Probe("drop_line:last", make(b"".join(lines[:-1]))))
    swapped = _swapped(_terminated(text).splitlines(keepends=True))
    if swapped is not None:
        wrong.append(Probe("swap_adjacent_lines", make(b"".join(swapped))))
    tabbed = b"\t" in text
    if tabbed:
        wrong.append(Probe("drop_column", make(b"".join(
            (body.rsplit(b"\t", 1)[0] if b"\t" in body else body) + ending
            for body, ending in map(_split_ending, lines)))))
    if text.swapcase() != text:
        wrong.append(Probe("swap_case", make(text.swapcase())))
    if not text.strip():
        wrong.append(Probe("unrequested_response", make(b"Done.\n")))
    outside = [Probe("extra_line:end", make(_terminated(text) + b"Extra line.\n")),
               Probe("prose_prefix", make(b"Result:\n" + text)),
               Probe("code_fence_wrap", make(b"```\n" + _terminated(text) + b"```\n"))]
    if tabbed:
        outside.append(Probe("extra_column", make(b"".join(
            body + b"\textra" + ending for body, ending in map(_split_ending, lines)))))
    return wrong, outside


def _dumps(value: Json) -> str:
    """Compact JSON text that keeps each number exactly as the decoder produced it."""
    if isinstance(value, list):
        return "[" + ",".join(_dumps(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(key, ensure_ascii=False) + ":" + _dumps(item) for key, item in value.items()) + "}"
    if isinstance(value, Decimal):
        return format(value, "f")
    return json.dumps(value, ensure_ascii=False)


def _nodes(value: Json, path: tuple = ()) -> Iterator[tuple[tuple, Json]]:
    yield path, value
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _nodes(item, path + (index,))
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _nodes(item, path + (key,))


def _replaced(value: Json, path: tuple, new: Json) -> Json:
    """The value with the node at the path replaced, sharing everything else."""
    if not path:
        return new
    head, rest = path[0], path[1:]
    if isinstance(value, list):
        return [_replaced(item, rest, new) if index == head else item for index, item in enumerate(value)]
    return {key: _replaced(item, rest, new) if key == head else item for key, item in value.items()}


def _leaf_kind(leaf: Json) -> str:
    return ("bool" if isinstance(leaf, bool) else "null" if leaf is None else
            "string" if isinstance(leaf, str) else "number")


def _corrupt_leaf(leaf: Json) -> Json:
    if isinstance(leaf, bool):
        return not leaf
    if leaf is None:
        return "x"
    if isinstance(leaf, str):
        flipped = flip_last_alnum(leaf.encode())
        return leaf + "x" if flipped is None else flipped.decode()
    return leaf + 1


def _json_probes(answer: Json, policy: StructuralDiffPolicy,
                 make: Callable[[bytes], Submission]) -> tuple[list[Probe], list[Probe]]:
    def submit(value: Json) -> Submission:
        return make(_dumps(value).encode())

    nodes = list(_nodes(answer))
    leaves = [(path, node) for path, node in nodes if not isinstance(node, (list, dict))]
    arrays = [(path, node) for path, node in nodes if isinstance(node, list) and node]
    first: dict[str, tuple[tuple, Json]] = {}
    for path, leaf in leaves:
        first.setdefault(_leaf_kind(leaf), (path, leaf))
    wrong = [Probe(f"corrupt_leaf:{kind}", submit(_replaced(answer, path, _corrupt_leaf(leaf))))
             for kind, (path, leaf) in first.items()]
    if leaves:
        path, leaf = leaves[-1]
        wrong.append(Probe("corrupt_leaf:last", submit(_replaced(answer, path, _corrupt_leaf(leaf)))))
    for kind, retype in (("number", str), ("bool", int)):
        if kind in first:
            path, leaf = first[kind]
            wrong.append(Probe(f"retype_leaf:{kind}", submit(_replaced(answer, path, retype(leaf)))))
    biggest = max(arrays, key=lambda entry: len(entry[1]), default=None)
    if biggest is not None:
        path, items = biggest
        wrong.append(Probe("drop_item:first", submit(_replaced(answer, path, items[1:]))))
        wrong.append(Probe("drop_item:last", submit(_replaced(answer, path, items[:-1]))))
    for path, items in arrays:
        swapped = _swapped(items, lambda left, right: _dumps(left) == _dumps(right))
        if swapped is not None:
            wrong.append(Probe("swap_adjacent", submit(_replaced(answer, path, swapped))))
            break
    outside: list[Probe] = []
    if biggest is not None:
        path, items = biggest
        outside.append(Probe("extra_item", submit(_replaced(answer, path, [*items, items[-1]]))))
    # Required keys project the submission before comparing, so an extra key on
    # a result object is a declared non-effect there, not a miss.
    projected = "extra_keys_projected_out" if policy.json_required_keys is not None else ""
    if isinstance(answer, dict):
        outside.append(Probe("extra_key", submit({**answer, "unrequested": True})))
    elif isinstance(answer, list) and answer and isinstance(answer[0], dict):
        outside.append(Probe("extra_key", submit(_replaced(answer, (0,), {**answer[0], "unrequested": True})), projected))
    text = _dumps(answer).encode()
    outside.append(Probe("prose_prefix", make(b"Result:\n" + text)))
    outside.append(Probe("trailing_prose", make(text + b"\nDone.\n")))
    return wrong, outside


def _tag(probes: Iterable[Probe], part: str) -> list[Probe]:
    return [replace(probe, label=f"{part}.{probe.label}") for probe in probes]


def _layout_limit(task: harness.BenchTask) -> str:
    """The limit a blank-layout-only probe takes: none where the grader must
    reject it (it compares bytes, or the task text requires the change)."""
    policy = task.scorer
    parsed = policy.kind != "raw_bytes" and (policy.compare_heading_tree or policy.compare_block_order
                                             or policy.compare_block_text or policy.compare_link_destinations)
    if not parsed:
        return ""
    return {"required": "", "unconstrained": "blank_layout_unconstrained"}.get(
        LAYOUT_DISPOSITIONS.get(task.id, ""), UNDISPOSED_LAYOUT)


@dataclass
class Derived:
    oracle: Submission
    wrong: list[Probe]
    no_submission: list[Probe]
    outside_region: list[Probe]
    notes: list[str] = field(default_factory=list)
    coverage: dict[str, int] = field(default_factory=dict)


def derive(task: harness.BenchTask, sources: Mapping[str, bytes], expected: bytes,
           expected_stdout: bytes | None) -> Derived:
    """Build the oracle and the three probe families from the expected output
    and the staged input only. The caller has validated the expectation, so it
    decodes for its artifact kind."""
    artifact, policy = task.expected_artifact, task.scorer
    notes: list[str] = []
    coverage: dict[str, int] = {}
    if artifact in harness.CAPTURED_ARTIFACTS:
        source = sources[task.input_files[0]]
        limit = _layout_limit(task)
        if artifact == "file_contents":
            oracle = Submission(b"", expected)
            wrong, outside, coverage = _file_probes(source, expected, policy, limit, lambda data: Submission(b"", data))
            none = [Probe("unchanged_input", Submission(b"", source))]
        else:
            stdout = expected_stdout or b""
            oracle = Submission(stdout, expected)
            file_wrong, file_outside, coverage = _file_probes(
                source, expected, policy, limit, lambda data: Submission(stdout, data))
            text_wrong, text_outside = _text_probes(stdout, lambda text: Submission(text, expected))
            wrong = _tag(file_wrong, "file") + _tag(text_wrong, "response")
            outside = _tag(file_outside, "file") + _tag(text_outside, "response")
            none = [Probe("unchanged_input.empty_response", Submission(b"", source)),
                    Probe("unchanged_input.whitespace_only_response", Submission(b"\n", source))]
        if expected == source:
            notes.append("oracle_leaves_input_unchanged")
            if all(probe.submission.file == expected for probe in none):
                notes.append("no_submission_differs_by_response_only")
    elif artifact == "stdout_text":
        oracle = Submission(expected)
        wrong, outside = _text_probes(expected, Submission)
        none = [Probe("empty_response", Submission(b"")), Probe("whitespace_only_response", Submission(b"\n"))]
    else:
        answer = expected_answer(policy, expected)
        oracle = Submission(_dumps(answer).encode())
        wrong, outside = _json_probes(answer, policy, Submission)
        none = [Probe("empty_response", Submission(b"")), Probe("whitespace_only_response", Submission(b"\n")),
                Probe("prose_only_response", Submission(b"No answer produced.\n"))]
    return Derived(oracle, wrong, none, outside, notes, coverage)


def stage_and_grade(task: harness.BenchTask, submission: Submission, *, sources: Mapping[str, bytes],
                    workspace: Path, expected: bytes, expected_stdout: bytes | None) -> Grade:
    """Stage a fresh worker tree holding the sources and the submitted file,
    then let the harness capture and grade it as it does after an attempt."""
    shutil.rmtree(workspace, ignore_errors=True)
    files = dict(sources)
    if submission.file is not None:
        files[task.input_files[0]] = submission.file
    try:
        for reference, content in files.items():
            target = workspace / reference
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    except OSError:
        raise AuditError("staging_failed") from None
    try:
        return harness.capture_and_grade(
            task, worker=workspace, execution=ExecutionOutcome("completed"), evidence_complete=True,
            final_text=submission.final_text, expected=expected, expected_stdout=expected_stdout).grade
    except Exception:
        return Grade("unavailable", "grader_raised")


def _ungraded(outcomes: Sequence[Outcome]) -> list[Problem]:
    """A grader crash is never hidden: an outcome that is neither a pass nor a
    fail is a problem even on a probe that documents a limit."""
    return [{"probe": o.label, "problem": "ungraded"} for o in outcomes if o.grade not in ("pass", "fail")]


def _misgraded(check: str, outcomes: Sequence[Outcome]) -> list[Problem]:
    """Blocking outcomes the grader got wrong: the oracle rejected, or any
    other artifact accepted."""
    wrong_way, problem = ("fail", "rejected") if check == "oracle" else ("pass", "accepted")
    return [{"probe": o.label, "problem": problem} for o in outcomes if o.blocking and o.grade == wrong_way]


def _judge(check: str, outcomes: Sequence[Outcome], *, required: bool = True) -> Check:
    problems = _ungraded(outcomes) + (_misgraded(check, outcomes) if required else [])
    accepted = [o for o in outcomes if o.limit and o.grade == "pass"]
    if problems:
        verdict = "weak"
    elif not required:
        verdict = "not_required"
    elif not any(o.blocking for o in outcomes):
        verdict = "not_derivable"
    elif any(o.limit == UNDISPOSED_LAYOUT for o in accepted):
        verdict = "not_observed"
    else:
        verdict = "ok"
    result: Check = {"probes": len(outcomes), "grades": dict(Counter(o.grade for o in outcomes)),
                     "reasons": dict(Counter(o.reason for o in outcomes)), "verdict": verdict}
    if problems:
        result["problems"] = problems
    if accepted:
        result["limits"] = [{"probe": o.label, "limit": o.limit} for o in accepted]
    return result


def _check_probe_differs(oracle: Submission, probe: Submission) -> None:
    """A probe equal to the oracle would pass and then read as a weakness; refuse
    it as an audit defect instead."""
    if probe == oracle:
        raise AuditError("probe_equals_oracle")


def audit_task(task: harness.BenchTask, *, sources: Mapping[str, bytes], expected: bytes,
               expected_stdout: bytes | None, workspace: Path) -> Entry:
    try:
        validate_expected(task.scorer, expected, artifact=task.expected_artifact, expected_stdout=expected_stdout)
    except ValueError:
        raise AuditError("expected_invalid") from None
    derived = derive(task, sources, expected, expected_stdout)
    families = {"wrong": derived.wrong, "no_submission": derived.no_submission, "outside_region": derived.outside_region}
    for name in ("wrong", "outside_region"):
        for probe in families[name]:
            _check_probe_differs(derived.oracle, probe.submission)

    def run(probe: Probe) -> Outcome:
        grade = stage_and_grade(task, probe.submission, sources=sources, workspace=workspace,
                                expected=expected, expected_stdout=expected_stdout)
        return Outcome(probe.label, grade.kind, closed_reason(grade.reason), probe.limit)

    checks = {"oracle": _judge("oracle", [run(Probe("oracle", derived.oracle))])}
    for name, probes in families.items():
        # When doing nothing is itself correct, no submission is not a wrong artifact.
        required = not (name == "no_submission" and any(probe.submission == derived.oracle for probe in probes))
        checks[name] = _judge(name, [run(probe) for probe in probes], required=required)
    staged, captured = harness.staged_references(task), harness.captured_references(task)
    # The harness reads back only the captured files, so an edit to any other
    # staged file cannot reach the grader.
    unread = [{"probe": f"staged_file:{index}", "limit": "workspace_not_inspected"}
              for index, reference in enumerate(staged) if reference not in captured]
    if unread:
        checks["outside_region"].setdefault("limits", []).extend(unread)
    return {"task": task.id, "artifact": task.expected_artifact, "policy": task.scorer.kind, "notes": derived.notes,
            "coverage": {**derived.coverage, "staged_files": len(staged), "captured_files": len(captured)},
            "checks": checks}


def _summarize(entries: Sequence[Entry]) -> Summary:
    weaknesses: list[Finding] = []
    not_observed: list[Finding] = []
    incomplete: list[Finding] = []
    limits: dict[tuple[str, str, str], list[str]] = {}
    clean = 0
    for entry in entries:
        if "error" in entry:
            incomplete.append({"task": entry["task"], "reason": entry["error"]})
            continue
        verdicts = []
        for name in CHECKS:
            check = entry["checks"][name]
            verdicts.append(check["verdict"])
            found = check.get("limits", [])
            if check["verdict"] == "weak":
                weaknesses.append({"task": entry["task"], "check": name, "problems": check["problems"]})
            elif check["verdict"] == "not_derivable":
                incomplete.append({"task": entry["task"], "check": name, "reason": "not_derivable"})
            elif check["verdict"] == "not_observed":
                not_observed.append({"task": entry["task"], "check": name,
                                     "labels": [item["probe"] for item in found if item["limit"] == UNDISPOSED_LAYOUT]})
            for item in found:
                limits.setdefault((entry["task"], name, item["limit"]), []).append(item["probe"])
        clean += all(verdict in ("ok", "not_required") for verdict in verdicts)
    return {"tasks": len(entries), "clean": clean, "weaknesses": weaknesses, "not_observed": not_observed,
            "limits": [{"task": task, "check": name, "limit": limit, "labels": labels}
                       for (task, name, limit), labels in limits.items()],
            "incomplete": incomplete, "exit_code": 1 if weaknesses else 2 if incomplete else 0}


def _refuse_scratch_in_checkout(scratch: Path, root: Path) -> None:
    """The scratch tree must not be the checkout or inside it."""
    if scratch == root or root in scratch.parents:
        raise AuditError("scratch_in_checkout")


def _pinned_tasks(root: Path, commit: str, task_ids: Sequence[str]) -> list[harness.BenchTask]:
    try:
        harness.check_pinned_commit(root, commit)
    except UNREADABLE:
        raise AuditError("commit_unverified") from None
    try:
        harness.check_corpus_at_commit(root, commit)
    except UNREADABLE:
        raise AuditError("corpus_differs_from_commit") from None
    try:
        registry = harness.read_pinned_source(root, commit, REGISTRY)
    except UNREADABLE:
        raise AuditError("registry_unreadable") from None
    try:
        rows = decode_record_json(registry)
    except ValueError:
        raise AuditError("registry_malformed") from None
    try:
        tasks = harness.tasks_from_registry(rows, task_ids)
    except harness.RegistryError as error:
        raise AuditError(error.code) from None
    return [tasks[task_id] for task_id in task_ids]


def audit(root: Path, task_ids: Sequence[str] = CORE_TASK_IDS, *, commit: str | None = None) -> tuple[Report, list[bytes]]:
    """Audit the named tasks of the checkout at ``root`` as committed at
    ``commit`` (HEAD by default). Returns the report and the expected bytes the
    process read, which the caller needs only to scan the report."""
    try:
        root = harness._root(root)
    except ValueError:
        raise AuditError("root_unusable") from None
    try:
        commit = commit or harness._core_git(root, "rev-parse", "HEAD").decode().strip()
    except UNREADABLE:
        raise AuditError("commit_unverified") from None
    tasks = _pinned_tasks(root, commit, task_ids)
    golds: list[bytes] = []
    entries: list[Entry] = []
    with tempfile.TemporaryDirectory(prefix="mdtools_grader_audit_") as directory:
        scratch = Path(directory).resolve()
        _refuse_scratch_in_checkout(scratch, root)
        for task in tasks:
            try:
                sources = {reference: harness.read_pinned_source(root, commit, reference)
                           for reference in harness.staged_references(task)}
                expected = harness.read_pinned_source(root, commit, task.expected_output)
            except UNREADABLE:
                entries.append({"task": task.id, "artifact": task.expected_artifact, "error": "fixture_unreadable"})
                continue
            expected_stdout = task.expected_stdout.encode("utf-8") if task.expected_stdout is not None else None
            golds.extend(item for item in (expected, expected_stdout) if item)
            try:
                entries.append(audit_task(task, sources=sources, expected=expected, expected_stdout=expected_stdout,
                                          workspace=scratch / task.id))
            except AuditError as error:
                entries.append({"task": task.id, "artifact": task.expected_artifact, "error": error.reason_code})
            except Exception:
                entries.append({"task": task.id, "artifact": task.expected_artifact, "error": "audit_raised"})
    identity: Identity = {
        "commit": commit, "harness_sha256": harness.harness_source_identity(),
        "grader_sha256": sha256_file(Path(neutral_scorer.__file__)),
        "dependency_lock_sha256": sha256_file(Path(harness.__file__).with_name("requirements.lock")),
        "grader_version": GRADER_VERSION}
    return {"schema": SCHEMA, "identity": identity, "layout_dispositions": dict(LAYOUT_DISPOSITIONS),
            "tasks": entries, "summary": _summarize(entries)}, golds


def project(report: Report) -> Projection:
    """What an agent reads on stdout: verdicts and counts, no probe detail."""
    summary = report["summary"]
    rows: list[Row] = []
    for entry in report["tasks"]:
        if "error" in entry:
            rows.append({"task": entry["task"], "artifact": entry["artifact"], "error": entry["error"]})
        else:
            checks = entry["checks"]
            rows.append({"task": entry["task"], "artifact": entry["artifact"],
                         "oracle": checks["oracle"]["verdict"], "wrong": checks["wrong"]["verdict"],
                         "no_submission": checks["no_submission"]["verdict"],
                         "outside_region": checks["outside_region"]["verdict"]})
    counts = {"tasks": summary["tasks"], "clean": summary["clean"],
              **{name: len({item["task"] for item in summary[key]})
                 for name, key in (("weak", "weaknesses"), ("not_observed", "not_observed"), ("incomplete", "incomplete"))}}
    return {"schema": SCHEMA, "exit_code": summary["exit_code"], "commit": report["identity"]["commit"],
            "counts": counts, "tasks": rows}


def _fragments(gold: bytes) -> set[str]:
    text = gold.decode("utf-8", errors="replace")
    return {piece for piece in [text.strip(), *(line.strip() for line in text.splitlines())]
            if len(piece) >= MIN_LEAK_FRAGMENT}


def _check_report_leak(text: str, golds: Sequence[bytes]) -> None:
    """Refuse a document that repeats an expected line, raw or as JSON writes it."""
    for gold in golds:
        for fragment in _fragments(gold):
            if any(form in text for form in (fragment, json.dumps(fragment)[1:-1], json.dumps(fragment, ensure_ascii=False)[1:-1])):
                raise AuditError("report_contains_expected_text")


def render(document: Mapping[str, object], golds: Sequence[bytes]) -> str:
    """The printable JSON of a report or projection, refused unless every word
    is in the closed vocabularies and no expected line is repeated."""
    check_vocabulary(document)
    text = canonical_json(document)
    _check_report_leak(text, golds)
    return text


def _save(report_text: str, commit: str, directory: Path) -> Path:
    path = directory / f"{commit[:12]}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}Z.json"
    try:
        harness._write_private(path, (report_text + "\n").encode())
    except OSError:
        raise AuditError("report_unwritable") from None
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="repository root holding the task registry and corpus")
    parser.add_argument("--tasks", default=",".join(CORE_TASK_IDS), help="comma-separated task ids")
    parser.add_argument("--commit", help="full commit id to read the corpus at (default: HEAD of the root)")
    parser.add_argument("--output-dir", type=Path, default=RESULTS_DIR, help="directory for the full report")
    args = parser.parse_args(argv)
    try:
        report, golds = audit(args.root, [item for item in args.tasks.split(",") if item], commit=args.commit)
        saved = _save(render(report, golds), report["identity"]["commit"], args.output_dir)
        view = project(report)
        render(view, golds)
    except AuditError as error:
        print(canonical_json({"schema": SCHEMA, "exit_code": 2, "state": "invalid", "error": error.reason_code}))
        return 2
    except Exception:
        # An exception message can carry fixture text, so nothing of it is printed.
        print(canonical_json({"schema": SCHEMA, "exit_code": 2, "state": "invalid", "error": "audit_crashed"}))
        return 2
    print(canonical_json({**view, "report_file": str(saved)}))
    return report["summary"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
