# List tasks inside a quote or a footnote definition in a list item

**Status:** deferred, non-blocking

## Problem

`collect_nested_task_items` in `src/parser.rs` looks for lists that are direct
children of a list item. A task list inside a quote or a footnote definition in
that item is skipped without a message.

## Affected invariant

`md tasks` lists every task of a document, or says that it cannot.

## Failure sequence

`- item\n\n  > - [ ] inner\n` has one task and `md tasks` returns none. The same
quote outside a list item returns it.

## Why this is separate

A task's address is its path of ordinals through items and lists. A list inside
another container needs a path segment that does not collide with the item's own
lists and does not move the addresses of tasks that are listed today.

## Signal

None: the output does not show that a task was left out.

## Promote when

Someone reports a task that `md tasks` does not list.
