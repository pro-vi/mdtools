# Recover a comparison from its claim and final outcome

**Date:** 2026-12-14
**Status:** Accepted

## Decision

A comparison spends one study slot when its claim becomes visible. Stage
the records needed to close it before publishing that claim. If preparation
then stops, preserve the claim and its work directory. A repeated request
can recover the same comparison. It cannot spend another slot.

A stop names a request or its admitted run. Preserve the first cancellation
receipt, including its reason and sequence. Serialize acknowledgement with
both the claim and the final outcome write. Keep evaluation and evidence
replay outside that lock so a stop can be recorded while either runs.

Only the `CLOSED` outcome commits the close. A draft may predate a stop,
even when both have the same timestamp. Recheck the trace and the
accounting authority on every attempt. A later observation can change the
ledger digest. After commitment, recover a missing `close.json` only from
the bytes whose digest the outcome records. A stopped comparison
carries no scientific label.

## Consequences

The relay can exit once the outcome is terminal and it has no pending work.
A later comparison still waits for verified publication of the earlier close.
This extends [bounded research authority](2026-10-03-bounded-research-authority.md)
to the supervisor. It grants no authority to resume an interrupted experiment.

Revisit this protocol before moving the records to storage without atomic
file publication or shared process locks.

## Enforcement

- `_claim_and_prepare`, `check_prior_runs`, `close_run` and `reconcile` in
  `loops/research-supervisor/control.py`
- `Store.stop_lock`, `request_stop` and `settle` in
  `loops/research-supervisor/records.py`
- `Relay._over` in `loops/research-supervisor/relay.py` and `write_summary`
  in `loops/research-supervisor/qualify.py`
- `test_interruption_immediately_after_claim_publication_preserves_every_close_input`
  and `test_closure_can_be_replayed_after_interruption_on_either_side_of_the_commit`
  in `loops/research-supervisor/test_control.py`
