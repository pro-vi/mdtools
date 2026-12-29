# List tasks inside a quote or a footnote definition in a list item

**Status:** deferred, non-blocking

## Problem

`collect_nested_task_items` in `src/parser.rs` looks for lists that are direct
children of a list item. A task list inside a quote or a footnote definition in
that item is skipped without a message.

## Affected invariant

The map and a task query list every task of a document, or say that they cannot.

## Failure sequence

`- item\n\n  > - [ ] inner\n` has one task, and neither `md map FILE` nor
`md query FILE --query '{"type":"kind","kind":"task"}'` returns it. Both return
it when the quote stands outside a list item.

## Why this is separate

A task's address is its path of ordinals through items and lists. A list inside
another container needs a path segment that does not collide with the item's own
lists and does not move the addresses of tasks that are listed today.

## Signal

None: the output does not show that a task was left out.

## Promote when

Someone reports a task that is not listed.
