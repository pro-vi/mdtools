# Read a document with a lone carriage return in its body

**Status:** deferred, non-blocking

## Problem

CommonMark ends a line at `\n`, `\r\n` or a lone `\r`, and comrak numbers lines
that way. `LineIndex` in `src/source.rs` starts a new line only after `\n`. A
document whose body holds a lone `\r` is therefore refused.

## Affected invariant

The parser, the line index and the renderer must agree on lines, because every
span is computed from a parser line and column.

## Why it is refused

Without the refusal an edit can change the wrong task. Giving the parser another
character in place of `\r` keeps the positions right, but it then reads other
Markdown than a renderer does: `-\r[ ] x` becomes a task that no page shows.
Frontmatter is not Markdown, so a lone `\r` there is accepted.

## What reading it takes

Counting `\r` in `LineIndex` is one line, but the code that looks for the end of
a line next to a span also assumes `\n`: `section_span` in `src/index.rs`,
`resolved_contains` in `src/target.rs`, `physical_table_row_span`,
`compute_setext_marker_span` and `frontmatter_sourcepos_to_span` in
`src/parser.rs`, the line handling in `src/table.rs` and `src/search.rs`, and the
separator counts in `src/section_edit.rs` and `src/patch/planner.rs`. They must
change together, and edits need a rule for which line ending to write.

## Signal

"a carriage return without a line feed is not supported here".

## Promote when

Someone needs to read or edit such a file. None was among the 10,380 Markdown
files checked on 2026-12-28.
