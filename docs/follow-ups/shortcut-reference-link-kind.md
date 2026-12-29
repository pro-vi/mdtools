# Report a shortcut reference link as a reference

**Status:** deferred, non-blocking

## Problem

`classify_link_kind` in `src/parser.rs` decides from the source text at a link.
It knows `[text][ref]` and `[text][]`, and calls every other bracketed link
inline.

## Affected invariant

A link's kind says where its address is written: inline, or in a definition.

## Failure sequence

`A [ref] here.\n\n[ref]: https://example.com\n` has one link, and its kind is
`inline` although its address stands in the definition.

## Why this is separate

The span, text, address and title of the link are right. Shortcut references are
common, so correcting the kind changes the output for many documents, which does
not belong in a patch release. Since comrak 1.5.0 the parser says how a link was
written (`NodeLink::reference`), so the text no longer has to be inspected.

## Signal

None: the output looks like that of an inline link.

## Promote when

The next minor release, or a consumer that decides by a link's kind.
