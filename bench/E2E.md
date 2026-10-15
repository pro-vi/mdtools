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

The research decision rule and its calibration are checked by `test_stats.py`, `test_decision_calibration.py` and
`test_calibration_records.py`, the native lifecycle proof by `test_research_continuation.py` and `test_research_preflight.py`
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

Native fixture tests require `MDTOOLS_U5_RUNNER` to name the explicit preserved
executable. `local_test_research_cli_scripted_campaign_and_retention` runs the
real research CLI in subprocesses through a complete local-fixture campaign.
It uses a local response server behind the production transport contract, not
an application-layer mock. Collect it explicitly with
`-o 'python_functions=local_test_*'`; it must never select a real provider endpoint.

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

## Decision rule and calibration

A research run tests one hypothesis over every one of the 24 tasks, eight repetitions per task per arm, plus the two
canaries: 386 attempts at most, with no retries and no early stop for either success or failure. An incomplete schedule
has no scientific label. The label comes from `bench.stats.decide` alone, for the one route the definition names
(`route`, `resource` or `correctness`), from complete task-paired observations:

- S is the success difference, C the cost difference and E the cost-tolerance contrast `candidate - 1.1875 * baseline`,
  each an equal-task mean (every task weighs 1/24) of paired differences. Limits are `estimate +/- critical value *
  standard error`; the standard error of a mean is `sqrt(sum(task variance / pairs) / tasks ** 2)`. A cost task
  variance is the sample variance of that task's paired differences; a success task variance is the smoothed
  discordance `(discordant + 1) / (pairs + 2)`, a sensitivity assumption and not an estimate.
- Each of the four requirements a nomination rests on has its own frozen critical value (`stats.CRITICAL_VALUES`):
  resource-route success 2.64, and 3.04 for the resource-route cost, the correctness-route success and the cost-tolerance
  contrast. `resource` nominates when L(S) > -10 points and U(C) < 0 and rejects when U(S) < -10 points; `correctness`
  nominates when L(S) > 0 and U(E) < 0 and rejects when U(S) < -5 points. Either route also rejects when L(E) > 0. The
  rejection tests read the limits at 3.04: the simulator calibrates nominations, not rejections. The margin belongs to the
  route (`research.POLICY["success_margin_points"]`). Anything else is inconclusive, as is any nonfinite uncertainty or
  zero cost standard error. Unknown usage, a permission denial, a transport error, a timeout or missing evidence is an
  operational hold and never a task failure; a fully accounted `budget_exhausted` attempt stays a task failure. Zero
  successes in an arm leaves its cost per success undefined.
- `nominated` permits independent validation and nothing else. It never replaces the incumbent: a decision has no
  retained source, and no saved record moves the incumbent. The report prints the limitation that the mean does not
  protect any single task (one broken task costs 4.167 points; the resource route accepts a mean loss of up to 10 points,
  as much as 2.4 completely broken tasks), keeps every task's outcome, and labels a nominee's development effect "selected,
  biased upward". Ten proposals at a .005 screening level each do not give a study-wide false-nomination rate.
- The labels are `stats.LABELS` and the reasons of a scored run `stats.REASONS`; a run rejected before any trial has the
  reasons in `research.PRECHECK_REASONS`. `records.Scientific` holds a label from that vocabulary (or none) and the route.
- A report with a completed assessment carries `assessment` (the limits, per-task outcomes with each arm's mean tokens,
  Bash calls and elapsed seconds, per-arm totals with cost per success, the limitations and the diagnostics) and
  `measurements`, keyed by `research.MEASUREMENT_KEYS` and built from the same pairs the rule used: candidate minus baseline
  equal-task means of the run's own tasks, with a percent relative to the baseline's mean and undefined (null) against a
  zero baseline. The Bash-call quantity is `bash_call_difference`, because only Bash calls are counted. A run rejected
  before any trial carries neither.
- The diagnostics are information only and nothing reads them back into the label: fixed-task paired uncertainty, a
  separately labelled task-clustered standard error over the task effects, pair counts, within-task arm covariance and
  correlation (undefined when an arm does not vary), the conditional minimum detectable effect at 80% power (not
  achieved power), and the success and cost differences of contiguous repetition blocks that keep whole pairs.

`stats.RULE_SHA256` binds the source text of the functions that decide a label (`stats.DECISION_CODE`) and the critical
values, and it is part of the policy identity, so editing any of them, a comment included, is another rule that needs a new
calibration. `bench/calibration/decision-rule.json` is the committed evidence for the values and
`test_decision_calibration.py` ties `stats.CRITICAL_VALUES` and `stats.RULE_SHA256` to it.

Rebuilding the evidence takes two argument-driven steps, neither of which reads anything it is not given:

    python -I bench/calibration_records.py RUN_ROOT ... --output RECORDS.json
    python -I bench/decision_calibration.py RECORDS.json --workers 12 > decision-rule.json

The first reads the assessment attempt results under the given run roots through the typed decoder and writes one record
per attempt (task, cost, success, run, repetition, role, receipt digest; unknown stays null) as canonical JSON. The second
simulates the rule on those records. Its defaults are the recorded calibration: 30000 calibration and 60000 validation draws
per null cell, seed 1729, selection target 0.004, the policy's repetitions, resource margin and cost tolerance, and every task.
Its scenarios are empirical and smoothed A/A, cheap failures and shared run shocks; it puts each endpoint exactly on its null
boundary with the other strongly favourable. The cost and correctness requirements share the smallest critical value (on a
0.01 grid, no lower than the one-sided nominal normal value) whose route-joint false-pass upper bound is within 0.004 on
calibration draws in all 16 null cells; the resource-success requirement takes the smallest value that holds on its own
four boundary cells alone. Every null cell, and every cell with both endpoints of a route on their boundaries at once, must
then show a 95% upper bound on its false nomination rate within .005 on separate fixed-seed validation draws. The report
also gives the power of each requirement and each route for fixes of whole tasks and for 10, 20 and 30% cost cuts, the
digest of the records file it read and the rule it ran against. The check qualifies the simulated worlds only.

Calibrated on the 791 known development attempts (792 records, one with an unknown value), the values are 2.64 for the
resource-success requirement and 3.04 for the other three; the largest validation upper bound is 0.0034 (the
resource-success boundary in the smoothed world). The 3.04 is what the cost endpoints need alone: at the nominal 2.576
their false-pass rates are already close to .005. At the old 5-point margin the resource route's success requirement passed
only 2-3% of the time when success was truly unchanged, because the smoothed success uncertainty is wider than the margin;
the 10-point margin and its own value give the resource route a joint power at a true 10, 20 and 30% cost cut of 45, 81 and
81% in the empirical world and 12, 41 and 42% in the pessimistic smoothed world. The correctness route is unchanged: for
fixes of two, three and four whole tasks its joint power is 22, 86 and 98% empirical and 10, 42 and 75% smoothed. The
review flag (`review` in the report) says in which simulated worlds the resource route's joint power at a true 20% cost cut
is below 80%: it is the smoothed world only, so the flag is set for owner review. It changes nothing in the rule.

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
