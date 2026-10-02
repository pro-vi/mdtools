# Native flag aliases and matched guidance

**Date:** 2026-10-02
**Status:** Accepted
**Scope:** Local evaluation candidate; no installation or release decision.
**Supersedes:** [Keyword syntax and typed validation](2026-10-01-keyword-syntax-and-typed-validation.md)

Use Clap's native long and short options on the same typed arguments. Retain
hyphenated action names. Remove the active keyword argv adapter; its producer
and results remain pinned for historical replay.

The keyword diagnostic recorded more argument errors and recovery calls, but
changed punctuation, action names and help together. It did not isolate the
effect of shortening options. See the [recorded comparison](../../bench/CLI_EVAL.md#keyword-grammar-diagnostic--2026-10-01).

Compare reference guidance with one shared binary. Reflect option aliases from
Clap 4.6.0 through `cli::option_aliases`; derive both references from the same
producer text. Keep help, command names, outputs, guards, tasks and grading
identical. Record actual spelling choices, including long options chosen after
short examples. This measures recommending short options, not forcing them.

Enforced by `short_options_preserve_preview_write_and_stale_refusal`,
`test_flag_guidance_changes_only_reference_option_spellings` and
`test_flag_guidance_comparison_runs_exact_grid_and_resumes`.

Revisit which spelling to recommend when matched trials show its effect on
task success and interaction cost. A small diagnostic does not establish
equivalence or authorize a release.
