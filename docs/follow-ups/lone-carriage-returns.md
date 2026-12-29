# Read a document with a lone carriage return

**Status:** deferred, non-blocking

## Problem

CommonMark ends a line at `\n`, `\r\n` or a lone `\r`, and comrak numbers lines
that way. `LineIndex` in `src/source.rs` starts a new line only after `\n`. The
reader refuses a lone `\r` before parsing the document or any edit fragment.

## Affected invariant

The parser, the line index and the renderer must agree on lines, because every
span is computed from a parser line and column.

## Why it is refused

Substituting a space for `\r` can turn `- [\r] x` into a task absent from
the rendered page. A lone carriage return between YAML fields also shifts every
rendered line below the metadata. Selecting a task by that line can resolve to
the next task. Even the closing delimiter can move if the parser substitutes a
space before looking for it.

## What reading it takes

Counting `\r` in `LineIndex` is one line, but the code that looks for the end of
a line next to a span also assumes `\n`: `section_span` in `src/index.rs`,
`resolved_contains` in `src/target.rs`, `physical_table_row_span`,
`compute_setext_marker_span` and `frontmatter_sourcepos_to_span` in
`src/parser.rs`, the line handling in `src/table.rs` and `src/search.rs`, and the
separator counts in `src/section_edit.rs` and `src/patch/planner.rs`. They must
change together, and edits need a rule for which line ending to write.

## Signal

"a carriage return must be followed by a line feed".

## Promote when

Someone needs to read or edit such a file. None was among the 10,380 Markdown
files checked on 2026-12-28.
