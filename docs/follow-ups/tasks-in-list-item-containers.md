# Tasks in lists inside a quote or footnote

A task list in a quote or a visible footnote inside a list item has its own
path. The next segment after the parent item keeps its old meaning for direct
child lists. A single such list uses item ordinals. Several use list ordinals.

Lists inside containers take the next available ordinals in source order.
For example, if the only direct list has two items, their paths under parent
`0` are `0.0` and `0.1`. The first item in the first quoted list has path
`0.2.0`, even if that quote comes before the direct list.

The regression test in `tests/source_positions.rs` checks the paths and edits
each checkbox separately.
