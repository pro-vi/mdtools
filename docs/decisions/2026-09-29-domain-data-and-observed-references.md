# Expose domain data and stateless observed-target references

**Date:** 2026-09-29
**Status:** Accepted
**Amends:** [CLI edit actions carry saved observation evidence](2026-09-27-snapshot-backed-cli-edit-actions.md)

## Context

The matched Haiku comparison recorded more calls and greater total cost for the
five-command interface. Trace inspection found repeated snapshot-file and nested
JSON mistakes. Some score differences instead came from literal-versus-semantic
spacing and terminal answer formatting; those are distinct from parser capability.
The earlier decision's evaluation trigger for reconsidering snapshot management
has therefore been reached. These observations motivate the design; they do not
establish its performance.

## Decision

Expose task, link, frontmatter, outline and table facts through direct data
commands. Keep evidence out of ordinary data output. The existing document index,
typed reads and canonical query predicates own their meaning.

This accepts the implementation mechanism for evaluation. Adoption, release and
installation changes remain separate decisions that require measured results.

On request, emit an ordinal in the complete target map and a full SHA256
fingerprint of the serialized TargetSnapshot. On use, locate that ordinal and
verify the complete snapshot before typed patch refinement. A source change or
different snapshot interpretation rejects. Never refresh evidence or search for
another target after a mismatch. Equivalent snapshots may cross parse policies;
byte-identical documents may share references, as with existing saved snapshots.

This replaces manual snapshot files for common agent workflows without adding
a cache, lifetime policy or authentication claim. Saved snapshots and raw Patch
input remain programmatic routes. Existing patch preflight and verified file
commit still apply. A frontmatter container may supply its observed guard for
an explicitly chosen field; the field path does not request a fresh observation.

Reject revision-plus-selector shortcuts: source bytes alone do not identify all
parsing interpretations. Reject managed snapshot storage for this workflow: it
adds storage ownership, cleanup and sandbox constraints when complete-snapshot
fingerprints can carry the existing equivalence check without files.

## Consequences and revisit triggers

Command count is not an optimization target. The producer publishes concise
workflow examples so evaluation instructions do not reconstruct its interface.
Measure complete agent workflows before recommending adoption; smaller responses
and successful scripted tests alone do not establish lower total cost.

References include a full digest and can become stale when target-map ordering
changes across builds. Revisit the transport if measured copying errors or output
cost outweigh its bookkeeping savings. Do not shorten the digest or weaken
source/target checks merely to improve a benchmark score.

## Enforcement and evidence

- `src/target_reference.rs`: `TargetReference`, `map_with_references`, `resolve_reference`.
- `src/data.rs`: typed data projections over existing targets.
- `src/patch.rs`: `FrontmatterPatchTarget::from_container` and existing refinements.
- `src/cli/patch_actions.rs`: `PatchAction`, `ActionInput` and input protection.
- `tests/target_references.rs`: changed-source, container, ordinal and identity cases.
- `tests/cli_data.rs`: data projection, selection and reference round-trips.
- `tests/cli_edit_actions.rs`: preview/commit parity, stale references and payload protection.
- [Completed comparison](../../bench/runs/cli-interface-comparison-haiku-2026-09-28/run.json).
