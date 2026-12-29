# Recognize an opening frontmatter delimiter that ends in spaces

**Status:** deferred, non-blocking

## Problem

`detect_frontmatter_delimiter` in `src/parser.rs` compares the first line with
`---` or `+++` exactly. comrak 1.5.0 also accepts spaces or tabs after either
delimiter line. A closing line with trailing spaces is therefore recognized and
an opening one is not.

## Affected invariant

A frontmatter edit changes the frontmatter a document has, or refuses.

## Failure sequence

For `--- \na: 1\n---\n\nbody\n`, `md frontmatter` reports that there is none.
Setting `a` to 2 then writes a second block above the first and exits 0:
`---\na: 2\n---\n\n--- \na: 1\n---\n\nbody\n`.

## Why this is separate

It was so before comrak 1.5.0. Trimming the line before the comparison is small,
but it turns a document that opens with a rule written `--- ` and has a later
`---` into one with frontmatter, so reads, block numbers and edits of such
documents change and need their own tests.

## Signal

`md frontmatter` prints `"present": false` for a file whose first line is a
delimiter followed by spaces.

## Promote when

One such file turns up, or `set-frontmatter` is reported to have added a second
block.
