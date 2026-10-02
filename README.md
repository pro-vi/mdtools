# mdtools

`mdtools` provides one immutable indexed Markdown document, exact target
addresses, typed reads, and guarded patch transactions. The `md` binary is a
thin adapter over the same Rust protocol, with compact output for agent reads.

The checkout uses keyword arguments: `md tasks notes.md text "ship" status pending`.
The command and file come first, followed by named values or switches such as
`refs` and `json`. Use `md help`, `md help tasks`, or `md help patch set task`.
Old dash-prefixed options are not accepted. This grammar is being evaluated;
the previously measured flag-based binary remains a separate pinned control.

## Install

```sh
cargo install --path .
```

For data extraction, use the domain commands. They return JSON without guard
metadata; `json` gives the same data on these commands:

```sh
md tasks notes.md status pending
md links notes.md
md frontmatter notes.md
md outline notes.md
md tables notes.md section Results
```

Add `refs` when you need to carry an observation into a later operation.
For example, `md tasks notes.md refs` includes a `ref` on each task; copy it
unchanged into `md read notes.md ref REF`. No snapshot file or cache is created.
Any source change invalidates the reference. References commit the complete
target snapshot, including its container guard, rather than only source bytes.

The structural protocol remains available:

```text
md map <FILE>
md read <FILE>
md read <FILE> section <HEADING>
md read <FILE> ref <REF>
md query <FILE> kind <KIND>
md read <FILE> address <TARGET_ADDRESS_JSON>
md read <FILE> query <TARGET_QUERY_JSON>
md query <FILE> query <TARGET_QUERY_JSON>
md patch <FILE> from <PATCH_JSON_FILE> [write]
md patch <FILE> <ACTION> [action arguments] [write]
md schema
```

`map` and `query` return compact JSON for discovery: addresses and summaries,
or search previews and spans. `read` returns the selected original Markdown
once, without a JSON wrapper. Frontmatter field reads return `{present, value}`
so a missing field remains distinct from a present `null`.

On structural commands, use `json` for full protocol results, including snapshots, guards, and typed
reads. Scripts that previously parsed the default full results must add this
keyword. Agent discovery and content reads should omit it. For an edit, request a
reference with `refs`; saved snapshot files remain available for scripts.

`map/query refs` add observation references to compact target results; search
evidence never gains a reference. `read refs` returns `{ref, content}`.
Structural `refs` and full `json` are mutually exclusive.

In-place patch receipts emit JSON. A patch without `write` writes the
candidate Markdown to stdout and does not modify the file. `md patch FILE json`
emits a structured preview containing source and receipts.

Use `-` with `from` to read the command's input from stdin. In raw patch mode
that is Patch JSON; action mode takes the payload described by that action's
help. Snapshot inputs also accept `-`; only one input may use stdin. No command prompts.

`read FILE` returns the whole document, including frontmatter and preamble.
Use it when loading all instructions from a skill or another Markdown file.
For a particular section, discover its visible heading with
`md query FILE kind section`, then use `md read FILE section "Heading"`.
Section matching is exact and case-sensitive, includes descendants, and must
select exactly one section. A missing or ambiguous heading returns a discovery
command; duplicates can be selected by a returned address.

`kind` accepts the existing protocol kind names, including `table_row` and
`frontmatter_field`. Query input remains required. Explicit selectors are mutually
exclusive; a failed explicit read never falls back to the whole document.

`read query` uses the existing query type and requires exactly one target.
Zero matches fail with exit 1; multiple matches fail with exit 4. Search evidence
cannot be read this way. `read from` remains address-only. A missing frontmatter
field query has no match, while its exact address can report `present: false`.

## Examples

Common edits use the reference from an earlier read. Copy it unchanged where
`REF` appears below:

```sh
md tasks notes.md text Ship refs
md patch notes.md set task target REF status done write

md read notes.md section Config refs
md patch notes.md replace section target REF from replacement.md literal write

md frontmatter notes.md refs
md patch notes.md set frontmatter target REF key release.channel value '"stable"' write
```

These workflows create no evidence files. A source change makes the reference
stale; read and inspect the document again before trying a new edit. `key`
uses dot-separated segments; `keypath '["literal.key"]'` names a literal key.
Inline `value` and file-based `from` both consume JSON values. Whole-frontmatter
references support missing fields; field references already select their key.

TOML field replacements preserve unrelated comments, quoting, dotted-key order
and line endings. Additions and deletions use a source-preserving editor and
refuse layouts it cannot round-trip without unrelated changes. TOML nulls and
integers outside its signed 64-bit range reject before commit. YAML keeps its
existing refusal of edits that would discard formatting or comments.

For scripts that retain snapshot files, the existing path remains available:

```sh
edit_dir=$(mktemp -d "${TMPDIR:-/tmp}/md-edit.XXXXXX") &&
md read CHANGELOG.md section 'v1.0' snapshot "$edit_dir/anchor.json"

# After reading the section, create new-section.md with the requested content.
md patch CHANGELOG.md insert section before "$edit_dir/anchor.json" \
  from new-section.md write
```

Issue the edit only after the read succeeds. `before` and `after` insert a
sibling; `into` appends a child. Section payloads rebase headings by default;
`literal` preserves supplied bytes and requires a valid placement.

Snapshot destinations must not already exist. They are private files, remain
after use, and do not change normal read output. Use `mktemp -d` plus a child
filename, not a pre-created empty file. A changed document rejects old evidence;
read and inspect it again instead of automatically retrying. Snapshots describe
content, not a file pathname, so byte-identical copies can use the same evidence.

`md help patch` lists actions for blocks, sections, tasks, frontmatter and
table rows; `md help patch ACTION` gives the relevant arguments. Raw
Patch JSON remains available for multi-operation transactions.

```sh
md read README.md

md query README.md kind section

md read README.md section Install

md read README.md address '{"kind":"preamble"}'

md read README.md query \
  '{"type":"section","text":"Install","match_mode":"exact"}'

md read README.md address '{"kind":"preamble"}' json  # patch evidence

md query README.md query \
  '{"type":"search","text":"guard","match_mode":"literal","block_kinds":[],"include_source_gaps":true,"max_results":100}'

md schema | jq '.patch'

md patch README.md from patch.json          # candidate to stdout
md patch README.md from patch.json write
```

Search returns target-backed `evidence` for indexed Markdown and targetless
`source_evidence` for parser-unrepresented ranges when `include_source_gaps` is
true. With `json`, source evidence carries revision, span, etag, and preview, but no address
or guard and cannot authorize a patch. Inclusion is region-granular: separator
whitespace inside a parser-unrepresented region is searched with that region;
standalone boundary regions are not searched. Every search supplies
`max_results`; exceeding that budget returns an error and no partial result.

Every mutation carries a document revision and target guard. The file adapter
accepts regular files only, rechecks the canonical referent, source revision,
and Unix device/inode before
staging and immediately before atomic rename. Permissions are preserved and
no-change patches verify the file without replacing it.

`map json` emits a tagged `GuardAuthority` because it describes every target
kind. Patch operations use narrower evidence types. Edit actions perform that
conversion from the saved snapshot; Rust callers use the provided
`TryFrom<&TargetSnapshot>` conversions. Raw JSON callers still need the
operation-specific type from `md schema`, not a verbatim copy of the tagged guard.

Sibling insertion adds `insert_section_sibling` to the generated patch and
receipt schemas. Existing operation shapes are unchanged, but older binaries
and exhaustive consumers do not support the new variant.

On macOS, extended attributes such as Finder tags are copied to the replacement
file. POSIX ACL cloning and hard-link topology are not yet preserved; see
[`docs/follow-ups/file-metadata.md`](docs/follow-ups/file-metadata.md).

CLI measurement is opt-in with `MD_USAGE_LOG=/path/to/usage.jsonl`. It records
metadata and bytes accepted by stdout/stderr writers plus `o200k_base` counts from
`tiktoken-rs/0.12.0`. Example:

```sh
MD_USAGE_LOG=/tmp/md-usage.jsonl md read README.md address '{"kind":"preamble"}'
```

The log contains no document text, raw arguments, stdin, output payloads,
headings, or file paths. `MD_USAGE_CALLER` accepts `codex`, `claude`, `pi`,
`human`, or `benchmark`; otherwise the caller is `unknown`. Optional
`MD_USAGE_SESSION` and `MD_USAGE_RUN` accept UUID-shaped identifiers. These are
explicit environment claims, not verified caller identity. A process ID is
recorded separately and is not treated as a session.

Counts describe each complete captured output stream, not model billing or
the agent's full context. At most 16 MiB of each stream is retained in memory
for counting; larger outputs still have byte counts but null token counts with a
reason. Write/flush errors, invalid UTF-8, or tokenizer failures also produce
null counts. Byte counts on a write failure are not proof of delivery. Known
empty streams count as zero. Help, version, and argument-validation exits
are not logged: failed argument parsing provides
no authoritative input-file set to protect from a colliding log sink.

`command_ms` includes command execution, output, and capture; `counting_ms`
measures subsequent tokenization and record preparation, excluding log I/O.
Tokenizer initialization happens only for enabled, nonempty measurements.
Logging failure does not change output or exit status. On Unix, newly created
log directories/files use modes 0700/0600; a symlink, non-regular file, shared
file permissions, or multiple hard links cause the append to be skipped.
Measurement is enabled only on Unix, where file identity checks are available.
The sink must differ from document, snapshot and payload paths and regular stdin,
stdout, and stderr destinations. Input identities are captured before execution
and paths are rechecked after it, including atomic document replacement. An
alias causes logging to be skipped. These checks do not lock out unrelated
processes that rename files concurrently.
If any document or protocol input cannot be resolved to a regular-file identity,
logging is skipped entirely. This includes missing inputs and dangling symlinks;
creating a log file must not create an input's missing referent. Usage records
therefore do not represent all file-open failures.

## Rust library

```toml
[dependencies]
mdtools = { path = ".", default-features = false }
```

Core parsing and patching are source-in/source-out. Enable `file` for verified
filesystem commits or `cli` for the binary:

```toml
mdtools = { path = ".", features = ["file"] }
```

The authoritative wire shapes and semantic command metadata come from
`mdtools::protocol::protocol_schema()`. The binary adds `cli_syntax`, derived
from its Clap declarations, describing keyword argument names and action paths.
