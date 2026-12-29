# Keep research authority above campaign execution

**Date:** 2026-10-03
**Status:** Accepted
**Deciders:** Implementation under the approved bounded-research contract

## Context

A campaign accounts for one frozen comparison. A research run can create several
comparisons, spend on canaries, reject a proposal before testing, and retain a
different source revision. Independent campaign limits cannot enforce a shared
allocation or reconstruct that retained revision.

## Decision

Use one bounded research controller above the existing campaign runner. It owns
proposal order, the shared allocation, and replayable retention decisions. It
does not implement another provider runner, grader, attempt store, or scheduler.

Require an explicit source commit for each development role. Freeze evaluator,
runtime, corpus, and selection identities before collection. Reconstruct usage
from child starts and results, including canaries and failed attempts. An
unfinished attempt, unknown usage, or permission fault holds further admission.

Complete native launcher preparation before publishing an attempt start. Its
no-argument warm-up has a separate deadline and must exit without registration.
A checked warm-up failure stops and reaps the owned process and removes only
that invocation's fresh preparation directory. It consumes no attempt or usage;
the same grant can admit the still-pending attempt after preparation succeeds.
Uncertain process cleanup and partial journal writes remain fail-closed.

For a typed warm-up fault with no new attempt and no evidence fault, return
same-grant retry advice from the controller. Persist the count for that pending
dispatch. The first two faults permit another advance; the third blocks further
dispatch and returns the inspect instruction. An admitted attempt begins a new
count. Neither another advance call nor a report clears an exhausted count.

If a preparation directory has no admission record, keep reporting available
with a missing-start hold and unknown usage. Report only recorded totals; do
not invent a start or infer that the missing evidence means no spending occurred.
Keep the directory and forbid further admission pending inspection.

Require a separately supplied, identity-bound grant for each mutating command.
The saved authorization record is audit evidence, not a launch grant. Retention
requires the frozen two-block rule, product verification, and independent replay;
it does not authorize installing or releasing the retained producer.

Require a zero-trial native preflight before live proposal admission and provider
dispatch. Bind its evidence to the run, grant, controller/runtime and manager
context, and reuse the final continuation observer rather than introducing a
second observer. A passing preflight is necessary evidence, not spend authority
or proof that the complete research run will finish.

Accept native user-role context messages containing only
`environments.environment_context` or `agents_md.instructions`, without letting
them establish automatic turn entry. Each automatic turn still requires its
own matching Goal input. Typed input, hook prompts, unsupported kinds and
mixtures containing an unsupported kind invalidate the continuation proof.

## Consequences

Development comparisons are not fresh validation, including when they cover the
whole corpus. Older campaign identities remain readable without new required
fields. This bounded controller does not establish unattended manager operation,
automatic restart, or quota-reset recovery. Those require separate runtime proof.

The rehearsal rule uses resources per successful workflow. Its qualification does
not make it a sensitive general-purpose improvement detector. Changing the rule,
task set, evaluator, or authority requires a new frozen research definition.

Launcher preparation and reporting change the harness identity. Bounded retry
changes the controller identity. A new run freezes both new identities;
previously measured results retain their original identities and are not
reinterpreted. No historical receipt rewrite is needed.

Goal API readings and local traces remain trusted operator inputs. Their hashes
detect changes; they do not authenticate their origin. Revisit this boundary
before claiming protection from a writer of those files.

AGENTS.md is human-authored. A host-inserted update can change instructions
mid-turn without failing the proof, but cannot start or qualify an automatic
turn. Revisit this allowance before claiming instruction immutability.

## Enforcement

- `ResearchSpec`, `ResearchGrant`, `register_proposal`, `advance_research`, and
  `report_research` in `bench/research.py`
- `assess_blocks` and `POLICY` in `bench/research.py`
- `begin_preflight`, `complete_preflight`, `_require_preflight`, and
  `_native_continuation_records` in `bench/research.py`
- `DevelopmentPreparationConsent` and `CampaignConfig` in `bench/manifest.py`
- `inspect_producer` in `bench/command_policy.py`
- `bench/test_research.py`, `bench/test_campaign_config.py`, and
  `bench/test_command_policy.py`
- `bench/test_research_preflight.py` and `bench/test_research_continuation.py`
