"""Independent comparisons recovered from H (c933520), without md diagnostics.

Task-owned answer contracts and source views never invoke the treatment binary.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Literal

import tomli
from markdown_it import MarkdownIt
from markdown_it.token import Token
from bench.trial_records import Grade

GRADER_VERSION = "independent-source/2"
SUBMISSION_RULE = "terminal-json-or-fence/1"


def answer_policy_snapshot(policy: StructuralDiffPolicy, artifact: str) -> dict[str, object]:
    validate_policy(policy, artifact=artifact)
    return {"artifact": artifact, "scorer": asdict(policy), "submission_rule": SUBMISSION_RULE}


@dataclass(frozen=True)
class SubmissionFormat:
    """Syntax evidence bound to the frozen answer policy, never a grade."""

    answer_policy: dict[str, object]
    json_form: Literal["raw", "fenced", "invalid"] | None
    schema: str = "mdtools.submission-format/1"

    def __post_init__(self) -> None:
        snapshot = self.answer_policy
        if (self.schema != "mdtools.submission-format/1" or type(snapshot) is not dict or
            set(snapshot) != {"artifact", "scorer", "submission_rule"} or
            snapshot["submission_rule"] != SUBMISSION_RULE or type(snapshot["scorer"]) is not dict):
            raise ValueError("invalid submission format policy")
        policy = _recorded_policy(snapshot["scorer"])
        validate_policy(policy, artifact=snapshot["artifact"])
        if ((snapshot["artifact"] == "json_envelope" and self.json_form not in ("raw", "fenced", "invalid")) or
            (snapshot["artifact"] != "json_envelope" and self.json_form is not None)):
            raise ValueError("submission format contradicts artifact family")
        object.__setattr__(self, "answer_policy", answer_policy_snapshot(policy, snapshot["artifact"]))

    @classmethod
    def observe(cls, policy: StructuralDiffPolicy, artifact: str, final_text: bytes) -> SubmissionFormat:
        form = None
        if artifact == "json_envelope":
            try:
                _, form = parse_json_submission(final_text)
            except ValueError:
                form = "invalid"
        return cls(answer_policy_snapshot(policy, artifact), form)

    @classmethod
    def from_dict(cls, raw: object) -> SubmissionFormat:
        if type(raw) is not dict or set(raw) != {entry.name for entry in fields(cls)}:
            raise ValueError("invalid submission format record")
        return cls(**raw)

    def assert_matches(self, final_text: bytes) -> None:
        policy = _recorded_policy(self.answer_policy["scorer"])
        if self != self.observe(policy, self.answer_policy["artifact"], final_text):
            raise ValueError("submission format contradicts final answer")


def _render_inline_to_plaintext(children: list[Token] | None) -> str:
    """H's rendered heading text extraction, independent of CLI output."""
    parts = []
    for child in children or []:
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type == "image":
            parts.append(_render_inline_to_plaintext(child.children))
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts)


def neutral_heading_tree(content: str) -> list[tuple[int, str]]:
    """Extract ordered rendered headings without invoking the evaluated binary."""
    tokens = MarkdownIt("commonmark", {"html": True}).enable(["table"]).parse(content)
    tree = []
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            text = _render_inline_to_plaintext(tokens[index + 1].children) if index + 1 < len(tokens) and tokens[index + 1].type == "inline" else ""
            tree.append((int(token.tag[1:]), text))
    return tree


@dataclass(frozen=True)
class StructuralDiffPolicy:
    kind: Literal["structural", "normalized_text", "raw_bytes"]
    normalize_line_endings: bool
    ignore_trailing_whitespace: bool
    compare_frontmatter_json: bool
    compare_heading_tree: bool
    compare_block_order: bool
    compare_link_destinations: bool
    compare_block_text: bool
    json_canonical: bool = False
    json_required_keys: list[str] | None = None


@dataclass(frozen=True)
class HeadingSpacingPolicy(StructuralDiffPolicy):
    """Only a task with a required heading boundary adds this field to its frozen policy."""

    no_blank_before_heading: str = ""


def _recorded_policy(raw: dict) -> StructuralDiffPolicy:
    kind = HeadingSpacingPolicy if "no_blank_before_heading" in raw else StructuralDiffPolicy
    if set(raw) != {entry.name for entry in fields(kind)}:
        raise ValueError("invalid submission format policy")
    return kind(**raw)


def validate_policy(policy: StructuralDiffPolicy, *, artifact: str) -> None:
    if artifact not in ("file_contents", "json_envelope", "stdout_text", "stdout_and_file"):
        raise ValueError("unsupported artifact")
    if policy.kind not in ("raw_bytes", "normalized_text", "structural"):
        raise ValueError("unsupported scorer")
    if isinstance(policy, HeadingSpacingPolicy):
        heading = policy.no_blank_before_heading
        if (artifact != "file_contents" or not policy.compare_heading_tree or not policy.compare_block_text or
                type(heading) is not str or not re.fullmatch(r"#{1,6} [^\r\n]+", heading)):
            raise ValueError("invalid heading spacing policy")
    for item in fields(policy):
        if item.name not in ("kind", "json_required_keys", "no_blank_before_heading") and type(getattr(policy, item.name)) is not bool:
            raise ValueError(f"policy flag {item.name} must be a boolean")
    dimensions = (policy.compare_frontmatter_json, policy.compare_heading_tree,
                  policy.compare_block_order, policy.compare_link_destinations,
                  policy.compare_block_text)
    if policy.json_required_keys is not None:
        keys = policy.json_required_keys
        if not isinstance(keys, list) or any(type(key) is not str for key in keys) or len(set(keys)) != len(keys):
            raise ValueError("json_required_keys must be distinct string keys")
        if not policy.json_canonical:
            raise ValueError("required keys need json_canonical")
    if artifact == "json_envelope":
        if policy.kind != "structural" or policy.compare_block_order or policy.compare_block_text:
            raise ValueError("unsupported JSON policy dimensions")
        if policy.json_canonical:
            if any(dimensions):
                raise ValueError("unsupported mixed canonical/semantic JSON policy")
        elif sum(dimensions) != 1:
            raise ValueError("unsupported JSON projection combination")
    else:
        if policy.json_canonical or policy.json_required_keys is not None:
            raise ValueError("unsupported file/text policy dimensions")
        if policy.compare_frontmatter_json and (artifact != "file_contents" or
                policy.kind != "structural" or any(dimensions[1:])):
            raise ValueError("unsupported file frontmatter policy")
        if policy.kind == "raw_bytes" and any(dimensions):
            raise ValueError("unsupported raw_bytes dimensions")
        if artifact == "stdout_text" and (any(dimensions) or policy.kind == "structural"):
            raise ValueError("unsupported stdout_text policy dimensions")
        if policy.kind == "structural" and not any(dimensions):
            raise ValueError("structural policy requires a declared dimension")


def _normalize(content: bytes, policy: StructuralDiffPolicy) -> bytes:
    if policy.normalize_line_endings:
        content = content.replace(b"\r\n", b"\n")
    if policy.ignore_trailing_whitespace:
        # Preserve final newlines and non-ASCII whitespace; only declared line tails.
        content = b"\n".join(line.rstrip(b" \t") for line in content.split(b"\n"))
    return content


def _decode_json(content: bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    def finite_number(text: str) -> Decimal:
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError("unsupported_json_number") from exc
        if not number.is_finite():
            raise ValueError("nonfinite_json_number")
        return number

    def invalid_constant(text: str) -> object:
        raise ValueError("nonfinite_json_number")

    try:
        return json.loads(content.decode("utf-8"), object_pairs_hook=pairs,
                          parse_float=finite_number, parse_constant=invalid_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid_json") from exc


def parse_json_submission(final_text: bytes) -> tuple[object, Literal["raw", "fenced"]]:
    """Recognize one complete terminal value; never search a transcript."""
    content = final_text.strip(b" \t\r\n")
    form: Literal["raw", "fenced"] = "raw"
    if content.startswith(b"```"):
        wrapper = re.fullmatch(rb"```(?:json)?\r?\n(.*)\r?\n```", content, re.DOTALL)
        if wrapper is None:
            raise ValueError("invalid_json_wrapper")
        content, form = wrapper.group(1), "fenced"
    value = _decode_json(content)
    if not isinstance(value, (dict, list)):
        raise ValueError("json_requires_object_or_array")
    return value, form


def _typed_equal(actual: object, expected: object) -> bool:
    # JSON has one numeric value domain. Booleans are a separate domain even
    # though Python's bool is an int subclass. Decimal avoids float rounding.
    if type(actual) in (int, Decimal) and type(expected) in (int, Decimal):
        return actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict) and isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(_typed_equal(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list) and isinstance(actual, list):
        return len(actual) == len(expected) and all(_typed_equal(left, right) for left, right in zip(actual, expected))
    return actual == expected


def _project_keys(answer: object, keys: list[str]) -> object:
    if isinstance(answer, list):
        return [_project_keys(item, keys) for item in answer]
    if not isinstance(answer, dict) or any(key not in answer for key in keys):
        raise ValueError("missing_required_keys")
    return {key: answer[key] for key in keys}


def answer_instructions(policy: StructuralDiffPolicy, *, artifact: str) -> str:
    """Packaging only: this function cannot receive any expected answer values."""
    validate_policy(policy, artifact=artifact)
    if artifact == "file_contents":
        if policy.compare_frontmatter_json:
            return "Modify the first input file in place. Correctness compares parsed TOML frontmatter values and the unchanged Markdown body; TOML key order is not significant."
        return "Modify the first input file in place."
    if artifact == "stdout_and_file":
        return "Modify the first input file in place AND submit the requested final text verbatim, without prose or a code fence. One final newline is optional."
    if artifact == "stdout_text":
        return "Submit the requested final text verbatim, without prose or a code fence. One final newline is optional."
    if policy.json_canonical:
        keys = f" Required keys in every result object: {json.dumps(policy.json_required_keys)}." if policy.json_required_keys else ""
        return "Submit the task's declared JSON object or array, preserving its fields and meaningful array order." + keys + " Use raw JSON or one complete ```json fence; no prose."
    if policy.compare_heading_tree:
        return 'Submit an ordered JSON array of headings: [{"level": integer 1 through 6, "text": string}]. Use [] for no headings. Use raw JSON or one complete ```json fence; no prose.'
    if policy.compare_frontmatter_json:
        return 'Submit JSON {"present": boolean, "format": string or null, "value": parsed JSON payload or null}. Preserve the frontmatter format: yaml/toml labels are case-insensitive; YAML and TOML remain distinct. Absent frontmatter requires false/null/null. Use raw JSON or one complete ```json fence; no prose.'
    return 'Submit an ordered JSON array of links: [{"kind": string, "destination": string}]. Use [] for no links. Use raw JSON or one complete ```json fence; no prose.'


def _semantic_answer(policy: StructuralDiffPolicy, answer: object, *, legacy_expected: bool) -> object:
    """Convert frozen legacy expectations only; submissions use the shared shape."""
    if policy.compare_heading_tree:
        if legacy_expected:
            if not isinstance(answer, dict) or not isinstance(answer.get("entries"), list):
                raise ValueError("missing_heading_entries")
            headings = []
            for entry in answer["entries"]:
                if not isinstance(entry, dict) or not isinstance(entry.get("heading"), dict):
                    raise ValueError("invalid_heading_entry")
                headings.append({key: entry["heading"][key] for key in ("level", "text") if key in entry["heading"]})
            answer = headings
        if not isinstance(answer, list):
            raise ValueError("invalid_heading_list")
        for heading in answer:
            if not isinstance(heading, dict) or set(heading) != {"level", "text"} or type(heading["level"]) is not int or not 1 <= heading["level"] <= 6 or type(heading["text"]) is not str:
                raise ValueError("invalid_heading_fields")
    elif policy.compare_frontmatter_json:
        if legacy_expected:
            if not isinstance(answer, dict) or type(answer.get("present")) is not bool:
                raise ValueError("invalid_frontmatter_presence")
            frontmatter = answer.get("frontmatter")
            if answer["present"]:
                if not isinstance(frontmatter, dict) or "data" not in frontmatter or "format" not in frontmatter:
                    raise ValueError("missing_frontmatter_fields")
                answer = {"present": True, "format": frontmatter["format"], "value": frontmatter["data"]}
            else:
                if frontmatter is not None:
                    raise ValueError("unexpected_absent_frontmatter")
                answer = {"present": False, "format": None, "value": None}
        if not isinstance(answer, dict) or set(answer) != {"present", "format", "value"} or type(answer["present"]) is not bool:
            raise ValueError("invalid_frontmatter_fields")
        if answer["present"]:
            if type(answer["format"]) is not str or not answer["format"]:
                raise ValueError("invalid_frontmatter_format")
            # Both pinned producers describe the same format with different
            # enum spelling. Normalize only the two known semantic labels, on
            # expected and submitted projections; preserve all raw evidence.
            if answer["format"].lower() in ("yaml", "toml"):
                answer = {**answer, "format": answer["format"].lower()}
        elif answer["format"] is not None or answer["value"] is not None:
            raise ValueError("unexpected_absent_frontmatter")
    else:
        if legacy_expected and isinstance(answer, dict):
            if "links" not in answer:
                raise ValueError("missing_links")
            answer = answer["links"]
        if not isinstance(answer, list):
            raise ValueError("invalid_link_list")
        links = []
        for link in answer:
            if not isinstance(link, dict) or any(type(link.get(key)) is not str for key in ("kind", "destination")):
                raise ValueError("invalid_link_fields")
            if not legacy_expected and set(link) != {"kind", "destination"}:
                raise ValueError("invalid_link_fields")
            links.append({key: link[key] for key in ("kind", "destination")})
        answer = links
    return answer


def expected_answer(policy: StructuralDiffPolicy, expected: bytes) -> object:
    """Controller-side projection; never used by prompt construction."""
    answer = _decode_json(expected)
    if policy.json_canonical:
        if not isinstance(answer, (dict, list)):
            raise ValueError("canonical_json_requires_object_or_array")
        return _project_keys(answer, policy.json_required_keys) if policy.json_required_keys else answer
    return _semantic_answer(policy, answer, legacy_expected=True)


def validate_expected(policy: StructuralDiffPolicy, expected: bytes, *, artifact: str = "file_contents",
                      expected_stdout: bytes | None = None) -> None:
    """Reject an invalid controller expectation before worker execution."""
    validate_policy(policy, artifact=artifact)
    if artifact == "json_envelope":
        try:
            expected_answer(policy, expected)
        except ValueError as exc:
            raise ValueError(f"invalid_expected_json:{exc}") from exc
    elif policy.kind != "raw_bytes" or artifact == "stdout_text":
        try:
            expected.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("invalid_expected_utf8") from exc
    if isinstance(policy, HeadingSpacingPolicy) and not _heading_is_adjacent(expected, policy):
        raise ValueError("invalid_expected_heading_spacing")
    if artifact == "file_contents" and policy.compare_frontmatter_json:
        try:
            _toml_document(_normalize(expected, policy))
        except ValueError as exc:
            raise ValueError("invalid_expected_frontmatter") from exc
    if artifact == "stdout_and_file":
        if not isinstance(expected_stdout, bytes):
            raise ValueError("stdout_and_file requires expected_stdout")
        try:
            expected_stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("invalid_expected_stdout_utf8") from exc
    elif expected_stdout is not None:
        raise ValueError("unexpected expected_stdout")


def _tokens(content: str) -> list[Token]:
    return MarkdownIt("commonmark", {"html": True}).enable(["table"]).parse(content)


def _heading_is_adjacent(raw: bytes, policy: HeadingSpacingPolicy) -> bool:
    """Check the original line boundaries, including a bare CR immediately before CRLF."""
    source = raw.decode("utf-8")
    lines = re.split(r"\r\n?|\n", source)
    if policy.ignore_trailing_whitespace:
        lines = [line.rstrip(" \t") for line in lines]
    blocks = [t for t in _tokens(source) if t.level == 0 and t.map is not None and t.type != "inline"]
    starts = [t.map[0] for t in blocks if t.type == "heading_open" and lines[t.map[0]] == policy.no_blank_before_heading]
    if len(starts) != 1 or starts[0] == 0 or not lines[starts[0] - 1].strip(" \t"):
        return False
    # An intervening link definition can disappear from the parser's block-text projection.
    return any(t.map[1] == starts[0] for t in blocks)


def neutral_block_texts(content: str) -> list[str]:
    """Source slices for outer blocks, with the parser's CR/LF line boundaries.

    Unicode separators stay within a physical line. Keep fence markers, info,
    indentation and source line endings; no unrestricted strip/splitlines.
    Blank separator lines attributed to a container's end are not its content.
    Literal child blocks still own their blank lines, including unclosed fences.
    """
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", content)
    texts = []
    tokens = _tokens(content)
    literal_lines = {line for token in tokens if token.type in ("fence", "code_block", "html_block")
                     and token.map is not None for line in range(*token.map)}
    for token in tokens:
        if token.level == 0 and token.map is not None and (token.nesting == 1 or token.nesting == 0 and token.type != "inline"):
            start, end = token.map
            while end > start and end - 1 not in literal_lines and not lines[end - 1].strip(" \t\r\n"):
                end -= 1
            texts.append("".join(lines[start:end]))
    return texts


def neutral_block_order(content: str) -> list[tuple[str, str, int]]:
    return [(token.type, token.tag, token.level) for token in _tokens(content) if token.type != "inline"]


def neutral_link_destinations(content: str) -> list[tuple[str, str]]:
    def collect(tokens: list[Token]) -> list[tuple[str, str]]:
        links = []
        for token in tokens:
            if token.type == "link_open":
                links.append(("link", token.attrGet("href") or ""))
            elif token.type == "image":
                links.append(("image", token.attrGet("src") or ""))
            if token.children:
                links.extend(collect(token.children))
        return links
    return collect(_tokens(content))


def _toml_document(content: bytes) -> tuple[dict[str, object], bytes]:
    """Parse the declared file-frontmatter family and retain its body bytes."""
    match = re.match(rb"\A\+\+\+\r?\n(.*?)^\+\+\+(?:\r?\n|\Z)", content, re.DOTALL | re.MULTILINE)
    if match is None:
        raise ValueError("missing_toml_frontmatter")
    try:
        payload = tomli.loads(match[1].decode("utf-8"))
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        raise ValueError("invalid_toml_frontmatter") from exc
    return payload, content[match.end():]


def score_task(policy: StructuralDiffPolicy, actual: bytes, expected: bytes) -> Grade:
    """Compare controller-captured bytes; no binary, harness or subprocess input."""
    validate_policy(policy, artifact="file_contents")
    validate_expected(policy, expected)
    captured = actual
    actual = _normalize(actual, policy)
    expected = _normalize(expected, policy)
    if policy.kind != "raw_bytes":
        try:
            actual.decode("utf-8")
        except UnicodeDecodeError:
            return Grade("fail", "invalid_utf8")
    if policy.compare_frontmatter_json:
        expected_payload, expected_body = _toml_document(expected)
        try:
            actual_payload, actual_body = _toml_document(actual)
        except ValueError:
            return Grade("fail", "invalid_frontmatter")
        if not _typed_equal(actual_payload, expected_payload):
            return Grade("fail", "frontmatter_payload_mismatch")
        return Grade("pass", "frontmatter_and_body_match") if actual_body == expected_body else Grade("fail", "frontmatter_body_mismatch")
    comparisons = []
    for enabled, name, compare in (
        (policy.compare_heading_tree, "heading_tree", neutral_heading_tree),
        (policy.compare_block_order, "block_order", neutral_block_order),
        (policy.compare_link_destinations, "link_destinations", neutral_link_destinations),
        (policy.compare_block_text, "block_text", neutral_block_texts),
    ):
        if enabled:
            comparisons.append((name, compare(actual.decode("utf-8")) == compare(expected.decode("utf-8"))))
    if isinstance(policy, HeadingSpacingPolicy):
        comparisons.append(("heading_spacing", _heading_is_adjacent(captured, policy)))
    if comparisons:
        mismatches = [name for name, matches in comparisons if not matches]
        return Grade("fail", ",".join(mismatches) + "_mismatch") if mismatches else Grade("pass", "declared_dimensions_match")
    return Grade("pass", "file_match") if actual == expected else Grade("fail", "file_mismatch")


def grade_json(policy: StructuralDiffPolicy, final_text: bytes, expected: bytes) -> Grade:
    validate_expected(policy, expected, artifact="json_envelope")
    expected_value = expected_answer(policy, expected)
    try:
        actual_value, _ = parse_json_submission(final_text)
        if policy.json_canonical:
            if not isinstance(actual_value, (dict, list)):
                raise ValueError("canonical_json_requires_object_or_array")
            if policy.json_required_keys:
                actual_value = _project_keys(actual_value, policy.json_required_keys)
        else:
            actual_value = _semantic_answer(policy, actual_value, legacy_expected=False)
    except ValueError as exc:
        return Grade("fail", f"invalid_submission:{exc}")
    return Grade("pass", "json_match") if _typed_equal(actual_value, expected_value) else Grade("fail", "json_mismatch")


def grade_stdout_text(policy: StructuralDiffPolicy, final_text: bytes, expected: bytes) -> Grade:
    validate_expected(policy, expected, artifact="stdout_text")
    try:
        final_text.decode("utf-8")
    except UnicodeDecodeError:
        return Grade("fail", "invalid_submission_utf8")
    return Grade("pass", "stdout_match") if _terminal_text(final_text, policy) == _terminal_text(expected, policy) else Grade("fail", "stdout_mismatch")


def _terminal_text(content: bytes, policy: StructuralDiffPolicy) -> bytes:
    """The answer text owns an optional final terminator, not file-byte rules."""
    content = _normalize(content, policy)
    return content.removesuffix(b"\r\n") if content.endswith(b"\r\n") else content.removesuffix(b"\n")


def grade_stdout_and_file(policy: StructuralDiffPolicy, final_text: bytes, actual_file: bytes,
                          expected: bytes, expected_stdout: bytes) -> Grade:
    validate_expected(policy, expected, artifact="stdout_and_file", expected_stdout=expected_stdout)
    try:
        final_text.decode("utf-8")
    except UnicodeDecodeError:
        return Grade("fail", "invalid_submission_utf8")
    file_comparison = score_task(policy, actual_file, expected)
    text_matches = _terminal_text(final_text, policy) == _terminal_text(expected_stdout, policy)
    if file_comparison.kind == "pass" and text_matches:
        return Grade("pass", "stdout_and_file_match")
    return Grade("fail", "stdout_and_file_mismatch:" + (file_comparison.reason if file_comparison.kind == "fail" else "stdout_mismatch"))


def grade_submission(policy: StructuralDiffPolicy, *, artifact: str, final_text: bytes,
                     actual_file: bytes | None, expected: bytes,
                     expected_stdout: bytes | None = None) -> Grade:
    """Exact-kind dispatcher. Missing file capture is a controller error."""
    validate_expected(policy, expected, artifact=artifact, expected_stdout=expected_stdout)
    if artifact == "json_envelope":
        return grade_json(policy, final_text, expected)
    if artifact == "stdout_text":
        return grade_stdout_text(policy, final_text, expected)
    if actual_file is None:
        raise ValueError("capture_unavailable")
    if artifact == "stdout_and_file":
        # validate_expected established bytes; do not coerce a missing value.
        if expected_stdout is None:
            raise ValueError("missing_expected_stdout")
        return grade_stdout_and_file(policy, final_text, actual_file, expected, expected_stdout)
    return score_task(policy, actual_file, expected)
