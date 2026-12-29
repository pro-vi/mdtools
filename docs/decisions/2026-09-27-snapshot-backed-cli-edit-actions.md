# CLI edit actions carry saved observation evidence

**Date:** 2026-09-27
**Status:** Proposed

**Amendment:** [Domain data and stateless observed references](2026-09-29-domain-data-and-observed-references.md)
adds reference transport while retaining this decision's patch authority and
saved-snapshot route.

## Context

Raw Patch callers must translate read snapshots into operation-specific targets.
The library already owns that translation through `TryFrom<&TargetSnapshot>`.
Keeping it in each agent's generated JSON adds opportunities for invalid guards
and address shapes without improving the existing safety contract.

Section insertion also lacked a direct sibling placement: `InsertSection`
appends a child. A convenient CLI alone cannot supply missing core semantics.

## Decision

- Save the existing `TargetSnapshot` alongside a content read with
  `--save-snapshot`. Publish a new private file without replacing an existing
  entry. No hidden cache, reference-token format, or automatic refresh is added.
- Expose typed edit actions beneath `patch`. Refine the saved snapshot into
  canonical Patch targets and use the existing preflight, planner, receipts,
  and verified file commit. Preserve raw Patch input for batch callers.
- Keep queries as discovery. An edit consumes the exact saved observation;
  source drift remains a conflict rather than permission to resolve anew.
- Add `InsertSectionSibling` in the core for before/after placement. Keep
  `InsertSection` and its existing wire shape as child insertion. Semantic
  fragments rebase; literal fragments retain their exact-byte obligations.

## Rationale and consequences

A smaller raw JSON shape would still leave evidence construction with the
agent. A revision-plus-selector shortcut needs a different safety argument:
`DocumentRevision` identifies source bytes, not every parsing interpretation.
Saved snapshots retain the existing authority checks without a second protocol.

The cost is explicit snapshot-file management. Successful scripted exercises
do not establish that agents will use the interface correctly or consume fewer
provider tokens. That remains an evaluation question.

The new operation and receipt variant require updates in exhaustive Rust
consumers and older protocol decoders. Existing operation shapes remain valid;
this does not claim that an external Pi adapter supports the added variant.
Snapshots remain portable to explicitly selected byte-identical documents;
they are observations, not path-bound or authenticated capabilities.

## Revisit triggers

- Controlled agent trials show that snapshot management offsets the intended
  reduction in field-construction errors or total usage.
- A concrete caller needs a different observation lifetime or path binding.
- A supported consumer needs version negotiation for additional operation kinds.

## Enforcement and references

- `src/cli/patch_actions.rs`: `PatchAction` adapts arguments into `Patch`.
- `src/file.rs`: `save_snapshot` and `PreparedFilePatch::commit` own persistence.
- `src/patch.rs`: target refinements and `PatchOp::InsertSectionSibling`.
- `src/patch/planner.rs`: `plan_insert_section_sibling` and result verification.
- `tests/cli_edit_actions.rs`: `action_matches_raw_patch`,
  `action_rejects_stale_observation`, and
  `action_inventory_covers_canonical_operations_and_help_examples_execute`.
- `tests/semantic_fragments.rs`:
  `section_insert_sibling_preserves_parent_and_order`.
- `bench/CLI_EVAL.md`: comparison scope and evidence limits.
