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

Require a separately supplied, identity-bound grant for each mutating command.
The saved authorization record is audit evidence, not a launch grant. Retention
requires the frozen two-block rule, product verification, and independent replay;
it does not authorize installing or releasing the retained producer.

Require a zero-trial native preflight before live proposal admission and provider
dispatch. Bind its evidence to the run, grant, controller/runtime and manager
context, and reuse the final continuation observer rather than introducing a
second observer. A passing preflight is necessary evidence, not spend authority
or proof that the complete research run will finish.

## Consequences

Development comparisons are not fresh validation, including when they cover the
whole corpus. Older campaign identities remain readable without new required
fields. This bounded controller does not establish unattended manager operation,
automatic restart, or quota-reset recovery. Those require separate runtime proof.

The rehearsal rule uses resources per successful workflow. Its qualification does
not make it a sensitive general-purpose improvement detector. Changing the rule,
task set, evaluator, or authority requires a new frozen research definition.

Goal API readings and local traces remain trusted operator inputs. Their hashes
detect changes; they do not authenticate their origin. Revisit this boundary
before claiming protection from a writer of those files.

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
