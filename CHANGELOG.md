# Changelog

Releases are git tags on this repository. There is no crates.io package — see
`docs/decisions/2026-08-25-git-tags-are-the-release-boundary.md`.

Consume a release by pinning an existing tag from `git tag --list`:

```toml
mdtools = { git = "https://github.com/pro-vi/mdtools", tag = "<released-tag>", default-features = false }
```

Versions follow semver over the **library** surface — the public items under
`src/lib.rs`. The `md` CLI's generated JSON contract is `mdtools.v3`, and schema
and error-envelope outputs identify that version explicitly. It moves
independently of the crate version. Before 1.0, a breaking library change bumps
the minor.

## v0.5.0 — Unreleased

- The evaluation candidate retains long options and adds native short aliases,
  such as `md tasks notes.md -c "ship" -s pending`. Command names, domain outputs
  and guarded file edits are unchanged. CLI schema metadata reflects aliases
  from the parser. The earlier keyword experiment remains pinned at `179bfd8`,
  with its results in `bench/runs/cli-keyword-grammar-haiku-2026-10-01/`;
  it is not the active parser. No installed default changes.

- `md patch FILE set-task-status` accepts several tasks after one `--target`. They
  change in one edit; a stale, malformed, repeated or non-task target refuses the
  whole command, names that target and leaves the file unchanged. Output for one
  target is unchanged. A conflict hint for this action mentions the shared edit.

- Add direct task, link, frontmatter, outline and table data commands. Their
  default JSON omits edit evidence; `--refs` includes an observation reference.
- Add stateless full-snapshot references for reads and patch actions, retaining
  stale-target checks without requiring temporary snapshot files. Existing
  snapshot files and raw Patch batches remain supported.
- Allow frontmatter container references with explicit keys and inline JSON values.
- Preserve unrelated TOML source during existing-value updates; additions and
  deletions retain a lossless-layout check. Reject unsupported values without
  coercing integers through floating point.
- Publish executable agent workflow guidance with the producer schema. Add a
  separate original/current/redesigned public diagnostic through the existing
  benchmark runner; earlier evaluation records remain unchanged.

This preserves the full `mdtools.v3` JSON protocol. In the Rust library
`CoreError`, `PatchOp` and `PatchReceipt` gain variants, so an exhaustive `match`
on them needs new arms.
The default CLI presentation changes: scripts consuming full `map`, `query`,
or `read` results must pass `--json`.

- Default discovery returns compact addresses and summaries; default reads
  return original content once. Frontmatter fields distinguish absent values
  from present JSON null.
- `read --query` resolves exactly one target with the existing query type,
  preserving strict frontmatter reads and refusing ambiguous/search selections.
- Invalid protocol input includes a short typed example and scoped schema
  guidance instead of requiring the full schema for routine corrections.
- Opt-in Unix usage logging records actual stream byte counts and named
  tokenizer counts without persisting document text, argument values, or paths.
  Unsafe aliases, unresolved inputs, and logging failures cannot change the
  command outcome. Token counts are not provider billing.
- CLI regression coverage confirms the already-correct last task-item span
  stops before trailing prose and its guard stays stable when that prose changes.
  This covers the reported issue #42 for LF and CRLF input.

## v0.4.1 — 2026-12-29

The parser moves from comrak 0.51.0 to 1.5.0. Public mdtools declarations and the
generated `mdtools.v3` JSON schemas are unchanged. What a document parses to can
change: values, addresses, spans, whether a saved guard still applies, and which
documents are refused.

Fixed:

- A document is no longer refused because a link, its label or its address
  continues on the next line, or because a paragraph with links directly follows
  a link definition. The old parser could also return the wrong bytes for such
  links without an error.
- A document with a footnote definition inside a list or a quote is read instead
  of refused.
- A file that opens with a byte order mark is read: headings and frontmatter
  behind the mark are recognized, among mapped targets only the document includes
  it, and edits keep it first.
- Moving a block no longer writes a definition or a footnote between two blocks a
  second time. It goes along with the block in front of it.
- Moving a block, or inserting one in front of it, keeps its indentation. Losing
  those spaces could change the code in a fence or put a task under its neighbor.
- Moving, inserting or replacing a block is refused when the block behind it would
  become part of a list or a footnote.
- A carriage return without a following line feed is refused, including in
  frontmatter and replacement Markdown. Previously an edit could change the wrong
  task. The parse error gives its line and byte column. LF and CRLF still work.
- Nothing inside a footnote that is not rendered is a link, a task or a block. A
  footnote is rendered when the text refers to it, directly or through another
  rendered footnote. One that is rendered is read even when it is written inside
  one that is not.
- A task in a quote or a visible footnote inside a list item now has its own
  address. Tasks in the item's direct child lists keep their addresses.
- Listing the targets of a table no longer hashes the whole table again for each
  of its rows.

Read differently:

- A paragraph or an underlined heading starts after the link definitions above it
  instead of including them.
- An indented code block and an unclosed fence end at their text. A task and its
  list end before a line that holds only spaces.
- A pipe in a table row is a delimiter after an even run of backslashes.
- A task marker needs a space, a tab or the end of the line after it.
- A bare address is a link even when its host has no dot or its scheme is in
  capitals, such as `http://localhost` or `HTTP://example.com`. Links behind one
  in the same heading or block count from a later occurrence.
- A link inside another link's text is the link; the outer one is text.
- A list marker at the end of the file is a list.
- Of two footnote definitions with one label, only the first is a block.
- Two delimiter lines in a row are empty frontmatter, and the closing one may end
  in spaces.

Before you move the tag:

- Build cached maps again and select the content again before you edit. An address
  saved with an earlier version can name other content, and a guard compares
  bytes, not how they are read.
- Move comrak to 1.5.0 as well if you also render with it, so both agree on
  blocks.
- Build with Rust 1.89 or later, which comrak 1.5.0 needs; 0.51.0 needed 1.85.

## v0.4.0 — 2026-09-01

This is a breaking library and wire release.

- `DocumentIndex` is the sole long-lived source and structural representation;
  parser facts are consumed during construction and never retained.
- A disjoint source-region ledger preserves every byte, including parser-
  unrepresented reference definitions and unreferenced footnotes.
- Search can return targetless `SourceEvidenceRange` values without creating
  mutation authority.
- **Breaking Rust:** `TargetQuery::Search` requires `include_source_gaps` and
  `max_results`; exceeding the budget returns `SearchResultLimitExceeded`
  without partial results.
- **Breaking Rust:** `EvidenceRange` gains required `revision`, and
  `QueryResult` gains the exhaustive `SourceEvidence` variant.
- **Breaking Rust:** public `CoreError` gains `InvalidSourcePosition`,
  `InvalidSourceCoverage`, and `SearchResultLimitExceeded` variants.
- **Breaking Rust:** `ProtocolSchemaVersion::V2` is replaced by `V3`, and the
  exhaustive `DiagnosticCode` enum gains `ResultLimit`.
- **Breaking wire:** the generated contract is `mdtools.v3`, error envelopes
  gain `result_limit`, and no v2 compatibility shim is included.

## v0.3.0 — 2026-08-30

This is a complete breaking replacement of the v0.2 public API and CLI.

- One immutable indexed `Document`, exact `TargetAddress`, typed reads, and
  guarded `Patch` transactions replace the command-specific operation types.
- The former public `parser` module and `ParsedDocument` API were removed; use
  `Document` and its indexed target/read surface.
- Search returns `EvidenceRange` and cannot authorize mutation.
- The feature-gated file adapter verifies revision and file identity before an
  atomic commit.
- The CLI is exactly `map`, `read`, `query`, `patch`, and `schema`.
- The generated wire contract is `mdtools.v2`.

## v0.2.0 — 2026-08-26

Search results now carry the exact-byte evidence needed to verify a hit without
fetching its enclosing block.

### Library

- `search::search` returns each `SearchMatch` with a typed `TargetEtag` over the
  exact original-source bytes covered by `match_span`.
- **Breaking:** `SearchMatch` has a new required public field. This breaks
  downstream Rust struct literals and exhaustive destructuring, so the pre-1.0
  library version moves from `0.1.0` to `0.2.0`.
- `TargetEtag` now serializes to its established lowercase 16-character string.
  String-to-etag conversion still runs through the validating `FromStr`
  implementation; no unchecked deserialization path was added.

### CLI

- `md search --json` and multi-file JSONL output include the library etag on
  every match. The token covers `match_span`, not the lossy preview or the
  enclosing block, and byte-identical matches share a token even at distinct
  spans.
- `md schema --json` advertises the additive field through the append-only
  `search_match_etag` capability.
- The JSON schema remains `mdtools.v1`, and plain tab-separated search output is
  unchanged.

### Decisions recorded in this release

- `docs/decisions/2026-08-26-search-match-etag-boundary.md` — why search keeps
  one shared library/JSON record and fingerprints only the exact matched bytes.


## v0.1.0 — 2026-08-25

First tagged release. It marks the point where mdtools became consumable from
another repository rather than only from a sibling checkout; the `md` CLI and
its behaviour long predate it.

### Library

- `src/lib.rs` exposes the source-in / source-out Markdown surface: `document`,
  `block`, `block_edit`, `section`, `section_edit`, `task`, `table`,
  `frontmatter`, `link`, `search`, `stats`, `locate`, `parser`, `model`,
  `edit`, `fingerprint`, `revision`, `errors`, `core_error`.
- `Document` is the immutable source snapshot operations read from. Its source,
  spans, parsed structure, and `DocumentRevision` cannot drift apart.
- Edit candidates carry new source text and perform no I/O. A persistence owner
  compares the candidate's `base_revision` against the current source
  immediately before replacing the file.
- `locate` and `locate_line` resolve a byte offset or line to the block,
  section, task item, and table row containing it, each with its own etag.
  Library-only; there is no `md locate` command.

### Packaging

- The crate builds as a library without CLI dependencies:
  `default-features = false` drops `clap` and `walkdir` and omits the `md`
  binary. `default = ["cli"]` remains on, so `cargo install` is unaffected.
- `Cargo.toml` carries the metadata a package needs — `description`, `readme`,
  `license`, `repository` — and an `include` allowlist that keeps
  `cargo package` to 120 files. Git dependencies ignore `include`; it is
  maintained so packaging stays correct.

### Decisions recorded in this release

- `docs/decisions/2026-08-23-reusable-library-boundary.md` — what belongs to the
  library and what stays in the binary.
- `docs/decisions/2026-08-25-position-to-target-in-the-library.md` — position
  resolution lives in the library.
- `docs/decisions/2026-08-25-git-tags-are-the-release-boundary.md` — tags, not a
  registry.
