---
title: Independent confirmation of relative-path guidance
objective: Test whether retained guidance reduces cost on tasks unused by adaptive research
type: feat
status: proposed
builder: same-session
date: 2026-10-13
origin: conversation
---

## Objective and background

Run one prespecified comparison of the relative-path guidance retained at
`d72f1993a95350db80353f95c76a1fb3fa6f9282`. The candidate is the product source
at `d0265d318d578c61c9b17592c8b90cd9865fa347`. The control is that exact
source with only these two sentences removed from `AGENT_REFERENCE` in
`src/protocol.rs`:

> Relative file paths start from the command's current working directory, not the repository root.
> Try a supplied relative path unchanged before adding parent directories or changing directories.

The product tree at d0265d31 equals the retained product tree. The guidance
was previously inconclusive at 167be631 and 2d39c2a8 before its retention at
d72f1993. This comparison does not select another revision or tune the text.

Requirements:

- R1: use every supported core task that no earlier adaptive research run
  started. Count interrupted starts as prior exposure too.
- R2: isolate the exact two-sentence intervention; keep task contracts,
  graders, model, route, runtime limits and all other product source equal.
- R3: freeze this protocol and task identity in Git before any comparison
  outcome is available. Preserve every result, including failures and unused-md
  attempts. No retries, replacement trials, optional stopping or post-result tuning.
- R4: account for both canaries and comparison trials through receipt replay
  within the standing allocation. At most 100 attempts and $10 API-equivalent
  allocation; the planned grid uses 74 attempts.
- R5: report confirmation evidence without changing research retention or
  granting promotion. `promotion_allowed` is always false.

### Task selection and its limits

The identity-only audit covered the 15 standing research roots and both closed
rehearsals: 886 started-attempt records. Their union of core task IDs is
T1, T2, T9, T10, T17 and T22. No expected answers or task outcomes were read
to select this comparison. Selection subtracts that union from
`bench.manifest.CORE_TASK_IDS`, not from the larger task registry, which also
contains non-core task IDs.

`bench/confirmation/task_ids.json` contains all 18 remaining tasks:
T3, T4, T5, T6, T7, T8, T11, T12, T13, T14, T15, T16, T18, T19, T20, T21,
T23 and T24. Its logical identity is SHA256
`2aae1e5ccdf645697466472ba011f19d87466ad70796ba2e306e52c3d9145d8c`,
over the UTF-8 compact JSON array with no trailing newline. A launch must bind
the complete identity-only coverage record and the Git objects for the corpus.
New prior research exposure invalidates this selection before launch.

These tasks appeared in the historical full benchmark. They are unused by the
adaptive research loop, not a never-seen corpus or proof of independence from
all earlier human work. Existing development records must continue to say
`prior_exposure_acknowledged=True` and `fresh_validation=False`.

Out of scope: another research run, another hypothesis, a Goal or continuation
proof, promotion, installation, publication, grader repair, accounting
settlement, and changes to the frozen adaptive selection policy.

## Architecture Decision

Compose the existing paired development-campaign route. Add a small
confirmation-specific record and analysis over its verified attempts. Do not
extend `ResearchSpec`, which deliberately requires six tasks and four
repetitions (`bench/research.py:239`).

The rejected alternative is to disguise the comparison as an adaptive research
iteration. It would either require changing that frozen policy or falsely label
its source of authority. `CampaignConfig` already permits the needed task
subset, paired producers and zero retries (`bench/manifest.py:103`).

Directional data flow for review:

```text
Frozen protocol + task selection + exact source difference
    -> existing CampaignConfig / consent / producer pins
    -> paired canary -> paired development campaign
    -> existing AttemptStore / report_campaign receipt verification
    -> confirmation analysis and accounting projection
    -> standing envelope reader and evidence-only conclusion
```

The campaign-to-envelope connection does not exist yet. The current envelope
reader accepts research reports only. A campaign outside its discovered roots
would be omitted; a campaign passed to the research parser would be refused.
An explicit confirmation member and receipt-replay adapter are required before
spending. The private allocation reader is a separate authority boundary; its
extension requires approval before implementation. No reader or policy was
changed while writing this protocol.

### Contracts

**C1 — Frozen comparison.** Candidate: d0265d31. Control: a new local Git
object derived from d0265d31 with exactly the quoted text and its following
blank line deleted, and no other changed byte. Bind both complete trees and
the intervention assertion. Build both through `build_pinned_condition`.
The control is an experimental ablation, not a proposed release. Its unchanged
tests include assertions for the deliberately removed text; do not claim the
control passes those assertions, remove them, or treat their expected mismatch
as an unplanned product regression. Verify the actual retained checkout normally.

**C2 — Schedule and runtime.** Two repetitions of all 18 tasks in both roles,
plus one new canary per role: 72 comparison attempts and 2 canaries. Use
`serial_schedule`, seed 1729, which randomizes condition order inside each
task/repetition pair. Do not inspect interim comparisons to alter the schedule.
Use Claude Code 2.1.283 with model `claude-haiku-4-5-20251001`, the existing
subscription route, null effort, thinking disabled, reference guidance,
30 turns, 180 seconds per trial and zero retries.
Bind the existing runner executable, runtime, toolkit, harness and grader
identities. All operating limits remain unchanged. No provider fallback.
The current harness identity is
`da4d068b9f6b7ffd7646276119bdbe94ad8ca48bc38250491c6d08ade4aecbfd`;
the adaptive controller remains
`badf807dd50c661ccfa5c1c8c7537167083a96e603b53c404ea15eddb52f638c`.

**C3 — Budget and faults.** Include canary costs and attempts exactly once.
Use disjoint child allocations of $0.20 for two canaries and $9.80 for the
72 comparison attempts, retaining the existing $0.10 per-attempt reservation.
No unused child allocation is transferred. These are admission allocations,
not guarantees of a provider-enforced invoice ceiling. Any observed excess,
unknown usage, infrastructure error, permission denial, unfinished attempt,
timeout or failed canary ends this comparison before another start. Keep all
receipts and reservations; do not estimate missing usage or release a hold.
Use existing finite step bounds and owned-process cleanup. No retry.

**C4 — Analysis and decision rule.** Analyze only after all 72 comparison
attempts are complete, gradeable and receipt-verified. Canary outcomes are
prerequisites, not observations in the treatment comparison. For each role,
success is the existing workflow-success disposition. Cost per success is
the sum of receipt-measured USD for *all* its comparison attempts, including
failures, divided by its successful-attempt count. Do not use successful-pair
costs as the primary endpoint.

For each task, aggregate its two repetitions into success count and cost.
Enumerate all 2^18 ways to swap baseline/candidate labels for whole task
clusters, keeping the two repetitions together. For each labeling compute:

- Success statistic: candidate successes minus baseline successes.
- Resource statistic: baseline total cost times candidate successes minus
  candidate total cost times baseline successes. Positive means lower candidate
  cost per success when both denominators are positive.

Exact one-sided probabilities include ties and the observed assignment.
They are fractions of the full enumerated labelings, not normal approximations.
Treat the sharp-null, within-task exchangeability assumption explicitly; this
does not prove arbitrary deployment effects or population non-inferiority.

| Outcome | Frozen condition |
|---|---|
| Confirmed | Both roles have successes; candidate has no observed success loss on any task; candidate cost per success is lower; resource-benefit one-sided probability is at most 0.05. |
| Not confirmed | Success-loss one-sided probability is at most 0.025 with strictly fewer candidate successes, or resource-loss one-sided probability is at most 0.025 with strictly higher candidate cost per success. |
| Inconclusive | Neither rule is met, or either role has zero successes. |

The two adverse endpoints share a 0.05 familywise threshold by their 0.025
cutoffs. The confirmation rule is a subset of a single 0.05 resource test under
the sharp null; the observed-success guard adds no affirmative endpoint.
It is not a statistical guarantee of unchanged correctness. Report per-task
successes, total costs, cost per success, both directional probabilities,
tokens and tool calls. The latter measurements are descriptive, not alternate
ways to pass. No effect-size or detection-power claim is made before measuring
variance on these tasks. A valid small comparison can remain inconclusive.

An offline synthetic rank probe enumerated all 256 labelings of eight task
weights, producing 10 labelings at the 0.05 cutoff (3.90625%). Eighteen equal
favorable weights give probability 1/262144; all ties give probability 1.
This checks the rank calculation only, not the unbuilt confirmation program
or power on real tasks. No real task outcomes were used in this probe.

Operational failure produces an invalid comparison with no authoritative
scientific verdict, rather than `not confirmed`. Publish the fault and all
known spend. The adaptive retention rule remains untouched.

**C5 — Evidence and accounting.** The confirmation manifest binds protocol,
task selection, source pair, both child campaign identities, caller approval,
and the implementation identities that wrote and replay its records. Decode
new boundary records with duplicate-key rejection and closed fields. Existing
AttemptStore and campaign report replay remain the authorities for receipts,
grades and integrity. The new result owns only the scoped confirmation claim.

The envelope must discover the comparison exactly once, verify it using its
recorded implementation, and account for both child campaigns. It must not
reinterpret a confirmation ID as a research ID, accept saved totals as proof,
or widen the run-11 settlement. Missing, edited, mis-bound, duplicated or
unknown records hold accounting. Preserve old records and their replayed
values byte-for-byte; derive monetary sums through `estimated_usd_total`.
`promotion_allowed=False` and `launch_authority=False` in every report.

### States and observable actions

| State | Requested action | Observation and durable effect | Duplicate / race rule | Test |
|---|---|---|---|---|
| No manifest | Prepare | Refuse unless protocol, coverage and source bindings pass; then freeze records without a provider call. | Write-once identity, existing campaign locks. | preparation boundaries |
| Prepared | Start canary | Require supplied matching grant; persist start before spawn. | Existing campaign lock refuses concurrent start. | grant and durable-start boundaries |
| Canary complete | Start comparison | Require both canaries pass, current bindings and remaining allocation. | One pending trial per call; no unfinished-trial replay. | prerequisite and budget boundaries |
| Partial, no fault | Advance | Run the next pending scheduled trial; persist its evidence. | Same exact manifest and grant only. | complete-grid test |
| Fault or interruption | Any further start | Refuse; save bounded reason; preserve costs and unknown reservations. | No automatic retry or fallback. | fault-stop test |
| Complete | Analyze / replay | Recompute evidence-only verdict and account every attempt. | Replaying cannot launch, mutate evidence or promote. | independent replay test |

A scientific verdict exists iff the complete paired evidence satisfies C4.
A zero-start preparation failure is not a task failure. A completed budget-limit
receipt must not authorize a replacement attempt. Those are distinct from both
an unstarted planned trial and an unfinished paid trial.

Naming: reuse `CampaignConfig`, `CampaignSpec`, `LiveRunGrant`, `AttemptStore`
and `report_campaign`. Introduce a confirmation manifest/report only because
the runner and envelope need the separate purpose and identity. Keep adaptive
research names and policy unchanged. No new dependency or generic scheduler.

### Oracle boundaries

| Rule | Authority / inspected surface | Outcome | Adjacent counterexample | Locking test |
|---|---|---|---|---|
| Unused task | Frozen coverage inventory, started task IDs only | Refuse exposed task | Historical non-research benchmark exposure is disclosed, not excluded | selection boundaries |
| Correctness | Existing workflow disposition for every completed trial | Success count | Operational error cannot become semantic failure | fault-stop test |
| Resource benefit | Receipt costs of every comparison attempt, C4 | Evidence-only verdict | Cheaper successful subset with costly failures does not establish lower cost per success | all-attempt-cost test |
| Budget | Existing receipt aggregation and C3 child grants | Stop before another start | Unstarted planned trial is not spend | allocation boundaries |
| Promotion | Explicitly absent from this comparison's authority | Always false | A confirmed comparison still cannot promote | no-promotion test |

## Implementation Units

### U1. Freeze and analyze the independent comparison

- Goal: enforce R1, R2, R3 and R5 through C1, C2, C4 and C5.
- Dependencies: none.
- Files: create `bench/confirmation.py`, `bench/test_confirmation.py`;
  read `bench/confirmation/task_ids.json` and existing campaign/report APIs.
- Approach: a closed manifest plus exact task-cluster permutation analysis;
  use existing record parsers and aggregation rather than another grader.
- Tests: altered task set or source difference refuses; positive uniform
  cost reduction confirms; identical costs remain inconclusive; adverse
  success/cost examples do not confirm; zero successes and unknown usage cannot
  create a verdict; exact-null enumeration is conservative at the declared
  threshold; tied probabilities include ties; promotion is always false.
- Verification: planted defects in each boundary turn the intended tests red.
- Checkpoint: auto — synthetic records exercise all three scientific outcomes
  and the separate invalid-execution outcome without a provider call.

### U2. Connect confirmation receipt replay to the allocation

- Goal: enforce R4 through C3 and C5.
- Dependencies: U1; approval to extend the caller-owned allocation reader.
- Files: modify the caller-owned envelope replay script and its tests; add
  a confirmation replay entry point in `bench/confirmation.py`.
- Approach: explicitly dispatch the new manifest kind; keep existing research
  dispatch, historical hashes and settlement validation unchanged.
- Tests: include canary/failed-trial costs once; duplicate, malformed, altered,
  wrong-source and unknown-usage records hold with no available allocation;
  historical reports, totals and settlement remain exactly equal before/after;
  a stopped comparison never replays as launchable.
- Verification: every guard has a planted-defect failure; prior evidence stays
  byte-identical; independent replay matches the new report.
- Checkpoint: approval boundary — no trial before the accounting extension
  passes its tests and the existing sequential benchmark gate.

### U3. Execute the frozen comparison once

- Goal: obtain R1–R5 evidence without promotion.
- Dependencies: U1 and U2.
- Files: new immutable caller-owned comparison records and report; no changes
  to existing run, launch, ledger, task or grader records.
- Approach: build the exact source pair serially with one Cargo job; bind
  the frozen protocol commit; package tasks without printing answers; refresh
  allocation, run canaries, then advance the fixed grid one trial at a time.
- Tests: offline synthetic execution proves fault-stop, complete-grid,
  accounting and independent-report behavior before live use. Normal retained
  product verification must pass. Preserve every failed check as evidence.
- Verification: after the last attempt, refresh the envelope and publish the
  C4 result, all attempt counts and C3 spend with promotion false.
- Checkpoint: auto — complete receipt-verified comparison, or explicit terminal
  stop with no retry, no fallback and no scientific conclusion.

## Risks and dependencies

The accounting connection is not implemented and is the launch blocker.
The existing runner signatures support this design by source inspection;
confirmation-specific integration has not been executed yet. The full
sequential benchmark gate and retained product checks remain required.

Eighteen task clusters give limited power. Repeated outcomes can be noisy;
the observed per-task success guard can make a real resource improvement
inconclusive. Do not weaken that rule after seeing results. The historical
full-benchmark exposure prevents a claim of a completely fresh holdout.

Cost per success intentionally includes failed-work cost, but it can improve
because success increases rather than because each attempt becomes cheaper.
Report total cost per attempt separately to make that distinction visible.

Changing reporting source later can invalidate replay unless the original
implementation remains available. Bind and verify the original implementation
before accepting a later reporter; never use a cached total as a fallback.
No old record migration is authorized or required.

The public API, native tools, Markdown semantics and adaptive controller stay
unchanged. Any change needed outside these units is reported before action.
