# Count a lone carriage return as a line ending

**Status:** deferred, non-blocking

## Problem

CommonMark ends a line at `\n`, `\r\n` or a lone `\r`, and comrak numbers lines
that way. `LineIndex` in `src/source.rs` starts a new line only after `\n`.

## Affected invariant

The parser and `LineIndex` must agree on line numbers, because every span is
computed from a parser line and column.

## Failure sequence

A file holds a `\r` that no `\n` follows. Every position after it is a line too
high for `LineIndex`, so the document is usually refused with "end is outside
the source" or "start is outside the source". Where the later lines are long
enough, a span covers the wrong bytes instead. Since comrak 1.5.0 this also
holds for a lone `\r` inside frontmatter, which 0.51.0 did not count.

## Why this is separate

Counting `\r` in `LineIndex` is one line, but the code that looks for the end of
a line next to a span also assumes `\n`: `section_span` in `src/index.rs`,
`resolved_contains` in `src/target.rs`, `physical_table_row_span`,
`compute_setext_marker_span` and `frontmatter_sourcepos_to_span` in
`src/parser.rs`, the line handling in `src/table.rs` and `src/search.rs`, and the
separator counts in `src/section_edit.rs` and `src/patch/planner.rs`. They must
change together, and edits need a rule for which line ending to write.

## Signal

An `invalid parser source position` error, or a span that reads the wrong text,
on a file that contains a lone `\r`.

## Promote when

One such file turns up that someone needs to read or edit. None did among the
10,380 Markdown files checked on 2026-12-28.
