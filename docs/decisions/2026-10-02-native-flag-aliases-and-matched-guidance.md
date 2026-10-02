# Native flag aliases and matched guidance

**Date:** 2026-10-02
**Status:** Accepted
**Scope:** Local evaluation candidate; no installation or release decision.
**Supersedes:** [Keyword syntax and typed validation](2026-10-01-keyword-syntax-and-typed-validation.md)

Use Clap's native long and short options on the same typed arguments. Retain
hyphenated action names. Remove the active keyword argv adapter; its producer
and results remain pinned for historical replay.

Prefer long-form options in agent guidance by default. Keep short forms available
as convenience aliases, not as a claimed token optimization.

The user accepted the recommendation "support both; teach long flags by default"
on 2026-10-02: "ok yeah lets record this decision.. interesting behavior".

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

The [matched guidance diagnostic](../../bench/CLI_EVAL.md#long-versus-short-flag-guidance--2026-10-02)
passed 10/12 in both groups. Short guidance produced short-only options in 37 of
41 option-bearing md calls, but used 12% more total tokens and 10% more reported
cost. Argument rejections were four versus two. Agents used the short forms;
this run showed no efficiency gain.

These six public tasks and two repetitions per group do not establish a general
disadvantage or equivalence. Revisit the guidance default if a larger matched
comparison shows a benefit without worse task outcomes. This record authorizes
neither another evaluation run nor installation or release.
