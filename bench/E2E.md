# E2E map — CLI evaluation and bounded research

The operator surface is the Python campaign/research CLI; producers are explicit
md binaries, and native transport is a preserved Claude Code executable.

## Environments

| Environment | Reach | Ready when | Build identity | Accounts | May write |
|---|---|---|---|---|---|
| Local offline | Python script/module subprocesses | Required locked dependencies and producer pins verify | Checkout commit and frozen source hashes | None | Test-owned temporary roots |
| Local native fixture | Preserved Claude Code 2.1.283 with an IPv4 loopback response server | Binary digest, native boundary and local endpoint verify | Runner digest plus evaluator/producer identities | None; isolated synthetic configuration | Test-owned roots only |

No deployed service is part of these tests. Real provider execution is a separate,
owner-authorized workflow, not an E2E prerequisite.

## Scripted checks

Use the interpreter containing `bench/requirements.lock` dependencies. Default
pytest discovery runs the offline tests, never the `local_test_*` native fixtures.

```sh
python -m pytest bench/test_research.py bench/test_campaign_config.py bench/test_command_policy.py
```

The research decision rule is checked by `test_stats.py` (exact arithmetic, enumerated nulls and two counterexamples), its power
diagnostics by `test_power_diagnostics.py` and `test_attempt_records.py`, the native lifecycle proof by `test_research_continuation.py` and `test_research_preflight.py`
(the proof fed with the launch controller's own output is in `loops/research-supervisor/test_control_research.py`), and
historical routing by `test_research_replay.py`. A synthetic complete schedule costs about three seconds an attempt, so the
controller tests shrink the schedule (`scale_policy` in `test_research.py`); only `stats.decide` and `research._score` run at
the real 24 tasks by 8 repetitions, on invented receipts. Each `research advance` call reads and verifies the campaign once
(`research._Evidence`) and brings it forward by checking only the attempt it dispatched; `test_research.py` counts that work
and compares the carried-forward evidence with a fresh full load after every dispatch.

Candidate source (pinned builds, product tests, the md binaries they yield) runs only in the
macOS Seatbelt sandbox of `bench/candidate_sandbox.py`. `bench/test_candidate_sandbox.py` plants a
fake answer and fake receipts and requires the kernel's refusal, covers replay calls and the typed
refusals, and scans every `bench/*.py` for process-starting calls outside the sandbox entry point.
Its two cargo tests build tiny crates offline: run them with `CARGO_BUILD_JOBS=1`. The run agent's
product export and Codex profile are checked by `loops/research-supervisor/test_containment.py`;
its Codex tests need the `codex` executable (0.162.0) and start no model session.
The research-run launch and close controller `loops/research-supervisor/control.py` and its durable
records and stop path `records.py` are checked by `test_control.py` and `test_records.py` with doubles
for the accounting replay, the quota read and the sandbox qualification, and real processes where the
check is about a process. `test_control_research.py` runs admit, preflight, submit, advance and close
through `bench/research.py` on the synthetic product of `bench/test_research.py` and starts no provider.
The launch packet, admission wiring, session start, relay start, close and summary of one qualification run
(`qualify.py`, with the terminal, session-discovery and relay-start pieces in `launch.py`) are checked by
`test_qualify.py` and `test_launch.py` with doubles for the terminal, the quota read, the envelope replay and the
relay process. The run's relay and its client script (`relay.py`, `relay_client.py`) are checked by `test_relay.py`
against the controller's doubles and, for the lifecycle, the research controller of this checkout; the passive quota
reader (`quota_reader.py`) is checked by `test_quota_reader.py` against a stub app-server. Three of these tests run
the installed Codex (0.162.0) offline on a throwaway home: one in `test_launch.py` under a seatbelt profile that denies
the network, and two in `test_relay.py` through its `sandbox` command. They are skipped when it is not installed. None
of these tests starts a model session, touches a terminal or opens a credential store.

Collect the native fixtures with `-o 'python_functions=local_test_*'`.
Use only scripted loopback responses. The fixtures require distinct inputs.

- For the current runner, point `MDTOOLS_U5_RUNNER` at the preserved
  Claude Code 2.1.283 executable. The reference edit checks require a build
  supporting `--refs`. Use the verified `current/pin.json` under
  `MDTOOLS_EDIT_PIN_ROOT` with `MDTOOLS_EDIT_SOURCE_COMMIT` set to
  `31800bf2f4c8d224c431d35cee8c80b890c4c3e4`. That producer exercises
  both the reference and saved-snapshot edits.
- Run `test_harness_refactor.py::local_test_baseline_native_suite`
  separately. Its immutable controller at `572abb0a` requires Claude Code
  2.1.272 and `MDTOOLS_U3_PIN_ROOT` with legacy `4d857d2d` and compact
  `6daa2d8f`. The captured-stream test in `test_harness_json.py` reads
  the original 2.1.272 fixtures from `MDTOOLS_U4_CAPTURED_ROOT`.

`local_test_research_cli_scripted_campaign_and_retention` drives the
research CLI through registration, both canaries and one assessment.
After the requested pause, both advance and report must return exit 1
with the same held state and no decision. An early permission denial may
stop a writer before its cumulative usage receipt arrives. The full captured
stream and the bytes received by a live reader are checked separately.

On macOS, wrap native fixture checks in a network-only sandbox allowing loopback
and denying other outbound connections. Confirm both local success and external
denial; this test guard is separate from the normal per-Bash native sandbox.
The process monitor invokes the system's setuid `/bin/ps`, which needs a narrow
`process-exec` exemption with `no-sandbox`; only its PID/group/state listing is
used. The Bash launcher also needs this exemption for `/usr/bin/sandbox-exec`
so that macOS can install the separate Bash profile. Check the wrapper with the
trusted scripted commands, not arbitrary model output. This composition was
checked on macOS 26.4; it is a fixture guard, not a new security boundary for
untrusted commands. The test controller and model CLI retain the outer network
restriction, and Bash receives the production native profile.

## Decision rule and power diagnostics

A research run tests one hypothesis over every one of the 24 tasks, eight repetitions per task per arm, plus the two
canaries: 386 attempts at most, with no retries and no early stop for either success or failure. An incomplete schedule
has no scientific label. The label comes from `bench.stats.decide` alone, for the one route the definition names
(`route`, `resource` or `correctness`), from the complete frozen panel of 192 task-paired observations (`decide` takes the
tasks and the repetitions as the horizon and refuses any other panel: a missing or extra task, a task with fewer, more or
other repetitions, a pair filed under another task, two experiments, or an unknown cost or success):

- The rule is a set of fixed-horizon product tests. A test multiplies one nonnegative factor per pair into an evidence value;
  when the pairs are independent given the frozen candidate and the null holds, the expectation of the product is at most
  one (arithmetic-geometric mean), so by Markov's inequality it reaches a threshold T with probability at most 1/T, for every
  distribution of the pairs and with no estimated variance or normal approximation. A test passes when its
  evidence is at least its threshold, compared on exact integers and fractions (`stats.reaches`); a margin, a cost and a cap
  are never floats there, and equality at the threshold passes. Nomination tests pass at 200 (alpha .005); each of the two
  rejection components passes at 400, which splits the same .005 between them.
- Success: with X the candidate-minus-baseline success of a pair, in {-1, 0, 1}, counts G (gains), L (losses) and T (ties)
  give the evidence against mean(X) <= mu0: the equal-weight mean of the sixteen products of `1 + lambda_j * (X - mu0)`,
  `lambda_j = j / (16 * (1 + mu0))`, j = 1..16 (`stats.success_evidence`). With `mu0 = u / v` and `D = 16 * (v + u)`
  it is `sum_j (D + j(v-u))^G (D - j(v+u))^L (D - j u)^T / (16 * D^192)`, an exact integer sum. The bets are fixed before
  the data and averaged; a maximum over them is not a test. The resource route nominates with `mu0 = -margin`
  (non-inferiority, ten points), the correctness route with `mu0 = 0` (superiority). The all-ties panel passes both
  non-inferiority margins and not superiority; at ten points no gain and at most six losses pass; superiority with no losses
  needs ten gains.
- Cost: the cost tests read a **capped development utility**, each attempt scored `min(cost, B)` with B = $0.10
  (`research.POLICY["cost_support"]`, provenance `approved_bounded_metric`). A raw receipt cost has no verified upper
  bound (a complete attempt may exceed its allowance), so no test on raw dollars is valid; the capped score certifies no
  raw saving, and its approval is for the development screen only. With b and c the capped baseline and candidate costs of a
  pair, `resource` nominates a saving, score `(b - c) / B`, and rejects a rise, `(c - b) / B`; `correctness` nominates a
  cost within the tolerance, `((1 + tau) * b - c) / B` with tau = 3/16, and rejects a cost beyond it,
  `(c - (1 + tau) * b) / ((1 + tau) * B)`. Each is one fixed bet: the evidence is the product of `1 + score` over the
  pairs (`stats.cost_evidence`), exact from the decimals the receipts wrote (`stats.receipt_amount`: `0.1` is one tenth,
  not its binary float), and a zero factor makes the product zero. Every score is at least -1 because of the cap. Without a
  usable cost support (none given, or a provenance that is not `approved_bounded_metric`) no cost test exists, nothing is
  nominated, and the reason is `cost_support_not_established`; a success-loss rejection is still given.
- `resource` nominates when the non-inferiority test and the cost-saving test both pass, and rejects when the success-loss
  test (the success test on -X at `mu0 = +margin`, ten points) or the cost-rise test passes. `correctness` nominates when
  the superiority test and the cost-tolerance test pass, and rejects on a success loss beyond its five points or a cost beyond
  the tolerance. A rejection by success loss takes precedence over one by cost, and both outcomes are in the report. A
  nomination and a rejection of one quantity cannot both hold (checked over every gain, loss and tie count of the 192 pairs;
  for cost, a pair's nomination and rejection factors multiply to at most 1.0075, so the two panel products multiply to at
  most 1.0075^192, about 4.2, far short of the 80000 both would need);
  if they ever do, `decide` raises `DecisionFault` and gives no label. Anything else is
  inconclusive: failure to establish a requirement is not equality. The margin belongs to the route
  (`research.POLICY["success_margin_points"]`). Unknown usage, a permission denial, a transport error, a timeout or missing
  evidence is an operational hold and never a task failure; a fully accounted `budget_exhausted` attempt stays a task failure.
  Zero successes in an arm leaves its cost per success undefined.
- `nominated` permits independent validation and nothing else. It never replaces the incumbent: a decision has no
  retained source, and no saved record moves the incumbent. The report prints the limitation that the mean does not
  protect any single task (one broken task costs 4.167 points; the resource route accepts a mean loss of up to 10 points,
  as much as 2.4 completely broken tasks) and keeps every task's outcome.
- The labels are `stats.LABELS` and the reasons of a scored run `stats.REASONS`; a run rejected before any trial has the
  reasons in `research.PRECHECK_REASONS`. `records.Scientific` holds a label from that vocabulary (or none) and the route.
- A report with a completed assessment carries `assessment` (the decision with its four gates, each with its kind, tested mean
  or score, evidence, threshold and whether it passed; the target, the cap and its provenance; the margin, tolerance and
  pair and task coverage; the raw cost difference in dollars and, as its own named field, the capped one; the guarantee
  status; per-task outcomes with each arm's mean tokens, Bash calls and elapsed seconds; per-arm totals with cost per
  success; `cost_report` with each arm's raw and capped mean cost, largest raw cost and number of attempts above the cap;
  the limitations; and the diagnostics) and `measurements`, keyed by `research.MEASUREMENT_KEYS` and built from the same pairs
  the rule used: candidate minus baseline equal-task means of the run's own tasks, with a percent relative to the baseline's
  mean and undefined (null) against a zero baseline. `cost_difference` is always raw dollars. The Bash-call quantity is
  `bash_call_difference`, because only Bash calls are counted. A run rejected before any trial carries neither.
- The report prints these two statements as they are (`research.SCOPE_STATEMENT`, `research.GUARANTEE_STATEMENT`):

  > Development results concern this fixed 24-task panel and pinned evaluation model. A nominee is selected development
  > evidence, not independently validated general improvement. Its observed effect is subject to selection bias; the amount
  > and sign of bias in an individual estimate are unknown.

  > For a frozen candidate on fresh, complete, independent paired repetitions, the specified endpoint tests are uniformly
  > level .005 for the fixed-panel mean targets under their stated support assumptions. Requiring both endpoints gives a
  > conditional false-nomination probability at most .005 for a proposal that fails at least one route requirement, without
  > endpoint independence. Across at most ten proposals, a union bound gives at most .05 if these conditional assumptions hold
  > at every slot. Adaptively choosing candidates from prior feedback does not remove the need for that conditional validity.
  > Neither this statement nor a simulator proves independence, cost support or unseen-task generalization. Missing support
  > prevents a valid cost gate.

  The status line is `fixed_panel_guarantee_conditional` when the cost support is approved and, until then,
  `exploratory mechanism diagnostic; not nomination-eligible`.
- The diagnostics are descriptive and nothing reads them back into the label: a separately labelled task-clustered standard
  error over the task effects, pair counts, within-task arm covariance and correlation (undefined when an arm does not
  vary), and the success and cost differences of contiguous repetition blocks that keep whole pairs. They give no interval,
  power or detectable-effect figure: the rule has no variance estimate to base one on.

`stats.RULE` is the rule as data (thresholds, bets, scores, contrasts and the digest of the code that applies them),
`stats.RULE_SHA256` its identity, and both are part of the policy identity (`research.POLICY`, with the margins, the
tolerance and the cost support), so editing the decision code (`stats.DECISION_CODE`, a comment included) or any constant is
another rule and another policy. No constant of the rule is chosen from simulation.

`bench/power_diagnostics.py` is the one offline tool that simulates the rule. It reports power, never validity: a decision
rule's guarantee is the argument above, and no number here changes it.

    python -I bench/attempt_records.py RUN_ROOT ... --output RECORDS.json
    python -I bench/power_diagnostics.py RECORDS.json --workers 12 > power.json

The first reads the assessment attempt results under the given run roots through the typed decoder and writes one record
per attempt (task, cost, success, run, repetition, role, receipt digest; unknown stays null) as canonical JSON. The second
draws studies from four worlds built from those records (empirical and smoothed A/A, cheap failures, and shared run shocks,
whose pairs are not independent and which is only a dependence sensitivity check) and runs the same `stats.decide` on them.
A success cell states its true effect as `mean_success_gain_points`, spread over the tasks in proportion to their headroom
(one task fixed adds its own headroom, not 1/24); a cost cell states a nominal raw cut. Because the cost tests read the capped
score, every cell also reports the expected effect it actually tests, computed analytically from the world after the cap
and the scaling (`expected`: the success difference in points, the capped means of both arms, the capped cut that remains
and the probability an attempt exceeds the cap), beside the Monte Carlo draws. The power of each endpoint and the joint power of
each route are reported apart (a route's joint power cannot exceed either endpoint), each with its standard error and a Wilson
95% interval, and `review` says in which worlds the resource route's joint power at a true 20% nominal cost cut is below 80%.
The defaults are 2000 draws per cell, seed 1729, the policy's repetitions, margins, tolerance and cap, and every task.

## Historical report replay

`python -I bench/research_replay.py RUN` recomputes a research report without
admitting proposals or starting trials. A strictly parsed identity header (the controller and harness hashes, the
product location and the source commit) is read from the saved definition first, and the saved grant must name the
definition's identity before any source runs. If the header's controller and harness are the current ones the current
controller verifies everything. Otherwise the benchmark Python source is exported from the commit the definition
records and that original controller, in an isolated interpreter, verifies the whole specification, grant, receipts and
report. No current policy is applied to a definition an earlier controller wrote, and there is no migration or general
legacy mode. The commit is `controller_source_commit` for a definition that names one; a definition recorded before that
field existed keeps exporting from its `initial_baseline`. A definition names `route` and `controller_source_commit`
together or not at all. One that names neither is a legacy definition: it runs code from a commit it names, so it is
accepted only if its (controller hash, commit) pair is in `research_replay.HISTORICAL_CONTROLLERS`, the committed closed
table of the fifteen research runs and the confirmation recorded so far, and a pair outside it is refused before any source
runs. The confirmation's own replay (`confirmation.replay_confirmation`) reads the same table. A new definition is bound by
admission instead: `research.check_research` (read-only: the supplied grant names the definition, the evaluator and policy
identities are the running ones, and `controller_source_commit` holds, byte for byte, every controller source file that
runs now, meaning the benchmark Python modules other than tests and `requirements.lock`) is what `control.py` runs before it
spends a study slot, and `research.controller_source_fault` reports the controller part of it without raising. The launch
controller pins that commit under a git reference at admission so the repository cannot collect it. `research.py init`
runs `check_research`, `prefetch_dependencies` (the offline `cargo fetch`, which writes nothing under the research root) and
then `initialize_research`, which only publishes. A missing source commit, a repository that has moved, an unsafe export or a
recorded controller hash that the commit does not hold is a refusal, never a crash and never a cached report.

To verify a saved report, supply `--saved-report REPORT.json` together with
`--controller-sha256 DIGEST`. The claimed controller must match the run, and
every saved field must equal the freshly replayed report. This is integrity
checking within the existing trusted-local-operator model, not authentication
against a writer who can replace the repository and all records.

Use an interpreter with the locked benchmark requirements available under
Python isolation (`-I`); packages present only in the user site are not visible
to the historical reporter. A missing dependency is reported using a fixed
public module label. Child tracebacks and arbitrary exception text are not
forwarded into accounting diagnostics.

Historical reporter children have an explicit 3600-second deadline. The two
Git-export commands have 1800-second deadlines, and inspection keeps its
1 MiB bound per output stream. A child or export timeout reports only
`report_replay_timeout`; accounting must hold with unknown available usage and
no next-run allocation. Other producer inspections use an 1800-second
default. Virtual slow-producer tests exercise completion inside the historical
deadline and refusal beyond it without depending on machine load; export
timeout tests cover both Git commands without exposing their captured text.

`test_research_replay.py` covers current and historical controllers (the historical one has a controller commit that is not the
incumbent), every top-level report field, added fields, false controller claims and edited run identities. A stand-in
controller covers definitions recorded before `controller_source_commit` existed, which no current class can decode:
header parsing, a wrong commit or controller hash, an edited definition, an unsafe export and a missing source.
The Cargo boundary tests in `test_research.py` observe the actual
toolchain child environment for release builds and candidate product tests;
both must receive `CARGO_BUILD_JOBS=1` regardless of the parent's setting.

## Grader audit

`python -I bench/grader_audit.py [--root DIR] [--tasks T1,T2] [--commit SHA] [--output-dir DIR]` audits the
frozen task graders without editing them or regrading any record. It reads the registry, inputs and expected
outputs through the harness's pinned reader at one commit (`HEAD` of the root unless `--commit` names a full
commit id) and refuses to start when the root is a symlink, the commit is not named in full, or the corpus paths
of the working tree differ from the commit. For each task it stages disposable worker trees outside the checkout
and passes every artifact through the harness's own `capture_and_grade`, so the audit reads back the same file
and reaches the same `grade_submission` call as an attempt does. Four artifacts are graded. The oracle is the
expected output and must pass. Wrong artifacts undo, corrupt or partly keep each required edit (or corrupt,
retype, drop or reorder JSON values). No submission is an untouched input or an empty response. Unintended
changes alter, delete or append outside the edit, empty the file, add a JSON item or key, or wrap the answer in
prose. All but the oracle must fail. A task whose correct outcome leaves the input unchanged keeps its
no-submission check: doing nothing differs from the correct response by the response alone.

The full report goes to a new file under `bench/results/grader-audit/` (git-ignored; an existing report is never
replaced). It records the commit, the harness identity, `grader_sha256` and `dependency_lock_sha256` as
`ExperimentSpec` names them, the layout disposition table, and per check the grades, reason codes, probe labels
and coverage counts. Stdout holds a projection: task id, artifact family, one verdict per check, counts, the
report path and `exit_code`. Every reason, probe label, verdict, artifact kind and error code must come from a
closed vocabulary before anything is printed or written, and a grader reason outside the scorer's own reasons
becomes `unrecognized_reason`; a final scan also refuses a document that repeats an expected line of ten
characters or more, as written or as JSON escapes it.

Verdicts are `ok`, `weak` (a grader accepted a wrong artifact, rejected the oracle or could not grade a probe,
including a probe that documents a limit), `not_derivable` (nothing to corrupt), `not_required` and
`not_observed`. `limits` list what a grader cannot see by construction: staged files the harness never reads
back, extra keys that a required-key list projects away, and blank-line layout under parsed-block comparison.
`LAYOUT_DISPOSITIONS` in the audit module records, per parsed-block task, whether the task text requires a
blank-line change. A layout-only probe that is accepted is `weak` for a `required` task, a documented limit for
an `unconstrained` task, and `not_observed` for a task with no disposition; `not_observed` is listed in the
summary and does not set exit status 1. Exit status: 1 when any check is `weak`; 2 when the audit could not
finish (invalid or unreadable fixture, an artifact it could not derive, an unpinned or drifted corpus, a report
it would not print or could not write); 0 otherwise.

For new comparisons, the duplicate-section task (T3) requires the preceding text to touch the
`## Changelog` heading without a blank line. The scorer checks the actual heading against the preceding block using
the original physical lines. A heading inside a code fence does not count.
Other block separators retain their original treatment.

The controller binds this rule when it loads the task. The effective task and answer-policy
hashes include `no_blank_before_heading`. The original registry, prompt and expected file stay
unchanged because historical controllers verify their pinned corpus against the checkout.
Run `python -I bench/grader_audit.py --tasks T3` to exercise the required edit and its negative
controls. Historical replay preserves the previous grades.

`test_grader_audit.py` builds synthetic tasks in temporary Git repositories. It plants graders that accept
wrong artifacts, accept no submission, ignore outside changes or crash on one probe, corrupts fixtures, and
removes each audit guard in turn. It compares the audit's staging and grading with real `run_agent` attempts
(a chatty final text, an edit to a second file, several inputs), checks that `harness.py` calls the grader from
one place, and checks the audit's reason and error vocabularies against the literals in `neutral_scorer.py`,
`harness.py` and the audit module.

## Maintenance hang limits

These limits allow slow local preparation and cleanup. They do not change the
trial timeout recorded in a campaign, its attempt/spend limits, or grading.
Short test deadlines that deliberately inject faults remain short.

| Operation | Deadline |
| --- | ---: |
| Producer metadata, runner version and subscription status | 1800 seconds |
| Offline CLI capture and source Git inspection | 1800 seconds |
| Native launcher warm-up | 1800 seconds |
| Release build | 14400 seconds |
| Dependency cache and product checks | 28800 seconds |
| Historical reporter child | 3600 seconds |
| Historical reporter Git export, each command | 1800 seconds |
| Owned-session stop loop and bounded child reaps | 300 seconds |
| Process inventory, registry acquisition, public-task projection, platform capture | 1800 seconds |
| Trial pipe drain after forced execution stop | 300 seconds |
| Controller preparation and advance, each | 172800 seconds |

`test_hang_deadlines.py` checks the values at execution boundaries and injects
expiry without waiting for the full duration. Existing replay tests check
completion inside the reporter deadline and refusal beyond it. Timeout remains
a failure; a longer limit grants no retry and admits no partial evidence.

The controller uses a native main-thread deadline around preparation and advance.
Nested deadlines cannot extend the enclosing step. Two days is an operating
allowance for slow serialized work, not permission to extend a trial. Expiry
unwinds the process owners, stops new owned descendants and uses finite cleanup
waits. Reaps close pipes explicitly instead of entering an unbounded Popen exit.
Process creation and uninterruptible kernel calls still depend on the operating
system delivering cancellation; these are application bounds, not a hard real-time
guarantee. Cleanup failure remains a fault, never proof that all children exited.

Metadata uses a half-hour window to tolerate cold execution and scheduling delay.
Child reaps and trial pipe draining after forced cleanup get separate five-minute
windows; neither permits further trial work. Metadata capture keeps its original
deadline while draining output after child exit. Replay through `research_replay.py` has a
one-hour outer bound for both current and historical controllers. No expired
operation retries or uses a cached report.

New runs write immutable controller-step start and outcome records. Outcomes
contain a fixed hold/reason code and failed phase, not exception text. An unfinished
step also holds on replay. A saved fault prevents another advance or proposal;
an explicit operator stop can continue unattempted schedule entries. Historical
runs remain interpreted by their original, identity-checked controllers.

An advance with no proposal asks for a proposal without recording a fault. Process
capture keeps each group leader waitable until group cleanup finishes, preventing
its PID from being reused during signaling. Completed cleanup is idempotent; an
already reaped, untracked owner is refused without a signal. CPython 3.9.6 on
macOS 26.7.1 needs the native `waitid` interface for this non-reaping observation;
the structure follows macOS SDK 26.5. An outer timeout remains authoritative when
inner cleanup also fails, and its saved outcome records cleanup uncertainty.

On macOS 26.7.1, denied group signals use libproc's group-only inventory rather
than starting a whole-host `ps` scan. The leader stays waitable. Query errors,
malformed or possibly truncated data, a missing leader, and any live member
refuse completion. Native buffers retain the one-MiB metadata inspection ceiling;
the existing metadata deadline covers both query calls and member checks.

Timeout diagnostics record spawn, first-byte, drain and cleanup durations without
argv, environment or stream payloads. A null duration means that phase was not
observed, not a zero duration. Trial timeouts remain ungraded with incomplete
usage when no authoritative terminal receipt exists. Tests in
`test_controller_bounds.py` exercise expired metadata, contested locks, held-open
pipes, owned child cleanup, saved-hold replay and fixed diagnostic labels.

## Features

### Declared development pair

- **Reach:** `harness.py --prepare-config`, `--run-config`, `--report-bundle`.
- **Drive:** prepare with explicit baseline/candidate source bindings and exact
  development read consent; run synthetic argv; stop and resume; replay reports.
- **Observe:** unchanged attempt records, selected producer schema bytes in the
  worker, `study_mode: development`, `fresh_validation: false` and no core-study
  claim merely from task count.
- **Writes:** private fixtures, producer receipts and campaign records only.

### Bounded research lifecycle

- **Reach:** `research.py init`, `register`, `advance`, `status`, `report`.
- **Drive:** supply a separate grant, register an exact source pair (one hypothesis per run: a second registration is
  refused), advance in bounded steps and replay the decision. `init` names the route and the controller source commit, and
  runs `check_research`, then `prefetch_dependencies`, then `initialize_research` (which only publishes).
- **Observe:** JSON exit/result agreement, no repeated starts, prerequisite costs
  included, a decision only after the last scheduled attempt (an obviously bad candidate is not stopped early),
  the incumbent unchanged by every label including `nominated`, and
  no saved authorization record accepted as new launch authority. Changing any frozen identity between trials
  stops the next spawn. A call verifies the campaign once and then only the attempt it dispatched; an altered earlier
  attempt is still refused at the start of the next call, before anything is spawned.
- **Writes:** one explicit run root and its declared producer subdirectory.
- **Gotcha:** test receipts are invented. They do not establish live provider
  compatibility, subscription behavior, model quality or native Goal continuation.

#### Checkpoint recovery for development comparisons

A stopped run keeps its original claim, grant, report, charge and terminal
record. It cannot resume its session. Recovery uses a new explicit request,
a new slot and a new private root. The binding pins the previous controller's
`close.json` under `checkpoint_close`. The requested accounting scope must
name that same run. The registered repeat must keep the mechanism, scope,
route, forecast, tests and falsifier unchanged. Its export already contains
the original candidate. The controller accepts only those exact bytes.

`research.inspect_checkpoint` verifies the contiguous schedule from the
canaries onward. It checks the recorded artifacts, grade, usage, producer
and evaluator identities. Both a pass and a failure stay in the schedule.
A known interruption between observations can carry completed work. A
terminal weekly refusal with evidence of zero work leaves one pending
observation. Unknown usage, a missing result or a conflicting stream blocks
recovery. The prior controller's stop and advances must agree with the
replay. A later matching claim prevents a second successor.

The grant binds the original observations by digest. The new controller
copies verified evidence into its own directory, rebuilds the campaign
definition and lets normal admission select the first pending key. The
comparison retains its original spend ceiling. The report gives the combined
counts and cost, with new starts and new charges under `checkpoint`.
The native continuation proof covers the new segment alone. A segmented
result cannot qualify for nomination or demonstrate uninterrupted operation.

`test_research.py` exercises interruptions inside a pair, multiple transfers,
changed evidence, inherited costs and unfinished new work.
`test_control_research.py` exercises separate admissions and closure through
the real controller with synthetic trials. No test grants live authority.

### Zero-trial launch preflight

- **Reach:** after `init`, run `research.py preflight-start ROOT --grant GRANT
  --trace NATIVE_JSONL --goal-reading FIRST_API_JSON`. End that native Goal turn.
  In the automatic turn, save a fresh Goal API response and run
  `research.py preflight-finish ROOT --grant GRANT --goal-reading SECOND_API_JSON`.
  Neither command creates a Goal or starts a trial. The objective must contain
  none of `&`, `<` or `>`: Codex 0.160.0 escapes these in its continuation input.
  This controller first receives the objective in the API reading and refuses
  it at `preflight-start`; it does not create Goals or unescape objectives.
- **Admission:** live `register` and `advance` require a passing preflight and
  `--goal-reading CURRENT_API_JSON`. The Goal must still be active and match
  the proved thread, creation identity and objective. `advance` checks before
  preparation and again immediately before each configured campaign dispatch.
  Missing or invalid proof holds before any provider spawn.
- **Evidence:** both commands require an unused research root: no registered
  idea, started attempt, usage, reservation or accounting fault. They freeze
  `preflight-start.json` and `preflight.json`. The receipt binds the run and
  grant identities, controller/observer source, runtime, host node/platform,
  both API readings and native trace byte bounds/digests. The observer lives
  in the controller, so one source digest binds both. Replay derives the result
  again; it does not trust a saved pass bit.
- **Shared checks:** preflight uses `_native_boundary_context` and the same
  `_native_continuation_records` iterator as final continuation verification.
  Manual input, wrong turn ordering or mismatched automatic-input metadata
  cannot produce a passing receipt. Between turn completion and the next Goal
  input, Goal-update and settings-applied events are refused as manual-resume
  evidence. A new turn without its Goal input cannot pass. The final lifecycle proof below
  starts at this boundary.
- **Host context:** user-role messages whose nonempty kind list contains only
  `environments.environment_context` or `agents_md.instructions` are accepted
  throughout the observed window. They remain in the evidence digest but change
  no turn state. Every automatic turn still needs its own `goal.internal_context`
  input with matching turn metadata and objective. `user.text`, `unknown`
  (including hook prompts), other kinds and mixtures with other kinds are refused.
- **Failure:** preflight records are immutable. A failed live preflight stops
  before trials; it does not authorize repairing the run in place. Synthetic
  campaigns need no live-launch gate, but the native local fixture exercises
  both preflight commands with invented Goal evidence before its first attempt.
- **Limit:** API readings remain caller-supplied trusted evidence, not an
  authenticated Goal API query. Their freshness is an operator obligation.
  The host binding is the observed node/platform, not hardware attestation.
  Passing proves this recorded re-entry path, not overall unattended readiness.

### Faults and interruption

- **Drive:** inject unknown usage, denied permission, an unfinished start, a
  stale baseline, a competing lock, transport failure, failed product tests
  and incomplete decision publication.
- **Observe:** admission holds before another launch; records and unresolved
  reservations remain visible. Rejection never substitutes for an infrastructure
  fault, and missing confirmation trials stay missing.
- **Product checks:** initialization checks the pinned manifests and runs
  `cargo fetch --locked --offline` before any proposal admission. A missing
  cache requires an explicit dependency fetch before retrying. Tests then run
  with `--offline`; exit 101 is a rejected precheck only with a libtest failure
  summary or a coded rustc error diagnostic. Replay checks that diagnostic too.
  Other failures and timeouts hold. Test processes have an owned session;
  cleanup stops their descendants as well as the parent.
- **Admission:** attempt and iteration exhaustion, failed canaries and named
  child holds refuse further work. Protected rename sources remain in scope
  checks. Accounted turn/cost stops remain unsuccessful workflows, distinct
  from infrastructure errors.
- A scored turn or cost limit requires the requested model, complete usage,
  the recorded shell settings and a matching profile for each launch. With
  Claude Code 2.1.283 a cost limit can leave a final tool proposal without
  execution. Replies must cover a prefix of the Bash calls. The number
  of registered Bash evaluations must equal the number of answered calls.
  The registry records the parent process and profile for each launch.
  This check cannot match individual commands to launches. Replay checks
  the registry inventory, the terminal reason and the reported usage.
  Exercise these cases in
  `test_harness_json.py`, `test_claude_containment.py` and
  `test_trial_records.py`. Preserve the original sources for older reports.
- **Launcher preparation:** the Claude Code 2.1.283 shell launcher runs once
  with no arguments before an attempt start is published. Its 1800-second
  warm-up must exit 78 without registration. Wrong exit, timeout, spawn failure
  or unexpected registration stops before provider spawn and removes only the
  fresh unstarted directory after process cleanup. The research controller
  saves a hold for the first fault. Later advance calls replay that hold without
  warming up or spawning again, even when the local fault has disappeared.
  The unstarted directory remains uncharged; a new run needs explicit authority.
  Old reports keep their original controller's warm-up semantics rather than
  being rewritten by this lifecycle change.
- **Missing admission record:** other preparation errors can leave a directory
  without started.json. Campaign and research reporting keep working, expose
  missing_attempt_start, and block admission. The research report marks usage
  unknown; its totals cover only recorded starts/results. No start or usage is
  invented, and the directory stays for inspection. This includes hard process
  interruption and missing-start evidence even when a result file remains.
  These changes alter frozen identities: preparation/reporting changes the
  harness identity and persisted holds change the controller identity. A new
  run must freeze both; old measurements are not rewritten or reinterpreted.
- **Cleanup:** stop only test-owned processes. Never use process-pattern kills
  or remove a shared workspace to recover a test.

### Native lifecycle proof

- **Reach:** `research.py verify-continuation ROOT --start PREFLIGHT_START_JSON`, where the start record is the
  `preflight-start.json` the run saved. The Python entry point is `research.verify_continuation(root, start)`.
- **Drive:** the final verification window begins at the saved preflight-start context, before the first registration.
  After the native turn that started it ends, Codex re-enters the Goal in an automatic turn (as observed in Codex 0.160.0).
  In that flow the run agent sends its typed requests to the launch controller through an execution call, and the
  controller's JSON response is what the call prints. The response of the advance that registers the proposal carries
  research's registration receipt, verbatim, under `detail.registration` (`iteration_id`, `number`, `created`), with
  `created: true` for the run's single iteration (number 1). The response of the advance that finishes the run carries the
  compact terminal receipt under `detail.terminal`: `research_id` and the sha256 of the report replayed at that moment,
  and nothing scientific, so the agent is never shown the label, a measurement or a per-task result. One response may
  carry both. A repeated request is answered with `replayed: true` and neither receipt, so a receipt cannot be obtained
  from a call that did not earn it. A receipt must stay small enough for the host's execution output (under 1 KiB here).
- **Observe:** the supplied start equals the saved one and replays from the trace prefix; the same thread and exact
  objective in the Goal API reading and the native Goal input; distinct ordered turns; runtime-tagged Goal input with
  matching turn metadata; the registration and terminal receipts from the output of execution calls begun in automatic
  turns, in an accepted controller response; the terminal receipt's digest equal to the digest of the report replayed at
  close; no typed or hook-sent input and no manual resume before the terminal receipt. A registration receipt before the
  boundary, one in the first (non-automatic) turn, an idempotent repeat (`created: false`), a receipt that is not an
  execution output, a receipt at the top level of the output or outside `detail`, a refused response, one for another
  iteration or with another number, a terminal receipt for another run or report, a terminal receipt that is the report or
  carries extra fields, a terminal receipt before the registration, and a start from another thread all refuse. The two
  host-context kinds described above do not qualify a turn as automatic. The verified byte range ends at the terminal
  receipt; later completion, user input or errors cannot revoke the proof. New captures stop at the last complete newline
  in the growing rollout; an unfinished final record is excluded, not accepted as evidence. An assistant message or manager
  journal cannot satisfy the check. Optional Goal-update events inside active turns still reject a changed or inactive Goal.
- **Limit of the receipts:** an advance that registers the proposal but then fails shows no registration receipt, and the
  next advance does not register again, so the run cannot earn a native proof and closes as invalid or stopped. The terminal
  receipt binds the report by digest rather than carrying its text.
- **Writes:** it creates no Goal, starts no trial, grants no authority and saves no file.
- **Evidence:** `bench/test_research_continuation.py` uses synthetic Goal API responses and turn/input events modeled on
  Codex 0.160.0 observations, with no current Goal-update event in the positive fixture, and real research records.
  `bench/fixtures/native-continuation-exec.json` preserves allowlisted fields from a Codex CLI 0.160.0 execution envelope
  with synthetic stdout. This binds the decoder, not a new unattended run.
- **Trust limit:** the API reading, native rollout and controller records are trusted host evidence, not cryptographic
  attestations against an operator forging files or execution output. The caller owns freshness of the API reading;
  its digest detects changes, not stale or forged observations. Without a lifecycle event, a Goal replacement with the
  identical objective cannot be distinguished from the continuation input alone. Unsupported continuation/receipt
  shapes fail closed. Passing proves the lifecycle of one hypothesis through native automatic re-entry; it does not
  prove autonomy between ideas or live readiness. AGENTS.md text is written by a person and is accepted when the host
  inserts it mid-turn. An edit during a run can therefore change the agent's instructions without failing the proof,
  although that message cannot start a turn. Passing does not prove that the instructions stayed unchanged during
  execution.
