# Keyword syntax reuses typed command validation

**Date:** 2026-10-01
**Status:** Superseded by [native flag aliases and matched guidance](2026-10-02-native-flag-aliases-and-matched-guidance.md)
**Scope:** Evaluation candidate; not a release or installed-default decision.

## Context

The user proposed `tasks notes.md text "ship" status pending` and asked whether
this would interfere with agents. Changing command spelling creates a new input
boundary. It does not require another Markdown parser or patch implementation.
The effect on agent behavior needs a matched comparison, not an assumption that
fewer punctuation marks are better.

## Decision

Derive public keyword parsing, help and syntax metadata from the existing Clap
command declarations. Keep one spelling policy for the few renamed options and
word-based action names. Reuse the existing typed argument validation and handlers.
Consume filenames and values by position and arity, then bind them as values so
the validation parser cannot reinterpret them as flags or action names.

The candidate accepts one public grammar. Do not add flag aliases to make the
comparison succeed: that would test a dual interface instead of replacement.
Use the separately pinned flag-based binary as the control. Keep domain output,
guards, file commit, grader and runner behavior unchanged.

Reject a second command inventory and a second executable in the checkout.
The existing declarations and frozen producer already supply those roles.
No installation occurs during evaluation; existing installed flag consumers
remain in place. Their migration must be resolved before a default change.

## Enforcement and revisit

`src/cli/keywords.rs` owns `parse`, `schema`, `action_words` and the shared
spelling policy. `tests/cli_keywords.rs` covers keyword calls and real file
operations; the parser's unit tests cover syntax-shaped and non-UTF-8 filenames.
`bench/test_campaign_config.py` compares independent expected answers across
both producers. `bench/manifest.py` owns the exact comparison scope.

Revisit the public grammar if measured syntax failures or recovery work increase.
A small clean diagnostic does not establish equivalence or justify an automatic
release. Preserve earlier producer identities and results when making that decision.
