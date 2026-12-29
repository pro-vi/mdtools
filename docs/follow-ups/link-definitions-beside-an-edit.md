# Keep a link definition a definition when the block beside it changes

**Status:** deferred, non-blocking

## Problem

A block's span leaves out the link definitions around its text. An edit of the
block can therefore turn a definition beside it into visible text.

## Affected invariant

A block edit changes that block and nothing else a reader sees.

## Failure sequence

- Delete the list in `- A\n\n    [r]: /u\n\nSee [r].\n`. The definition was part of
  the list and stays behind as an indented code block, and `[r]` is no longer a
  link.
- Replace the paragraph `B` in `See [r].\n\n[r]: /u\nB\n` with a table. The
  definition becomes a paragraph in front of the table.

No text is lost, and the result shows the definition.

## Why this is separate

The first case behaves the same in v0.4.0. In the second, v0.4.0 deleted the
definition together with the paragraph. Refusing such an edit needs a check of the
definitions in the result; today only blocks are compared.

## Signal

None: the edit succeeds.

## Promote when

Someone reports a definition that turned into text, or the result check is changed
for another reason.
