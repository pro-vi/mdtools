# mdtools

`mdtools` is a source-preserving Markdown library with one immutable
`DocumentIndex`, exact `TargetAddress` values, typed reads, and guarded `Patch`
transactions. The index retains a disjoint lexical ledger so every source byte
can be preserved and inspected without turning parser omissions into mutation
authority.

```rust
use mdtools::document::Document;
use mdtools::target::{TargetAddress, TargetKind};

let document = Document::parse("# Work\n\nbody\n")?;
let section = document
    .map()?
    .into_iter()
    .find(|target| target.kind == TargetKind::Section)
    .unwrap();
let read = document.resolve(&section.address)?.read_section(&document)?;
assert_eq!(read.markdown, "# Work\n\nbody\n");
assert!(matches!(section.address, TargetAddress::Section { .. }));
# Ok::<(), mdtools::core_error::CoreError>(())
```

Core operations perform no filesystem I/O. The optional `file` feature adds a
verified atomic commit adapter. The `cli` feature adds the `md` binary with
direct task, link, frontmatter, outline and table data commands alongside the
structural protocol. JSON Schema and CLI metadata derive from the Rust types under
`mdtools.v3`. Search can return targetless `SourceEvidenceRange` values and
requires an explicit `max_results` budget.

`Document::map_with_references` returns stateless references to full observed
snapshots. `resolve_reference` rejects changed source or target evidence before
returning the current target. Data commands omit references by default; `--refs`
includes them without creating a snapshot file or cache.

CLI actions accept an emitted reference directly in `--target`, `--source` or
placement arguments, verify it against the loaded document, and refine the
observed snapshot into existing Patch targets. Frontmatter container observations
can select an explicit field path without obtaining a new guard.

TOML field replacements use parsed value spans to retain unrelated source
bytes. Structural frontmatter edits require a lossless source round-trip;
unsupported values reject before mutation. YAML retains its existing
format-preservation refusal rather than silently rewriting comments or quotes.

The CLI can also save a `TargetSnapshot` during a normal content read with
`--save-snapshot NEW_PATH`. Actions under `md patch FILE ACTION` convert that
evidence into the same guarded Patch types; raw JSON batches remain supported.
`InsertSection` appends a child, while `InsertSectionSibling` inserts before or
after an observed sibling. Both use the core planner and verified receipts.
