# mdtools contributor notes

E2E map: `bench/E2E.md`.

## Architecture

- `Document` owns immutable source, parse policy, revision, and one
  source-ordered `DocumentIndex`.
- `TargetQuery` is fuzzy discovery. `TargetAddress` is exact identity.
- `TargetSnapshot` separates selection from `GuardAuthority`.
- `ResolvedTarget` is bound to one document-index instance.
- Reads stay typed by Markdown domain.
- Search returns target-backed `EvidenceRange` or targetless
  `SourceEvidenceRange`; neither is mutation authority.
- `Patch` is one-base, fully preflighted, non-overlapping, applied once, and
  reparsed once before receipts are finalized.
- Core code performs no filesystem I/O. The `file` feature owns verified atomic
  commit safety.
- Rust protocol types generate JSON Schema and shared command metadata.

## CLI

Long and short options share Clap's typed arguments. Keep each short spelling
consistent across commands; `--status` is `-s`, while `--section` is `-S`.
The binary's `cli_option_aliases` schema field reflects the parser, not a second
hand-maintained inventory. Both spellings preserve the same validation and effects.

Domain commands return useful JSON. Structural commands expose the underlying protocol:

```text
md tasks <FILE> [--status <STATUS>] [--contains <TEXT>] [--section <HEADING>] [--refs]
md links <FILE> [--refs]
md frontmatter <FILE> [--refs]
md outline <FILE> [--refs]
md tables <FILE> [--section <HEADING>] [--refs]
md map <FILE>
md read <FILE> [--section <HEADING> | --address <JSON> | --from <PATH|-> | --query <JSON>]
md query <FILE> --kind <KIND> | --query <JSON> | --from <PATH|->
md patch <FILE> --patch <JSON> | --from <PATH|-> [--in-place]
md patch <FILE> <ACTION> [action arguments] [--in-place]
md schema
```

CLI code may decode inputs, call library operations, and render outputs. It may
not contain Markdown traversal or mutation semantics. Read without a selector
uses `TargetAddress::Document`; `--section` and `--kind` construct existing
`TargetQuery` values. Kind spellings come from `TargetKind`'s Serde decoder.

Domain commands project data in `src/data.rs`; they must reuse indexed facts
and shared query predicates. Their default output and `--json` are the same
data shape. `--refs` adds optional references. Structural `read --refs` emits
`{ref, content}`; `read --ref REF` verifies the complete observation. References
use full-map ordinals and full snapshot fingerprints, never filtered ordinals
or source-revision-only checks. They create no files and do not auto-refresh.

`read --save-snapshot NEW_PATH` saves the same read's TargetSnapshot without
changing stdout. Snapshot publication never replaces an existing entry.
Patch actions accept stateless references or decode saved evidence and use the existing typed refinements;
they must not refresh revisions or bypass Patch preflight or file commit.
`InsertSection` remains child insertion; `InsertSectionSibling` owns explicit
before/after placement. Action payloads use `--from`, so its format depends on
the action. Frontmatter `--value` takes an inline JSON value; its explicit
parser must not rely on Clap's inferred string conversion for serde_json::Value.
Container references with `--key`/`--key-path` copy the observed frontmatter guard.
Evidence operands beginning with `@` are references; payload operands remain
paths regardless of their spelling. At most one snapshot or payload may read stdin.

Default `map` and `query` output is compact discovery JSON. Default `read`
output is original content (or `{present, value}` for frontmatter fields).
On structural commands, `--json` selects full protocol results, including snapshots and guards, for
patch preparation and programmatic consumers. Keep both output shapes in the
generated protocol schema; do not make agents read patch evidence for discovery.
Query reads use `Document::query_one` and the selected document's existing parse
policy. Measurement stays in the binary, is opt-in, records no payloads, and
must preserve output and exit behavior when counting or logging fails.

## Parser boundary

`comrak = "=1.5.0"` is exact-pinned. Comrak types stay inside `src/parser.rs`.
When upgrading, run all fixtures, especially CRLF, setext, footnotes,
multiline code spans, wrapped links, reference definitions, byte order marks,
frontmatter, tables, and multibyte source spans.

TOML field edits use the locked `toml_edit 0.22.27` parser's value spans or its
source-preserving table representation. Keep JSON values separate from source
formatting. Do not coerce out-of-range integers to floats or remove preservation
refusals for layouts the structural editor cannot round-trip.

## Verification

```sh
cargo test --all-targets
cargo check --no-default-features
cargo check --features file
cargo fmt --all -- --check
RUSTDOCFLAGS='-D warnings' cargo doc --no-deps --document-private-items
cargo clippy --all-targets -- -D warnings -A clippy::enum_variant_names -A clippy::large_enum_variant
git diff --check
```

Do not add a second selector, guard, patch, receipt, command inventory, or
schema authority.
