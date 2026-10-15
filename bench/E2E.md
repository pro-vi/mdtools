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

## Historical report replay

`python -I bench/research_replay.py RUN` recomputes a research report without
admitting proposals or starting trials. If the current controller identity
differs, it exports the benchmark Python source from the run's recorded initial
baseline commit and runs that reporter in an isolated interpreter. The original
controller, harness, runtime, policy, grant and receipt checks still apply.
A missing source commit or identity mismatch refuses replay; saved totals are
never a fallback.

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

`test_research_replay.py` covers current and historical controllers, every
top-level report field, added fields, false controller claims and edited run
identities. The Cargo boundary tests in `test_research.py` observe the actual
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
- **Drive:** supply a separate grant, register an exact source pair, advance in
  bounded steps and replay the complete decision history.
- **Observe:** JSON exit/result agreement, no repeated starts, prerequisite costs
  included, unchanged retained source on rejection/inconclusive outcomes, and
  no saved authorization record accepted as new launch authority.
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
- **Shared checks:** preflight uses `_native_checkpoint_context` and the same
  `_native_continuation_records` iterator as final continuation verification.
  Manual input, wrong turn ordering or mismatched automatic-input metadata
  cannot produce a passing receipt. Between turn completion and the next Goal
  input, Goal-update and settings-applied events are refused as manual-resume
  evidence. A new turn without its Goal input cannot pass. The later iteration checkpoint and
  created-only second-registration proof are still required.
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

### Native manager continuation

- **Reach:** `research.py checkpoint ROOT --trace NATIVE_JSONL --goal-reading GOAL_API_JSON`, then
  `research.py verify-continuation ROOT --checkpoint CHECKPOINT_JSON`.
- **Drive:** after the first completed iteration, capture one immutable evidence
  checkpoint in the active native Goal turn. Save a fresh response from the
  host's Goal API and supply it separately; its Goal must be active, name this
  research identity and match the trace's thread. The checkpoint embeds that
  reading and its digest. Codex 0.160.0 can persist turn events and runtime-tagged
  Goal input without a current-run `thread_goal_updated` event; that event is
  not required. Historical Goal events do not override the fresh API reading.
  End that turn without registering the second
  proposal. In a later automatic Goal turn, run `register` through a fresh
  native execution call and require `created: true`; an idempotent repeat emits
  `created: false` and cannot establish new work. Finish the second iteration and expose the terminal
  `advance` or `report` JSON through the execution tool before verification.
- **Observe:** unchanged trace prefix and bound API reading; the same thread
  and exact objective in the API reading and native Goal input; distinct ordered
  turns; runtime-tagged Goal input with matching turn metadata; second registration and terminal replay
  receipts from execution calls begun in automatic turns; no intervening typed
  or hook-sent input before the terminal receipt. The two host-context kinds
  described above do not qualify a turn as automatic. The verified byte range ends at that
  receipt; later completion, user input or errors cannot revoke the proof.
  New captures stop at the last complete newline in the growing rollout;
  an unfinished final record is excluded, not accepted as evidence. Frozen
  byte windows remain strict and complete malformed records are still refused.
  An assistant message or manager journal cannot satisfy the check. Optional
  Goal-update events inside active turns still reject a changed or inactive
  Goal. Between turn completion and the next Goal input, even a matching update
  or a settings-applied event invalidates automatic continuation. Events after
  the terminal receipt are outside proof.
- **Writes:** neither command creates a Goal, starts a trial, grants authority,
  or saves a file. The caller saves checkpoint stdout as private evidence.
- **Evidence:** `bench/test_research_continuation.py` uses synthetic Goal API
  responses and turn/input events modeled on Codex 0.160.0 observations, with
  no current Goal-update event in the positive fixture, and real research records.
  `bench/fixtures/native-continuation-exec.json`
  preserves allowlisted fields from a Codex CLI 0.160.0 execution envelope with
  synthetic stdout. This binds the decoder, not a new unattended run.
- **Trust limit:** the API reading, native rollout and controller records are trusted host
  evidence, not cryptographic attestations against an operator forging files
  or execution output. The caller owns freshness of the API reading; its digest
  detects changes, not stale or forged observations. Without a lifecycle event,
  a Goal replacement with the identical objective cannot be distinguished from
  the continuation input alone. Unsupported continuation/receipt shapes fail closed. Passing proves
  continuation only; two rejected prechecks still do not prove live readiness.
  AGENTS.md text is written by a person and is accepted when the host inserts it
  mid-turn. An edit during a run can therefore change the agent's instructions
  without failing the proof, although that message cannot start a turn. Passing
  does not prove that the instructions stayed unchanged during execution.
