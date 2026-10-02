# mdtools structural protocol

The executable protocol is generated from Rust types:

```sh
md schema
```

This document records semantic rules only. It does not copy Rust declarations
or command inventories.

## Document and targets

- `Document` owns immutable source, revision, parse policy, and one
  source-ordered `DocumentIndex`.
- AST depth is checked iteratively before recursive semantic projection.
- `TargetQuery` performs discovery. `TargetAddress` contains exact identity
  only.
- `TargetSnapshot` separates its optional selected span from
  `GuardAuthority`.
- `ResolvedTarget` is bound to one document index instance.
- Reads remain typed by Markdown domain.
- Search returns `EvidenceRange`; evidence cannot enter a patch as mutation
  authority.

## Patches

- A `Patch` has one base revision and one or more closed `PatchOp` variants.
- Every operation supplies observed target or insertion evidence.
- Planning completes guards, semantic claims, byte edits, result expectations,
  and receipt drafts before any edit is applied.
- Claims and byte edits must not overlap. Operations cannot depend on targets
  created earlier in the same patch.
- Edits apply in descending byte order, followed by one same-policy reparse and
  operation-specific closure verification.
- Receipts carry distinct before and after identities bound to their respective
  revisions.

## Section fragments

- Semantic fragments contain one relative rooted section and render with
  library-owned boundaries and destination heading depth.
- Literal fragments preserve supplied non-empty bytes exactly.
- Semantic unchanged replacement preserves original ATX or setext bytes and
  returns `NoChange`.
- Preamble replacement is separately typed and literal.

## Files

- Core remains source-in/source-out.
- On Unix, the `file` feature resolves a regular canonical referent, captures
  file identity, preserves ownership and permission bits, owns its temp inode,
  syncs staged bytes, rechecks identity and revision, and atomically renames.
  The feature fails to compile on non-Unix targets until equivalent locking and
  identity primitives exist there.
- Writers that honor the same advisory lock serialize through verification and
  rename. A detected file change after preparation refuses commit; a writer
  that ignores the lock can still race the final verification. No-change
  patches verify but do not replace the file.
- A leading `---` or `+++` line is treated as frontmatter intent. Frontmatter
  mutation refuses when that intent does not form a valid mutable block; callers
  must disambiguate a leading thematic break before adding frontmatter. An empty
  delimiter pair is not a mutable frontmatter block under the pinned parser.
- `map` uses the lenient structural policy so malformed frontmatter remains
  visible as Markdown. An exact frontmatter `read` uses the strict semantic
  policy and may reject the same bytes as invalid frontmatter.
- TOML replacements use parsed value spans; additions, deletions and container
  changes use the source-preserving representation only when its unchanged
  rendering preserves the original content. Do not remove that refusal to
  permit unrelated reformatting. Unsupported nulls and out-of-range integers
  reject; no-op operations leave source bytes unchanged. YAML retains its
  existing unchanged-round-trip check. Patch result verification still reparses
  the candidate and checks every requested value.

## CLI

The public syntax is keyword-based. A file immediately follows its command;
patch action words precede named arguments. Values remain literal even when
equal to a keyword. Duplicate, missing and unknown arguments reject before I/O.
`write` commits and omission previews. `md help` and `md version` are control
commands; `md help patch replace table row` needs no file. Dash-prefixed options
and hyphenated action spellings are not alternate accepted grammars.
The keyword adapter derives command/argument shape from the existing Clap tree.
The binary's `cli_syntax` schema projection uses that same tree and spelling
policy. Domain protocol schemas, queries, references and patch guards are unchanged.

The CLI offers domain data reads and the structural protocol:

```text
tasks
links
frontmatter
outline
tables
map
read
query
patch
schema
```

CLI code only decodes protocol JSON, calls library operations, and renders
typed results or candidate source.

Domain commands return flat useful JSON from indexed facts: task source lines,
nearest headings, text and status; complete link data; parsed frontmatter;
heading outlines; table headers, alignments and rows. Their `json` output is
identical to default output. `refs` adds full-observation references only when
requested. Task and table section filters match one exact visible heading and
include descendants; missing and ambiguous sections reject.

Structural `map/query refs` add references to target overviews; neither
target-backed search evidence nor targetless source evidence becomes editable.
`read refs` returns `{ref, content}` and `read ref REF` consumes that exact
observation. A reference is a full-map ordinal and SHA256 of the complete
TargetSnapshot. No cache or evidence file is created. Changed source or snapshot
meaning rejects; byte-identical documents may share references. References never
replace existing patch preflight or verified file commit checks.

Action evidence operands accept references or saved snapshot JSON paths, with
`-` for snapshot stdin. A malformed reference-shaped operand rejects rather
than being opened as a file. A payload filename may start with `@` and still
participates in input-path protection. Both targets of a move are verified against
one loaded Document. A frontmatter container observation plus an explicit key
path refines by copying its revision and guard; a field observation cannot be
reinterpreted as a different field. `value` parses JSON values explicitly and
is mutually exclusive with a payload `from` file.

`map` and `query` default to compact JSON views derived from the same targets:
addresses and summaries for discovery, previews and spans for search evidence.
These views carry no revision, etag, or guard. Source evidence remains tagged
and targetless. `read` defaults to original selected content, preserving source
bytes without a wrapper or duplicate section fragment. Frontmatter fields emit
`{present, value}` to distinguish an absent field from JSON null.

On structural commands, `json` selects the full `TargetSnapshot`, `QueryResult`, and `TargetRead`
protocol outputs used for patch preparation. Existing scripts that parse full
results must select this mode explicitly. The generated schema describes both
the compact views and full protocol types. Input addresses, query semantics,
patch guards, patch previews, and receipts are unchanged.

`read query` selects exactly one target using `Document::query_one`.
`address`, `from`, `query`, `section`, and `ref` are mutually exclusive; `from` remains
address-only. Search evidence is not a read selector. Frontmatter-directed
queries use the same strict read policy as exact frontmatter addresses, before
resolution; other queries keep the existing lenient structural policy. Query
enumeration may return no missing-field target even when its exact address can
represent an absent value. Resolution and reading use one document instance.

Invalid inputs retain the authoritative typed-deserialization error and exit
status. Short examples are serialized from existing protocol types; the raw
input's discriminator may choose guidance only after decoding fails. Examples
are not automatically executed repairs. Patch guidance requires observed guards.

Optional CLI usage measurements describe output streams, not protocol authority
or provider billing. Measurement failures cannot change command results, and a
committed patch remains successful if writing its receipt fails. No document
payloads or file identities are persisted in CLI measurements.
