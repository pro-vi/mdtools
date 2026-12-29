# Offline CLI evaluation recovery

U1 restores fresh synthetic execution; U2 adds independent grading and explicit
final submission; U3 supplies pinned CLI conditions, executable recipes and
direct compact/full replay. The public CLI stays synthetic-only. Its default command
creates synthetic fixtures, runs a trusted Python subprocess that edits one file,
then captures, grades and persists the result. It never opens the task registry.

## Install and verify

The inspected interpreter is Python 3.9.6 on macOS. The lock pins exact PyPI
pure-Python wheel hashes for markdown-it-py, mdurl, pytest and every pytest
dependency on Python 3.9. This is an initial lock of inspected versions. Portable
offline execution requires POSIX process groups. Public-fixture tests require jq.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r bench/requirements.lock
.venv/bin/python -m pytest -q bench/test_harness_run_artifacts.py bench/test_harness_task_split.py bench/test_native_runner.py bench/test_harness_json.py bench/test_neutral_scorer.py bench/test_prompt_neutrality.py bench/test_command_policy.py bench/test_manifest.py
.venv/bin/python -I bench/harness.py --offline-exercise
```

Direct script and module entry points select the same offline exercise by default.
An optional `--results-dir` must name a new controller-owned directory.
The output identifies its absolute artifact location. Temporary receipts use
`mdtools.cli-eval/1` with backend `synthetic`; they cannot serve as live-study evidence.

## Configured development comparisons

Development comparisons use the existing configured-campaign runner and report
path. Set `study_mode` to `development`, select exactly `baseline` and
`candidate`, and supply both full source commits in `producer_commits`.
Use `reference` guidance and zero retries. The historical compact-source override
cannot be combined with these bindings.

The roles are comparison labels, not fixed binaries. Each pin requires the
selected source, executable/schema digests and a build receipt whose package
version matches the executable. The source mapping is checked through preparation,
guidance, staging and execution. Identical bytes do not become a new producer
merely because their directory or role label changed.

A `DevelopmentPreparationConsent` declares the exact exposed task IDs, source
commit and corpus object IDs, private output destinations and prior-exposure
acknowledgment. It is separate from full-core consent. Preparation projects only
the declared registry rows and verifies every source blob it reads.

```sh
python -I bench/harness.py --prepare-config /absolute/development-config.json \
  --preparation-consent /absolute/development-consent.json
```

Preparation writes an explicitly unapproved proposal; it makes no provider call
and grants no launch authority. A live development campaign needs its own exact
`development` phase grant and a fresh, successful canary for each producer.
Saved authorization evidence never grants a resumed launch.

Reports include `study_mode: development`, the role-to-commit mapping and
`fresh_validation: false`. Even all 24 task IDs remain development when that mode
was selected; they cannot silently claim the original full benchmark. Old
configurations retain their existing inferred public/core scope.


## Bounded research runs

`bench/research.py` owns cross-iteration admission, aggregate accounting and
retention. It calls the configured-campaign runner; it does not replace the
grader, provider transport, attempt store or report implementation.

Create the frozen definition with `ResearchSpec.create` from a checked
development configuration, exact read consent, product repository, initial
baseline and compiler path. Its output root is private, and `pin_root` is that
root's `pins` directory. Both template producer bindings name the initial
baseline; registered proposals supply each later candidate.

The separately supplied `ResearchGrant` binds that definition and explicit
iteration, attempt and API-equivalent allocations. One run tests one
hypothesis over all 24 tasks, twelve repetitions per task per arm, plus two
canaries: 578 attempts at most. No default grant or saved-result fallback exists.

```sh
python -I bench/research.py init /absolute/research-spec.json --grant /absolute/operator-grant.json
python -I bench/research.py register /absolute/run /absolute/proposal.json --grant /absolute/operator-grant.json
python -I bench/research.py advance /absolute/run --grant /absolute/operator-grant.json --stop-after 1
python -I bench/research.py status /absolute/run
python -I bench/research.py report /absolute/run
```

A proposal contains only `baseline`, `candidate` and `hypothesis`. Registration
is immutable and consumes an idea slot before build/prechecks. The source pair
cannot be silently reinterpreted as a new hypothesis. Candidate verification
uses its exported product tests. Unchanged executable/schema/guidance is rejected
before trials. Compiler failures whose origin is unresolved hold the run.

A run lock precedes every child campaign lock. Before each attempted launch,
the controller reloads registered child starts/results, including canaries,
failed candidates and unfinished work. Unknown cost retains its reservation;
permission, identity and incomplete-evidence faults hold further admission.
Per-attempt and aggregate USD values are receipt-based stop allocations, not
guaranteed invoice maxima.

The label comes from the rule in `bench/E2E.md` ("Decision rule and power
diagnostics"). The report preserves all per-task outcomes and failed-trial
resources. A nomination permits independent validation only: it is not
installation, release, unseen-task validation or an equivalence claim.

`status` and `report` are read-only with respect to trials. Initialization and
registration make no provider calls. `advance` may execute only under the supplied
grant; a saved `authorization-evidence.json` cannot be passed as a grant. A hold
returns exit 1; malformed inputs return exit 2. The CLI never prompts, retries an
unfinished provider call, switches accounts, enables paid extra usage or creates
a Goal. All launch authorization remains with the operator.


## Offline bounded-research proof

The controller's tests exercise two iterations, 100 unique synthetic starts,
shared accounting, early rejection, interrupted publication, and independent
decision replay. A separate native fixture drives the real research CLI through
50 scripted attempts using preserved Claude Code 2.1.283 and an IPv4 loopback
response server. It reaches correctness retention and replays the same report;
every receipt remains labelled synthetic, not live study evidence.

These checks do not demonstrate model quality, subscription routing, native
manager continuation, or unattended readiness. The manager prompt remains
unactivated pending separate launch authority and runtime continuation proof.
See [the E2E map](E2E.md) for the fixture's scope and execution boundaries.

## Module owners and sources

H is `c93352002e3855527980dbdba0941c8099143e45`; P is
`c8e081301fe845d1d8b9bd9ac125d1dbf7c86fa7`.

- `harness.py` retains H task fields, staging/subprocess mechanics, capture and
  artifact-writing intent (H lines 1227, 1398, 1683). Relative paths retain the
  complete path below the supplied root. It captures explicit final submissions
  and dispatches independent grading only after normal completion.
- `neutral_scorer.py` owns `StructuralDiffPolicy`, independent comparisons
  and shared answer contracts. It adapts H scoring intent (lines 485, 668 and
  independent heading primitives), replacing lossy source extraction and
  treatment diagnostics. It imports no harness or subprocess.
- `manifest.py` recovers H `v3_manifest.py` hash primitives with canonical
  serialization and a validated `ExperimentSpec`. Separate task, input/support,
  expected, answer-policy, grader/harness, full prompt, runner/configuration,
  condition, toolkit and dependency identities bind content. Locators are separate.
- `trial_records.py` owns validated execution, grade, usage, event variants and
  immutable attempt keys. Its pure trial disposition selects by ordinal and
  permits at most one explicit transient infrastructure retry. Permission faults
  forbid grading, retries and subsequent admission.
- `command_policy.py` retains P's complete ordinary toolkit plus jq and env, exact
  planned condition names and explicit trusted synthetic argv admission.
  It decodes each pinned producer's schema, resolves toolkit targets, and stages
  the exact binary/stub. It also renders and verifies the native Bash boundary.
- `claude_shell.py` is the standalone standard-library launcher. It records
  process-start identities before entering a separate session and the native
  sandbox. Controller cleanup owns those sessions, including job-control groups.

No Pi/OAI/multifile imports, competing correctness booleans, quarantine, task
generation, historical report policy or saved-run dependency remains.
Real-provider execution uses the separately granted configured route;
preparation never supplies launch permission. Corpus files are retained except for the corrected public
section-insertion expectation described below.

## Task and filesystem contract

`run_agent` receives a task, disjoint fixture/expected/controller roots,
explicit synthetic argv and a positive finite deadline. Input/support references
are canonical relative POSIX paths. The first input is the final file for file
kinds; multiple inputs retain distinct relative paths for extraction. Traversal,
duplicates, staging collisions, missing/nonregular sources, symlink components,
expected-file hardlink aliases and overlapping roots reject before spawn.

The worker receives copied inputs/support files, prompt references and a fixed
nonsecret environment. Input/expected bytes are not preloaded in prompts.
Expected files and receipts are controller-only, separate from staging.
Trusted synthetic subprocesses are not sandboxed; these tests do not prove
adversarial answer isolation. Native containment is checked separately through
the scripted CLI and the authorized live canaries.

Synthetic children start in a fresh process group. Timeout/interruption stops and
reaps that owned group, including descendants retaining pipes. Remaining group
members are stopped after normal parent exit. Synthetic fixtures must not detach
into separate sessions; U5 will register detached Claude/Bash groups. Cleanup
never matches process names.

## Independent grading and final submission

| Artifact | Admitted policy | Final evidence |
|---|---|---|
| `file_contents` | `raw_bytes` with normalization only; `normalized_text` with optional heading/block-order/link/source-block flags; `structural` with at least one such flag | Captured first input file |
| `json_envelope` | `structural`, either canonical JSON or exactly one heading/frontmatter/link projection | Final JSON, raw or inside one complete JSON fence |
| `stdout_text` | `raw_bytes` or `normalized_text`, normalization only | Requested UTF-8 final text |
| `stdout_and_file` | File policy above, plus literal `expected_stdout` | Both requested UTF-8 final text and first input file |

Synthetic stdout is the entire explicit final submission. It must contain only
the answer; stderr may carry diagnostics. The controller stores stdout unchanged
as `artifacts/final_submission.bin` for output kinds. The JSON grader accepts raw
JSON or one complete three-backtick fence with an optional lowercase `json`
label. Only JSON whitespace may surround the answer. It never searches prose,
selects an answer from earlier tool output, or changes stored bytes.
A correct synthetic stderr observation followed by wrong final stdout fails.
The CLI decoder extracts untouched terminal receipt text for the same grader API.

Only declared dimensions are compared. Heading-only comparison preserves ordered
rendered levels/text while permitting markup/body differences. Source blocks
preserve fence markers, language, indentation, list/quote markers and line endings.
Block order compares token kinds and nesting. CR/LF define parser line boundaries;
Unicode separators remain within the physical line.

Declared line normalization changes CRLF to LF. Declared trailing-whitespace
normalization removes ASCII space/tab tails, preserving final newlines and
non-ASCII whitespace. H's unrestricted rstrip also discarded those source facts.
Public T2 requires exact inserted content; T10 requires one selected task change.
Their expected bytes pass packaging checks with the more conservative
normalization. This is not a claim of identical historical grading behavior.

Invalid expected JSON/text rejects before launch. Malformed completed submissions
fail grading. File raw-byte comparisons retain binary capability. Missing required
file capture is unavailable, not semantic failure. The two pure text adapters
never call each other. Synthetic exception/wrong-grade injection proves identical
prompts, grades and stored artifact bytes/hashes for every other family. Changes
to either adapter source still change the whole experiment identity.

## Shared JSON answer shapes

Output instructions take only policy and artifact kind; no expected values.
Only the controller projects frozen legacy expectations. Submitted legacy
envelopes do not become fresh-record authority.

- Headings: ordered `[{"level": 1, "text": "heading"}]`; level must be an
  integer from 1 through 6. No headings is explicitly `[]`.
- Frontmatter: `{"present": true, "format": "Yaml", "value": {...}}`.
  Format and parsed payload are required. Known yaml/toml labels compare without
  case sensitivity because the pinned producers emit Yaml versus yaml; YAML and
  TOML remain distinct. Other strings are not normalized. T21 requires both;
  absent frontmatter requires false/null/null.
- Links: ordered `[{"kind": "link", "destination": "..."}]`, preserving the
  declared kind/destination collection.
- Canonical JSON: preserve the original object/array, fields and meaningful
  array order. Nonempty `json_required_keys` projects every result object,
  requiring each key. `[]` means no projection. Empty-string keys are valid;
  duplicate/non-string configured keys reject.

Strict JSON rejects duplicate keys, nonfinite constants, missing required fields
and booleans as numbers. Decimal parsing preserves exact finite numeric values:
1 and 1.0 are equivalent JSON numbers; 1.0000000000000001 differs from 1.0.
Heading-level integers have their own strict schema. Object-key order is
immaterial; array order remains meaningful. Prose, multiple answers and malformed
wrappers fail JSON submission validation. One complete JSON fence is accepted
under `independent-source/2`. Previous receipts retain their original contract
and grades; this rule starts a new experiment. Each authoritative grade has a
hashed `submission_format.json` artifact binding the answer-policy snapshot and
observed raw/fenced/invalid JSON form. Other artifact families have null JSON
form; ungraded executions have no format verdict. Syntax evidence never
determines semantic correctness.

## Unsupported combinations and evidence limits

Preflight rejects unknown kinds, `multi_file_contents_any`, file-frontmatter
JSON (no independent YAML parser in the locked closure), raw bytes with structural
flags, JSON block/source flags, mixed semantic projections, mixed canonical and
semantic JSON flags, structural policies without dimensions and stdout-text
structural flags. Unused JSON flags on file/text kinds also reject.
These combinations are absent from inspected public policy metadata.
This does not prove sealed core policy compatibility; U8 preflight still owns it.

Input documents and the 24-task inventory remain unchanged. Common answer
contracts correct these historical differences:

- T2 inserts `v2.5` after the pagination paragraph under `v2.0`, not before `v2.0`.
- T7 changes only the requested checkbox; T8 preserves existing text around the
  literal insertion before the named heading.
- T9 declares one-based physical source-line integers rather than md-specific
  locators. T22 declares the required `Inline` link-kind label.
- T24 compares parsed TOML values and unchanged body bytes, not TOML key order.
- Text submissions permit one optional final newline; file-byte rules do not.

Tests inspect committed core fixtures, including the T14/T23 answer contracts.
That is not pristine holdout validation or proof of model performance. Each arm
receives the same declared contract, and new experiments bind the amended bytes.
Prior grades are not rewritten or pooled with corrected experiments. Isolated
T14/T23 adapter defects affect 20 of 240 baseline trials, or 30 of 360 default
trials; shared defects can affect the entire comparison.

## Receipts and remaining work

Private artifacts use files 0600/directories 0700. `started.json` persists before
spawn; complete raw events flush/fsync as received. `artifact_manifest.json` and
its files/digests precede exclusive atomic publication of `result.json`. The same
finalization is idempotent; a conflicting result is rejected. A crash before
publication leaves an unfinished start. Resume must check its flushed denial trace.

Fresh records use `mdtools.cli-eval/1`. Execution and grade are separate: completed
answers receive pass/fail; timeout, interruption, infrastructure and limits receive
not-run. Capture/grader errors preserve completed execution with unavailable grade.
No compatibility alias or historical result can enter this schema.

The pinned event decoder consumes tool calls/results and one cumulative terminal
receipt. IDs are opaque strings scoped to an attempt. Only untouched terminal
result text reaches the grader. Required terminal permission_denials must be a
valid array; any denial or structured system.permission_denied blocks grading
and admission synchronously. Ordinary tool errors do not infer this fault.
Known quantities from invalid receipts remain partial. Input/output/cache-read/
cache-creation tokens, estimated USD, elapsed seconds and observed tool text bytes
are separate nullable measurements; unknown is never zero.

Portable tests use declared synthetic shapes and subprocesses. The local genuine
CLI fixture check has explicit selection, with no synthetic fallback:

```sh
MDTOOLS_U4_CAPTURED_ROOT=/absolute/private/runner-pins/claude-2.1.272 \
  python -m pytest -q --override-ini 'python_functions=local_test_*' bench/test_harness_json.py
```

Those envelopes came from the actual CLI, but endpoint content and usage were
synthetic. They prove only exercised event shapes. Real-provider values and
unobserved authentication/transport/limit/cache variants remain unverified.

U3's recipes and build commands are in `cli_eval/tool_reference.md`; its unfrozen
planning template is `cli_eval/experiment.template.json`, not a final study spec.
Source pins are legacy 4d857d2 (0.2.0) and current 3853f02 (0.4.1). Builds use
fresh Git exports and locked Cargo dependencies; they never switch/reset this
checkout or substitute installed md. Integration tests build both pins, or
verify preserved receipts under explicit `MDTOOLS_U3_PIN_ROOT` (legacy/current
directories). There is no fourth or forced-full agent condition.

Each condition receives the identical ordinary toolkit and shared task/output
contract. References derive from each executable's schema/help. Source/build,
binary/schema, complete prompt and toolkit bytes bind synthetic identity;
condition executable/schema paths are recorded locators outside content identity.
The unavailable stub exits 1 normally; it is not a Claude permission denial.
Bare macOS mktemp ignores TMPDIR; use an explicit scratch template as documented.
PATH staging alone does not prove cross-condition or answer isolation.

Direct replay runs one current binary on identical frozen synthetic/public bytes
and identical map/query/read argv/stdin, inserting only global --json. It retains
actual stdout/stderr, exits, byte/hash measures and named-tokenizer receipts.
Missing counts remain null/unavailable. Error outputs are separate. These counts
are not provider/billed usage or agent savings. No holdout/mutation replay or
counterfactual reconstructed from untrustworthy agent inputs is performed.

A single attempt's specification is not a live grant or a finished campaign.
Campaigns own identity, schedules, resume and reporting. Canaries and the first
study prefix have zero retries. Each live phase needs a separate explicit grant;
offline success alone does not establish real-provider compatibility.


### Campaign recovery and reports

`freeze_campaign` validates each task/condition through `prepare_agent` before
creating a `CampaignSpec`. The campaign owns the aggregate identity and immutable
schedule; `ExperimentSpec` still owns each task's content. Input/support/expected,
full prompt, answer policy, executable/toolkit, runner/configuration, harness,
grader, limits, retry and statistics changes require a new campaign. Locators
remain distinct. One model/configuration and common statistical settings are
required; models cannot be pooled.

`run_campaign` holds one whole-campaign lock, scans every stored start/result and
flushed denial event, then admits only the next scheduled pending key. It never
re-executes an unfinished start. An explicit transient infrastructure retry gets
a new ordinal and preserves all costs. The T14/T23 first-repetition prefix has
two entries per selected condition and occurs once at the front of the core
schedule with zero retries: four of 240 baseline trials, or six of 360 default trials.
Any unavailable grade, contract diagnosis, denial, integrity/configuration fault
or incomplete prefix execution holds before the next spawn. Supported wrong
answers remain ordinary failures. Synthetic tasks with these IDs do not validate
the sealed real contracts.

Per-attempt reservations persist before spawn. When a USD grant is present,
unknown cost holds further launches and retains its reservation as unresolved
exposure; measured zero releases that reservation. Every attempt contributes its
known measurements and coverage. Estimated USD, token/cache categories, elapsed
seconds and observed tool bytes stay separate. A missing category withholds its
aggregate claim; no proxy-unit fallback is used.

`report.py`, the campaign's `report.json`, `--report-bundle` and single-attempt
reports all consume the same validated disposition/coverage path. Cross-bundle
duplicates and foreign records reject. Missing keys, unfinished attempts and
configuration faults produce diagnostic reports with no comparisons. Supported-contract
wrong answers can finish an evaluation with exit 0; incomplete evidence
or admission holds return exit 1; invalid report/configuration inputs return exit 2.
Core completeness requires every scheduled selected outcome and live evidence;
losing an artifact family cannot complete the 24-task study.

The bootstrap preserves H's task-first/trial-second sampling and exact percentile
indices, seed 1729 and 10000 replicates. Reports retain per-task failures, paired
workflow-success contrasts and costs on paired successful trial intersections.
Total usage coverage still includes failed attempts and retries.

Each condition cell also reports its own measurement coverage, the four token
categories and their complete-coverage sum, and semantic pass rate among graded
trials with that denominator. Every attempted retry/failure contributes to its
condition's costs. Each selected condition pair has a success interval and
successful-intersection summaries for each measured unit: one comparison for
the baseline pair, or three for the default three-condition design.
Failures include their recorded execution and grade reasons.

`submission_formats` counts verified artifact-family/format/grade combinations.
For JSON, `raw:fail` and `fenced:fail` mean parseable answers with wrong semantics;
`invalid:fail` means invalid wrapping or JSON syntax. Non-JSON families have no
JSON-form judgment. Old records without this evidence are explicitly unavailable.
Source-mismatched records remain descriptive only. No old grade is recomputed.

To reproduce a report, use the recorded implementation revision and dependency
lock in a separate source export, then run `python -I bench/report.py CAMPAIGN`.
Preserve the campaign, attempts, pinned binaries, and its prerequisite bundles;
update only their verified locator paths when relocating. The report does not
contact a provider or open the task corpus. Its source checks must remain
enabled. A different revision may inspect recorded counts but cannot certify
the original comparison.

```sh
python -I bench/harness.py --offline-campaign --pin-root /absolute/verified/u3-pins \
  --results-dir /absolute/private/synthetic-campaign --stop-after 3
python -I bench/harness.py --offline-campaign --pin-root /absolute/verified/u3-pins \
  --results-dir /absolute/private/synthetic-campaign
python -I bench/report.py /absolute/private/synthetic-campaign
python -I bench/harness.py --report-bundle /absolute/private/synthetic-campaign
```

This command constructs disposable synthetic fixtures and never reads the task
registry. Resume reconstructs identical bytes; it does not reset prior records.
The macOS `cli-evaluation-offline` job selects root Python tests explicitly and
divides them over four machines. Each installs hash-locked dependencies and
builds the exact producer pins in the candidate sandbox. The job runs no model, receives no model credentials and uploads no
raw traces. Contract tests inspect committed core fixtures. Actual local CLI
fixture checks remain a separate evidence duty.

#### Held real-provider API

`ClaudeRunner(executable, endpoint, model, effort, thinking_policy, max_turns,
attempt_usd)` requires an explicit endpoint: an IPv4 loopback string is synthetic;
`None` selects the real Anthropic backend. Configuration verification reads only
pinned executable/version data, never user authentication. There is no paid CLI
command, default grant or automatic model choice.

Real `freeze_campaign` accepts one explicit `claude` configuration. Actual
`run_campaign` and `run_agent` require a matching `LiveRunGrant`, the whole-campaign
lock, canonical schedule membership and a durable per-attempt reservation before
auth environment construction or spawn. A real single task cannot bypass the
campaign. Do not construct a grant unless the user has explicitly approved every
scope and cap it carries.

Every `LiveRunGrant` field is required: campaign identity, exact model/effort/
thinking policy, phase, task IDs, conditions, repetitions, timeout, turn cap,
per-attempt estimated USD threshold/reservation, campaign estimated USD limit, maximum attempts,
explicit core-contract-risk acknowledgment and prerequisite experiment identity.
The canary, public pilot and core study all use the campaign's selected conditions:

| Phase | Tasks and repetitions | Original-md baseline | Default comparison |
|---|---|---:|---:|
| `canary` | One named synthetic task, once, zero retries | 2 | 3 |
| `public_pilot` | T1/T2/T10, once | 6 | 9 |
| `core_study` | All 24 tasks, five repetitions | 240 | 360 |

The separate `prompt_comparison` phase retains its three-condition design.
Core consent must explicitly acknowledge T14/T23 contract risk and possible loss of the
complete comparison. Retry attempts count toward the explicit attempt cap.

A public pilot requires a separately granted canary bundle with one matching
native success per selected condition, complete traces and known estimated cost.
A core study requires the separately granted complete public pilot with matching native
receipts and known costs; pilot semantic failures and fully accounted terminal
turn/cost limits remain valid workflow evidence. Limits retain `not_run` grades,
count as unsuccessful workflows, and do not earn retries. Incomplete receipts,
unknown cost, permission faults, and mismatched models cannot qualify. Synthetic
receipts cannot supply either prerequisite. Model/configuration/condition/source
changes invalidate the prerequisite. A failed live canary stops further launches.
Phase budgets remain separate; reports show prerequisite cost coverage without
pooling its grant with the current campaign.

The initial T14/T23 block has a separate requirement: completed, graded
answers must exercise both output adapters. A terminal limit in
that block still holds subsequent launches because the contract proof is missing;
it does not become a semantic failure or disappear from the recorded outcomes.

Before the first real spawn the controller writes private immutable
`authorization-evidence.json`, including the complete admitted grant, its content
digest and prerequisite locator. Resume requires an explicitly supplied matching
grant and rejects changed audit evidence. This file is evidence, never a source
of consent. A changed phase, attempt count, risk acknowledgment or prerequisite
requires an explicit new run; no frozen study silently gains permission. Reports
validate the same artifact and independently reload prerequisite evidence.

Normal parent authentication is preserved only after grant admission; the Bash
child retains its cleared environment and native filesystem boundary. Provider
receipts are estimates, not invoices. In Claude Code 2.1.283, `--max-budget-usd`
is a threshold checked after work, not a hard maximum. A real-CLI scripted-endpoint
test reports cost above that threshold. Nested compaction can issue model requests
before the next headless budget check, so one extra response is not a proven
overshoot bound. The controller reserves the configured amount before launch;
it does not prevent that attempt's overshoot. A fully evidenced budget-stop receipt
with the expected model retains its actual cost and counts as an unsuccessful
workflow, not a configuration fault, even above the threshold. Unexplained or
incompletely evidenced excess costs still hold. Admission subtracts actual costs
before checking the next reservation; exceeding the campaign total still
invalidates completion.
Neither a hard API-equivalent ceiling nor an invoice cap follows from these controls.
Keep live execution held when it depends on a spending bound that has not been
established. Portable tests use invented configuration, grant validation and
auth/spawn spies; they never invoke real authentication or a real provider.
## Native offline integration

`ClaudeRunner` verifies the preserved Claude 2.1.283 binary and source/copy
provenance. With an explicit IPv4 loopback endpoint it sends a synthetic API key
from a cleared environment and uses a private empty CLI config. That mode never
inspects inherited credentials. The default command remains synthetic; the
real-provider API requires the separate grant described above.

The actual CLI selects `bash-eval-launcher`; each invocation records its identity
before executing fixed Bash with startup files suppressed. One default-deny macOS
profile permits only fixtures/scratch/snapshot paths and the shared toolkit plus
the selected md/stub. It denies outside reads/writes, network, alternative
executables and signals to other processes. Bash scripts are not security-parsed.
Registration of the observed CLI task-shell form is an additional conformance
check, not the security boundary.

A permission-conforming completed response with no tool calls is graded normally,
including against unchanged files. The CLI initializes its shell lazily, so only
responses that call Bash require the shell-startup probe. Every actual Bash call
still requires matching launcher evidence; no tool use does not imply a pass.

The staged toolkit stays first on PATH. The live Claude parent also receives
`USER` and `/usr/bin:/bin`, which Claude Code 2.1.283 needs for Keychain lookup.
The Bash launcher clears its environment; the native profile still denies
Keychain commands and credential reads, even if a sourced CLI shell snapshot
adds system directories to PATH. Native tests exercise that snapshot path;
PATH restriction is not the isolation mechanism.
With normal parent authentication, an attempted snapshot write outside the
private shell paths is refused. A scripted-provider control with an empty,
protected parent config proves the CLI still uses the launcher and completes
allowed work without creating that snapshot. This is not a real-login test.

The ordinary toolkit adds `env` in every condition because pinned CLI initialization
calls it. This is a recorded capability addition, not historical score parity.
Apple's `dyld-support.sb` supplies process bootstrap rules. The exact
`hw.pagesize_compat` read is required for Rust stack-guard initialization. OS,
system-profile, launcher, rendered profile/config, toolkit bytes and modes are
recorded and checked. The experiment's profile digest names the stable template;
each attempt separately retains the rendered profile and its exact digest.
Saved source/copy locators come from the preserved runner's sibling `pin.json`;
the updater-owned source is not reopened and may be absent.

Closing shell registration precedes cleanup. Only the owned Claude session and
registered Bash sessions are stopped. Unproven cleanup raises and leaves the
private workspace and unfinished start intact; it cannot finalize a success.
Native workspaces are retained with the attempt, even after successful cleanup.

Native tests run on macOS; portable CI cannot establish this OS boundary. Run
actual CLI integration separately with explicit pins:

```sh
MDTOOLS_U3_PIN_ROOT=/absolute/private/u3-pins \
MDTOOLS_U5_RUNNER=/absolute/private/claude-2.1.283/claude \
  python -m pytest -q --override-ini 'python_functions=local_test_*' bench/test_claude_containment.py
```

These tests use real CLI envelopes but scripted model text and usage. They check
Sonnet 5/adaptive/high and Haiku 4.5/thinking-disabled/no-effort request settings,
permission denial, selected binaries, forbidden paths, and timeout cleanup.
Early permission denial stops the CLI before its terminal usage receipt; those
quantities remain unknown. Offline passing results do not prove provider values,
actual model quality, user-auth compatibility, or enforcement of live run limits.
The local one-turn control establishes the CLI's turn-limit receipt/exit behavior;
it does not establish provider billing limits. Valid operational receipts retain
their class when the CLI exits nonzero.

## Configured preparation and execution

Copy `cli_eval/experiment.template.json` and set its absolute paths. The config
contains task IDs, producer pins, runner settings and limits, not answers or
credentials. Public preparation supports T1, T2, T10, T21 and the separate
synthetic `cli-canary`. Core preparation requires the complete T1–T24 set,
five repetitions, and separately supplied controller-read permission.
Undeclared scopes fail before task content is read.

The optional `conditions` field selects one of three inventories:
`["no-md", "legacy", "current-compact"]` (the default), or
`["no-md", "original-md"]` (the matched original-md baseline), or
`["no-md", "original-md", "current-compact"]` (the original/new CLI comparison).
Other combinations are rejected. The original/new comparison uses three canaries,
nine public pilot trials and 360 core trials, with a six-trial core prefix.
It does not change the older paired-prompt diagnostic's inventory.
Set `compact_source_commit` to the exact candidate being tested; the condition
label alone does not select the latest source or snapshot-backed edit actions.
The original producer is md 0.1.0 source commit
`0a02ee23fa61ae503b5d858e7440f6c22bb7a196`, built into a verified pin under
`pin_root/original`. Its recorded help replaces schema/version inspection because
that source supports neither invocation. This is a source reconstruction, not a claim
that its binary matches an unrecorded historical executable. `legacy` remains
the distinct md 0.2.0 source pin; it is not an alias for `original-md`.

```sh
python -m bench.harness --prepare-config /absolute/config.json
python -m bench.harness --run-config /absolute/config.json \
  --grant /absolute/explicit-grant.json --prerequisite-bundle /absolute/canary
```

Preparation packages only the declared inputs and expected files, then freezes
`proposal.json`. It does not contact a model or create a grant. Supplying
`--prerequisite-bundle` during preparation checks earlier evidence without
granting launch permission. Run mode regenerates the proposal identity and calls
the existing campaign controller. Resume requires the same config and an explicit
matching grant; saved authorization evidence is audit data, never fresh consent.
Before each model launch, the maintained live route checks Max subscription
authentication under the exact environment the model process will receive.
A controller-shell login check cannot substitute for that check. Authentication
failure holds the campaign without launching or grading the model attempt.
Confirm extra usage is off separately before granting a quota-only experiment.

For local tests, supply an explicit synthetic argv with all Claude fields null,
or use the pinned Claude executable with an explicit loopback scripted endpoint.
Neither mode accepts live grants. The `cli-canary` task asks for a fixed file
mutation and uses the same selected conditions as public trials.

`guidance` separates instruction policy from the CLI condition:

- `full_help` remains the default, with complete producer help.
- `discovery` retains the historical help-discovery sentence.
- `reference` leaves tool choice free and explains structural md operations
  versus ordinary text work. It provides command synopses from the pinned
  producer's help, including available patch actions and observation capture.
- `guided` uses the same reference but requires structural reads and edits
  through md. This tests instructed usability, not voluntary tool choice.

The historical `full_help` and `discovery` prompts remain unchanged. The new
profiles give every condition the same staged-path and final-answer reminders;
their no-md prompts are identical to each other. Task descriptions, answer
contracts, grading and ordinary tools stay unchanged. Prompt hashes bind each
reference; older experiments retain their original instructions and identities.
Do not pool guided and free-choice outcomes or report guided use as adoption.
Smaller prompts alone are not evidence of better model outcomes.

Use `--prepare-config` and `--run-config` for `reference` or `guided` campaigns.
The older paired-comparison commands compare only `full_help` and `discovery`;
they reject either new guidance rather than silently replacing it.

### Operation-use evidence

Inspect the saved tool calls and their matching results independently of the
correctness grade. A help/schema/version call is preparation, not evidence that
md performed the task. For a structural read, require the relevant structure
from the declared input. For an edit, require the intended md mutation of that
input and its corresponding result, then check the independent final-file grade.
Unrelated md calls and edits to scratch files do not establish target-operation
use. A failed attempt to use md is distinct from a successful operation.

Keep a per-trial audit with task, condition, guidance, target-operation evidence,
correctness grade and all resource usage. The bounded diagnostic uses manual
trace inspection, not a shell-string classifier or a count of md mentions.
Preserve Unix-only outcomes in free-choice results. In guided results, report
instruction compliance separately; never turn noncompliance into an
infrastructure fault or exclude it from the denominator.

Freeze each public diagnostic round before launching. An infrastructure canary
proves execution and accounting, not voluntary md adoption. If the target
operations remain unused, do not expand to a larger interface comparison.
Any revised prompt starts a new experiment and retains the unsuccessful prior
round. Confirmation uses the unchanged prompt; a tuned second round remains
exploratory rather than becoming its own confirmation.

For a different compact build, set the optional `compact_source_commit` to its
full lowercase Git commit ID and supply matching receipts under `pin_root`.
Build those receipts with `build_pinned_condition` using that same explicit
selection; changing a receipt's source label cannot qualify an older build.
Omitting the field retains the original compact source selection. Legacy and
no-md are unchanged. Preparation does not build or use an installed binary as a
fallback. Reports expose each condition's source and binary identities.

Run before/after configurations under the same final harness source, with
identical task, grader, answer, model, toolkit and guidance settings. Existing
campaigns retain their original identities; do not relabel old receipts as new
controls. The free `python -m bench.edit_actions_diagnostic --help` command
describes scripted synthetic edit measurements. Those measurements include
help and file setup but are not model trials or provider token usage.

### Core preparation permission

Both `--prepare-config` and `--run-config` require `--preparation-consent FILE`
for the core corpus. This closed `CorePreparationConsent` JSON records the exact
approval quotation, action `prepare_core_corpus`, schema
`mdtools.core-preparation-consent/1`, absolute source root, full source commit,
Git object IDs for `bench/tasks`, `bench/inputs`, `bench/expected`, `bench/holdout`,
all 24 task IDs, explicit private output roots, and acknowledgment of prior
exposure. Field names and validation are defined in `bench/manifest.py`.
Consent must be explicitly granted; neither a config nor a saved audit file
supplies it. No template manufactures approval.

Consent is checked before core task projection or source reads. Every input,
support and expected file must be inside the consented corpus and match its
committed blob. Changed corpus bytes, unsafe paths and mismatched destinations
reject; parser failures do not print task or answer contents. A real core
configuration also requires its matching model's completed public pilot before
preparation. Synthetic tests use a disposable committed corpus, not real sealed
tasks.

Preparation writes a private immutable consent audit and a frozen 240- or 360-trial
proposal. It does not contact a provider. Launch separately requires an
identity-bound `LiveRunGrant` and matching pilot; the original consent must be
supplied again on resume because preparation rechecks source content. Public
and prompt-comparison entry points cannot acquire core access from this flag.
Reports reload already captured receipts without opening the task corpus.

## Paired prompt diagnostic

Use the same config template with exactly T1/T2/T10, one repetition and zero
retries. The comparison command creates two ordinary campaigns under `full_help`
and `discovery`, with identical non-prompt settings. It freezes 18 trials as nine
adjacent pairs. A seeded balanced order determines which profile runs first.

```sh
python -m bench.harness --prepare-comparison /absolute/config.json
python -m bench.harness --run-comparison /absolute/config.json \
  --grant /absolute/two-profile-grants.json --prerequisite-bundle /absolute/canary
python -m bench.harness --report-comparison /absolute/comparison-root
```

The grant file is a closed object keyed by `full_help` and `discovery`, each
containing a separately approved `LiveRunGrant` with phase `prompt_comparison`.
Preparation never generates this file. Both grants must match their campaign and
the same successful candidate-source three-condition canary before public work
starts. A comparison lock serializes dispatch; the existing campaign locks and
admission checks still own each launch. Resume derives progress from receipts,
including a stop between the two halves of a pair. `--stop-after` is an explicit
operator interruption, not a score-based stopping rule.

The independent report preserves each campaign identity. It reports all nine
planned pairs, success differences, discordant outcomes, per-task/condition
counts, four separate token categories and their sum, tool bytes/calls/errors,
elapsed time and nominal USD equivalents. Failed and limited trials stay in the
denominator. Successful-intersection costs have their own denominator. Missing or
invalid evidence withholds the full comparison while retaining available costs.
Three public tasks cannot establish general superiority; the report does not
adopt discovery, tune the prompt or authorize additional trials.

Each live run requires a separate quota-only grant and confirmation that extra
usage is off. No live calls are needed for the maintained-command tests: their
real Claude CLI talks only to a scripted loopback endpoint.

### Haiku diagnostic result — 2026-09-20

This small run is inconclusive. Discovery reduced aggregate token use but did
not establish a better quality/cost trade-off. Full-help remains the default.

The approved run used `claude-haiku-4-5-20251001`, thinking disabled, on source
revision `884960bba3e5ee77dfe989aeb08b5ba29dd76c8d`. Three canaries passed before
the 18 trials on public T1/T2/T10. Each profile had one trial per task and tool
condition. Order was balanced within each condition with seed 1729. No retries,
prompt tuning, grader changes, or additional trials occurred.

| Measurement, all nine trials per profile | Full-help | Discovery |
|---|---:|---:|
| Workflow passes | 6/9 | 5/9 |
| Uncached input tokens | 241 | 228 |
| Cache-creation tokens | 57,429 | 21,941 |
| Cache-read tokens | 498,560 | 374,596 |
| Output tokens | 7,821 | 5,900 |
| Total tokens, including both cache categories | 564,051 | 402,665 |
| Bash tool calls / errors | 42 / 9 | 40 / 5 |
| Tool-output bytes | 74,602 | 11,788 |
| Sum of trial elapsed seconds | 109.56 | 81.87 |
| Reported USD equivalent, not verified cash spend | $0.16098825 | $0.09461385 |

Discovery used 28.6% fewer total tokens across all trials. On the four pairs
where both profiles passed, it used 270,271 tokens versus 263,913: 2.4% more.
The aggregate reduction therefore does not establish cheaper successful work.

| Tool condition | Full-help passes | Discovery passes |
|---|---:|---:|
| No md | 3/3 | 2/3 |
| Legacy md | 2/3 | 1/3 |
| Current compact md | 1/3 | 2/3 |

Both profiles passed three of their six md-enabled trials. The aggregate
one-pass difference came from the no-md control, whose task prompts were
identical. There were two full-help-only passes, one discovery-only pass, four
shared passes and two shared failures. Three tasks and one repetition cannot
separate a stable treatment effect from this variation. Cache state was observed,
not controlled.

Five T1 answers failed raw-JSON packaging because they included prose or code
fences. Discovery also failed T2 with legacy md on block text. Full-help reached
the 12-turn limit on T2 with current md; that trial stayed unsuccessful and
ungraded. None of these outcomes was removed or repaired after the run.

The regenerated report matched the saved report byte for byte. All 21 attempts
had complete usage, the requested model, Bash-only initialization, and no API-key
source. There were no permission faults or remaining owned processes. Canary
usage was $0.02482345 equivalent; all 21 attempts totaled $0.28042555 equivalent,
below the approved $4.80 ceiling. Actual billing remains unverified.

Comparison identity:
`b3906b1b40bb8ea95e5027c9ac9b8092f4d8032ffcd9b9cc3572b7523ebbb290`.
Canary identity:
`00141f92dd97d52bf8cd20154403b8a6a2d32fef1a244b223b401c0e457a9eae`.
Raw receipts remain private and unchanged. Further trials or default adoption
require a new explicit decision.

## Original-md versus Unix baseline — 2026-09-28

The observed gain favors original md, but its 95% interval includes zero.
Treat the gain as uncertain. This establishes a matched baseline, not a result
for the new five-command interface.

All 240 trials finished: the same 24 core tasks, two conditions, five repetitions,
and no retries. The model was `claude-haiku-4-5-20251001`, with thinking disabled,
through Claude Code 2.1.283 on Max subscription quota. Original md was reconstructed
from the md 0.1.0 source. Both conditions had the same Unix tools and answer
contracts. The md-enabled condition could choose Unix tools; md use was not forced.

| Measurement, all 120 trials per condition | Unix only | Original md available |
|---|---:|---:|
| Successful trials | 82/120 | 96/120 |
| Success rate | 68.3% | 80.0% |
| Graded task failures | 34 | 24 |
| Ungraded budget stops, counted unsuccessful | 4 | 0 |
| Total tokens, including both cache categories | 9,942,813 | 7,912,555 |
| Reported API-equivalent USD | $3.1821604 | $2.5539392 |

The success-rate difference was **+11.7 percentage points**. The task-first,
trial-second bootstrap interval was **−3.3 to +27.5 points**, with seed 1729 and
10,000 replicates. All failures and budget stops remained in the denominator.

Across all trials, original md used 20.4% fewer total tokens and 19.7% less
reported cost. This was not a blanket per-task cost reduction. On the 74 paired
trials where both conditions succeeded, median cost was $0.0175092 with md and
$0.0147830 with Unix: 18.4% higher with md.

The largest observed gains were preserving shell metacharacters during section
replacement (T17: 5/5 versus 0/5), editing several parts of one section (T6: 5/5
versus 1/5), and extracting real pending tasks while ignoring lookalikes (T9:
5/5 versus 1/5). These are results on those fixtures, not a general claim about
all Markdown work.

This run used the corrected common contracts described above. Its inputs were
unchanged, but its output conventions, scoring and Claude Code configuration
were not identical to the historical study. Do not reuse the historical 85.8%
md score or 57.5% Unix score as controls for a new interface comparison.

Two canaries and all six public pilot trials passed before the core run. A prior
22-trial campaign was interrupted by controller defects. Its records were kept,
not regraded or pooled into this comparison. Its cost remains in the spending
account. Core usage was $5.7360996 equivalent; the replacement study including
canaries and pilot was $5.8359568. Including the interrupted run and earlier
recorded diagnostics, cumulative usage was $7.1906218 equivalent. These amounts
are not verified cash charges.

The report reproduced exactly from a separate export of the frozen source.
All 240 trials had complete usage and the requested model. There were no
permission or infrastructure faults. A check of 2,245 registered shell and
parent process identities found no matching survivors.

Saved evidence:
[report](runs/original-md-unix-haiku-2026-09-28/report.json),
[per-trial measurements](runs/original-md-unix-haiku-2026-09-28/measurements.json),
and [protocol, provenance and spending](runs/original-md-unix-haiku-2026-09-28/run.json).
Raw transcripts remain private. Controller source:
`85f863bc7e8f4cd2b2019a6694c18853fae180db`.

## New CLI versus original md and Unix — 2026-09-28

The new five-command CLI performed worse than original md under this protocol.
Its success rate was 60.0%, versus 76.7% with original md. The primary difference
was **−16.7 percentage points**, with a 95% bootstrap interval of **−30.8 to
−3.3 points**. The interval is entirely below zero and supports a regression.
Neither comparison with Unix was decisive; an interval crossing zero does not
establish equivalence or noninferiority.

All 360 trials finished: 24 core tasks, three conditions and five repetitions,
with zero retries. This was a fresh campaign, not an extra condition appended
to the earlier baseline. It used `claude-haiku-4-5-20251001`, thinking disabled,
Claude Code 2.1.283, cc2 Max quota, `reference` guidance, and unchanged common
answer contracts and scoring. Each trial retained the 180-second, 30-turn and
$0.10 CLI limits. Both md-enabled conditions could choose the same Unix tools;
unused-md trials were not excluded.

Original md was reconstructed from `0a02ee23fa61ae503b5d858e7440f6c22bb7a196`.
The new CLI was `b8f691c99e5d291ee581a0762f68d4cfc236c8e3`, including
snapshot-backed edit actions. The distinct `legacy` producer was not substituted
for original md. The 48 Unix/original task definitions match the prior baseline
after accounting for the changed controller hash; their outcomes were collected
again and were not pooled with old results.

| Measurement, all 120 trials per condition | Unix only | Original md available | New CLI available |
|---|---:|---:|---:|
| Successful trials | 80/120 | 92/120 | 72/120 |
| Success rate | 66.7% | 76.7% | 60.0% |
| Graded task failures | 38 | 28 | 41 |
| Ungraded limit stops, counted unsuccessful | 2 | 0 | 7 |
| Input tokens | 4,512 | 3,775 | 7,714 |
| Output tokens | 210,695 | 110,835 | 247,686 |
| Cache-read tokens | 8,671,646 | 7,719,181 | 18,673,020 |
| Cache-creation tokens | 588,221 | 685,423 | 1,131,015 |
| Total tokens, all four categories | 9,475,074 | 8,519,214 | 20,059,435 |
| Reported API-equivalent USD | $3.1130862 | $2.7007141 | $5.4153598 |
| Sum of measured attempt seconds | 2,644.0 | 1,732.1 | 3,492.7 |
| Tool-output bytes | 501,628 | 935,049 | 1,540,844 |

The nine limit stops comprise seven cost-limit stops and two turn-limit stops.
All remain unsuccessful workflows in the denominator; none received an invented
semantic grade. Cost-threshold overshoots are included in the reported totals.

The predeclared task-first, trial-second bootstrap used seed 1729 and 10,000
replicates. The secondary difference for new CLI minus Unix was −6.7 points
(95% interval −20.0 to +6.7); original md minus Unix was +10.0 points
(−5.0 to +25.8). These are descriptive secondary comparisons, not a claim chosen
after seeing which interval looked favorable.

Across all trials, the new CLI used 2.01 times original md's reported cost and
2.35 times its total tokens. Against Unix, those ratios were 1.74 and 2.12.
Token categories have different prices, and cache state was observed rather
than controlled. Higher cost also persisted among paired trials where both
conditions succeeded:

| Shared successful trials only | Pairs | First condition's median USD | Second condition's median USD |
|---|---:|---:|---:|
| New CLI / original md | 67 | $0.0481794 | $0.0206317 |
| New CLI / Unix | 62 | $0.0447101 | $0.01473545 |
| Original md / Unix | 69 | $0.0190166 | $0.0147883 |

These conditional medians exclude failures and do not replace all-trial totals.
The new CLI's median cost was 2.34 times original md's on their shared successes.

The largest observed task losses against original md were section replacement
with literal shell metacharacters (T17: 0/5 versus 5/5), pending-task extraction
with physical line numbers (T9: 1/5 versus 4/5), YAML frontmatter extraction
(T21: 2/5 versus 5/5), and inline-link extraction (T22: 1/5 versus 4/5).
These identify fixtures for later investigation, not a proven cause of the loss.

All three fresh canaries passed. The public pilot completed all nine trials,
with eight passes and one retained original-md task failure. Core usage was
$11.2291601 equivalent, below its $11.60 receipt-based stop budget. Including
canaries and pilot, this study used $11.4289671; cumulative recorded usage was
$18.6195889. Runs used subscription quota with paid extra usage left disabled;
API-equivalent amounts are not verified cash charges.

The final report reproduced byte-for-byte from a separate frozen-source export.
All 360 results had complete usage, the requested model and valid live evidence.
There were no permission or infrastructure faults. All 372 attempt registries,
including prerequisites, were closed; 3,996 registered shell and parent process
identities had no matching live survivors. No prompt, task, grader, producer,
model or limit was tuned after launch.

This establishes a regression against original md for the tested Haiku CLI
workflow. It does not establish results for other models, unseen tasks or
Pi/native tools, or isolate command naming from discovery and editing workflow.
The corpus had prior exposure and corrected shared contracts; historical
headline scores are not controls. No default switch, release or merge follows
automatically from this result.

Saved evidence:
[report](runs/cli-interface-comparison-haiku-2026-09-28/report.json),
[per-trial measurements](runs/cli-interface-comparison-haiku-2026-09-28/measurements.json),
and [protocol, provenance and spending](runs/cli-interface-comparison-haiku-2026-09-28/run.json).
Raw transcripts remain private. Controller source:
`d43a9cf996280d3176565c8db6be897a3e5bf086`.

## Redesigned CLI public diagnostic — 2026-10-01

Six public tasks with one repetition per condition are too few to establish a
success-rate improvement. The redesign passed 5/6, the current compact CLI passed
5/6, and original md passed 4/6. The redesign used fewer calls and tokens on these
tasks. Keep it as the next candidate, but do not switch the installed default or
release based on this diagnostic. Recovery of the earlier full benchmark remains
unproved.

All 18 diagnostic trials and three prerequisite checks finished. This was a new
public task set, not the earlier 24-task benchmark. The tasks cover pending-task
extraction, links, YAML frontmatter, a selected checkbox, literal section
replacement and a TOML field change. Each condition received the same tasks,
answer rules, Unix toolkit and limits. Both tool choice and all failures were
retained. The existing runner, grader and report path were reused.

The model was `claude-haiku-4-5-20251001`, thinking disabled, through preserved
Claude Code 2.1.283 on cc2 Max. Reference guidance came from the frozen producer
instructions. Limits were 180 seconds, 30 turns and a soft $0.10 CLI threshold
per attempt, with zero retries. Condition order used seed 1729. Original md was
`0a02ee23fa61ae503b5d858e7440f6c22bb7a196`, current compact was
`b8f691c99e5d291ee581a0762f68d4cfc236c8e3`, and the redesign was
`df2a14ec51e36b295c8fc600e6152724b0327061`.

| Measurement, all six trials per condition | Original md | Current compact | Redesigned |
|---|---:|---:|---:|
| Successful trials | 4/6 | 5/6 | 5/6 |
| Input tokens | 152 | 273 | 99 |
| Output tokens | 3,275 | 6,655 | 2,433 |
| Cache-read tokens | 263,366 | 511,947 | 178,287 |
| Cache-creation tokens | 18,331 | 32,247 | 15,562 |
| Total tokens | 285,124 | 551,122 | 196,381 |
| API-equivalent USD | $0.0795256 | $0.1492367 | $0.0612167 |
| Bash calls | 27 | 47 | 17 |
| Bash error results | 4 | 13 | 1 |
| Calls after the first error in an attempt | 13 | 30 | 3 |
| Tool-output bytes | 7,226 | 25,257 | 4,271 |

The redesign used 64.4% fewer total tokens and 59.0% less reported cost than
current compact. Against original md, the reductions were 31.1% and 23.0%.
These are observed all-trial totals, including failures. Token categories have
different prices, and cache state was observed rather than controlled.

| Shared successful trials only | Pairs | First condition's median USD | Second condition's median USD |
|---|---:|---:|---:|
| Redesigned / current compact | 5 | $0.0126065 | $0.021941 |
| Redesigned / original md | 3 | $0.0126065 | $0.012882 |
| Current compact / original md | 3 | $0.0203148 | $0.012882 |

These conditional medians exclude failures. The redesign's shared-success cost
was lower than current compact, but almost unchanged against original md. They
do not establish a general cost advantage.

The task-first bootstrap used 10,000 replicates and seed 1729. Redesigned minus
original success was +16.7 percentage points, with interval -33.3 to +66.7.
That is inconclusive. Redesigned and current compact had identical outcomes on
all six task pairs. Their empirical interval is [0, 0] because every observed
pair difference is zero; one repetition does not establish equivalence.

Trace inspection explains the narrower interaction result:

- The redesigned agent used md on all six tasks and completed all three file
  mutations through md. Task, link and frontmatter extraction each took one
  Bash call, compared with 4, 7 and 8 for current compact.
- Current compact tried incorrect nested JSON paths for links and repeatedly
  handled snapshot paths. Literal section replacement took 16 calls, including
  an existing-file refusal after `mktemp`; the redesign took five.
- The redesign's sole error was a document reference supplied to a frontmatter
  action. The guard rejected it. A fresh frontmatter reference then succeeded.
  Current compact's TOML trial passed through `sed` after a failed md read; it
  did not exercise the older frontmatter mutation's formatting refusal.
- Three failures contained correct JSON preceded by prose: original md's
  frontmatter answer and both newer interfaces' task answers. The frozen
  contract rejects that wrapper. All three remain failures; inspecting the
  payload did not change the scores.
- Original md's section-replacement trial removed a required payload line with
  a subsequent `sed` edit. Its terminal claim of success did not match the file.

Bash error counts use deduplicated `is_error` results. They do not count every
failed subcommand or incorrect intermediate value. Calls after an error include
later normal work; they are not a causal estimate of recovery overhead.

Diagnostic usage was $0.289979 equivalent. The three successful checks used
$0.0314191, for a total of $0.3213981 against the approved $2.10 stop allocation.
Cumulative recorded usage is $18.940987. Extra paid usage remained disabled per
user confirmation; no billing settings changed. These amounts are not invoices.

Both reports reproduced exactly from a separate export of controller commit
`39632c566995a9dd310f4157f5bf5657129875d2`. All 21 receipts had complete usage
and the expected model. There were no retries, limit stops, permission faults or
infrastructure faults. All 21 process registries were closed; 158 distinct
registered process identities had no matching live survivors. No task, prompt,
grader, producer or limit was tuned after launch. Earlier benchmark results are
unchanged.

Saved evidence: [report](runs/cli-redesign-diagnostic-haiku-2026-10-01/report.json),
[per-trial measurements](runs/cli-redesign-diagnostic-haiku-2026-10-01/measurements.json),
[prerequisite checks](runs/cli-redesign-diagnostic-haiku-2026-10-01/prerequisites.json),
and [protocol, observations and recommendation](runs/cli-redesign-diagnostic-haiku-2026-10-01/run.json).
Raw transcripts remain private. A full matched benchmark requires a separate
scope and budget; this batch authorizes no further trials or default change.

## Keyword grammar diagnostic — 2026-10-01

This small diagnostic cannot establish a general success-rate difference, and
it tests the whole keyword grammar package, not punctuation alone. The keyword
candidate passed 9/12 versus 10/12 for the flag-based redesign, with substantially
more calls and argument errors. Do not adopt universal hyphen removal as built.
Keep the improved flag-based redesign as the preferred candidate; the installed
default remains unchanged.

Six new public tasks were run twice per condition: combined task filters,
literal section selection, a selected checkbox, literal section replacement,
a TOML field change and table-row replacement. This is not the historical
24-task benchmark. The same outcomes, answer rules, Unix toolkit, runner,
grader and report path applied to both conditions. Tool choice was free, and
all failures and fallbacks remain included.

The model was `claude-haiku-4-5-20251001`, thinking disabled, through preserved
Claude Code 2.1.283 on cc2 Max. Each attempt had 180 seconds, 30 turns and a soft
$0.10 CLI threshold, with zero retries. Condition order used seed 1729. Reference
guidance came from each frozen producer: 2,267 bytes for flags, 2,215 for keywords.
The flag baseline was `df2a14ec51e36b295c8fc600e6152724b0327061`; the keyword
candidate was `179bfd8753b2919e28379d81eba5a1661d185a49`. The latter changed
option spelling, multiword action names and help together. Domain operations,
guards and grading stayed the same.

| Measurement, all 12 trials per condition | Flags (`redesigned`) | Keywords |
|---|---:|---:|
| Successful trials | 10/12 | 9/12 |
| Input tokens | 314 | 557 |
| Output tokens | 7,306 | 12,167 |
| Cache-read tokens | 556,644 | 1,014,609 |
| Cache-creation tokens | 37,944 | 54,529 |
| Total tokens | 602,208 | 1,081,862 |
| API-equivalent USD | $0.1683964 | $0.2719109 |
| Bash calls | 56 | 97 |
| Bash error results | 5 | 24 |
| Calls after the first error in an attempt | 16 | 57 |
| Argument/help rejection results | 4 | 19 |
| Help calls, including rejected help requests | 1 | 13 |
| Tool-output bytes | 16,543 | 46,959 |

Keywords used 79.6% more total tokens and 61.5% more reported cost. Token
categories have different prices, and cache state was observed rather than
controlled. On the nine shared successful task/repetition pairs, keyword median
cost was $0.0250171 versus $0.0143655 for flags. These conditional medians exclude
failures and do not establish a general cost difference.

The task-first bootstrap used 10,000 replicates and seed 1729. Keyword minus
flag success was -8.33 percentage points, with a 95% interval from -33.33 to 0.
That is inconclusive, not evidence of equivalence.

The command traces show where the extra work occurred:

- Every trial attempted md. All 12 keyword first calls succeeded, versus 10/12
  flag first calls. But all eight keyword first patch calls failed, versus four
  of eight for flags. Both conditions eventually passed all eight file mutations;
  one keyword frontmatter trial used `sed` after a refused md patch.
- No keyword trial was observed reverting to md's old dash options. Instead,
  table-row trials quoted or escaped `replace table row` as one argument, mixed
  action words with the protocol kind `table_row`, or added unsupported keywords.
  Other edits omitted `target`, supplied a reference positionally, reused read
  filters for mutation, or requested incomplete help paths such as
  `md help patch replace`.
- One keyword table-row trial took 22 Bash calls, with ten error results, before
  succeeding through raw Patch JSON. It cost $0.0722119 equivalent and is included.
- All four task-filter answers put prose around JSON and remain failures. Two
  also omitted the required child-section task: keyword repetition 0 and flag
  repetition 1. The other two isolated JSON payloads were correct; this inspection
  did not change their grades.
- Keyword section-read repetition 0 added introductory prose before the correct
  section payload. That is the sole success-count difference between conditions;
  it does not prove grammar caused lower task success.

Bash counts use deduplicated events. An error count is an `is_error` result,
not every failed pipeline command or wrong intermediate value. Argument/help
rejections were classified from their actual error messages. Calls after an
error include later normal work and are not a causal estimate of recovery cost.
These traces support a problem with the complete action/help/argument package;
they do not isolate bare keyword options as the cause.

One flag table-row trial first attempted an unrelated repository note outside
the trial workspace. The native sandbox returned `Operation not permitted`,
and no contents were returned. The source of the filename was not established;
the attempt and its cost remain included. A separate free scripted-endpoint
probe excluded two specific ancestor/checkout instruction strings from the
pinned CLI's request; it did not establish absence of all ambient context.

All 24 diagnostic attempts completed normally. Both setup checks passed.
There were no retries, limit stops, CLI permission-denial receipts or campaign
infrastructure faults; filesystem sandbox refusals above are distinct from CLI
permission denials. Diagnostic usage was $0.4403073 equivalent, setup checks
$0.0232444, and the total $0.4635517 against the approved $2.60 stop allocation.
Cumulative recorded usage is $19.4045387. Extra paid usage remained disabled
per user confirmation; no billing settings changed. These amounts are not invoices.

Both reports reproduced exactly from a separate export of controller commit
`d9b20a1c614fdfd4694626410b5f99b76c1503a6`. All 26 receipts had complete usage
and the expected model. All 26 process registries were closed; 233 distinct
registered process identities had no matching live survivors. The implementation
gate closed its filename-parsing finding before launch. No task, prompt, grader,
producer or limit was tuned after launch. Earlier benchmark records are unchanged.

Saved evidence: [report](runs/cli-keyword-grammar-haiku-2026-10-01/report.json),
[per-trial measurements](runs/cli-keyword-grammar-haiku-2026-10-01/measurements.json),
[setup checks](runs/cli-keyword-grammar-haiku-2026-10-01/prerequisites.json), and
[protocol, trace classifications and recommendation](runs/cli-keyword-grammar-haiku-2026-10-01/run.json).
Raw transcripts remain private; published projections alone cannot replay the
full trace audit. No further trials, install, release or default change follow
from this diagnostic.

## Long versus short flag guidance — 2026-10-02

This small public diagnostic does not establish equivalence. Both groups passed
10/12, on the same task/repetition pairs. Agents used the short options, but
short-form guidance did not reduce observed tokens, cost or errors. Retain both
spellings in the evaluated candidate and prefer long-form reference guidance.
No installation or release follows from this result.

This compared recommendations, not forced syntax. Both groups used one executable
from `649c0131765be00a08e9bd630dfb114785321285`, accepting native long and short
options through Clap 4.6.0. Command names, help, error messages, domain operations
and guards were identical. The producer's reference was rendered with long
options for one group and short options for the other. Help was not shortened.
The two references were 2,299 and 2,137 bytes: a 162-byte reduction, not a measured
tokenizer saving. Actual spelling choices remain in the results.

The same six public grammar tasks from the keyword diagnostic were run twice
per condition. They are not unseen holdout tasks or the historical full benchmark.
The model was `claude-haiku-4-5-20251001`, thinking disabled, through preserved
Claude Code 2.1.283 on cc2 Max. The existing runner, toolkit, graders and report
path were reused. Each attempt had 180 seconds, 30 turns and a soft $0.10 CLI
threshold, with zero retries. Condition order used seed 1729.

| Measurement, all 12 trials per condition | Long examples | Short examples |
|---|---:|---:|
| Successful trials | 10/12 | 10/12 |
| Input tokens | 315 | 354 |
| Output tokens | 7,195 | 8,104 |
| Cache-read tokens | 542,573 | 609,588 |
| Cache-creation tokens | 36,979 | 39,572 |
| Total tokens | 587,062 | 657,618 |
| API-equivalent USD | $0.1645053 | $0.1809768 |
| Bash calls | 56 | 62 |
| Bash error results | 7 | 10 |
| Argument/help rejection results | 2 | 4 |
| Help calls | 0 | 4 |
| Calls after the first error in an attempt | 14 | 22 |
| Tool-output bytes | 14,498 | 18,082 |

Short guidance used 12.0% more total tokens and 10.0% more reported cost in this
sample. Token categories have different prices; cache state was observed, not
controlled. Across the ten shared successful pairs, median cost was $0.0140505
for short guidance versus $0.0137706 for long guidance. Those medians exclude
failures. No general cost difference is established.

The unchanged task-first bootstrap used 10,000 replicates and seed 1729. Short
minus long success was zero percentage points, with a 95% interval from -25 to
+25. It independently resamples repetitions within each condition, so this
interval need not be zero even when observed task/repetition outcomes match.

Actual option use:

| md invocations | Long examples | Short examples |
|---|---:|---:|
| Long options only | 35 | 2 |
| Short options only | 0 | 37 |
| Mixed long and short | 0 | 2 |
| No options | 15 | 14 |

Every trial attempted md. Short options appeared in 11/12 short-guidance trials;
the remaining trial attempted an option-free read and then used `cat`. The two
long-only calls under short guidance requested help. Both mixed calls occurred
in table-row trials. They remain included, not relabelled as short-only use.
All eight file-mutation trials per group passed through md; none used a Unix
mutation fallback.

The traces do not assign every error to flag length. Both groups supplied wrong
reference kinds or an unsupported literal modifier for table-row replacement.
Short guidance also reused `-S` on an edit, tried `-c` as an inline row payload,
and supplied the invalid kind `frontmatter_container`. Long guidance had two
`jq` precedence errors. One short-guidance read tried to leave the workspace,
then attempted unavailable `ls` and `find`, before reading the staged file with
`cat`. These costs are all retained.

One additional short-guidance shell failure was masked: a temporary-file write
and read outside scratch were refused, but the final pipeline returned `[]`
with `is_error: false`. A later command recovered. The table counts deduplicated
error results, not every failed subcommand; this masked failure is disclosed
separately. Calls after an error also include later normal work, not only recovery.

Four authoritative failures remain unchanged. Long-guidance task-filter
repetition 0 omitted a required child-section task. Short-guidance repetition 0
put prose before the correct JSON payload. Both section-read repetition 1
answers wrapped the correct section in prose and a code fence. Inspecting those
payloads did not change the frozen grades.

All 24 diagnostic attempts and both setup checks completed normally. There were
no retries, limit stops, CLI permission-denial receipts or campaign infrastructure
faults. Filesystem sandbox refusals are distinct from CLI permission denials.
Diagnostic usage was $0.3454821 equivalent; setup checks used $0.0233036. Total
additional usage was $0.3687857 against the approved $2.60 allocation, bringing
cumulative recorded usage to $19.7733244. Extra paid usage remained disabled per
user confirmation; no billing settings changed. These amounts are not invoices.

Both reports reproduced exactly from an independent export of controller
`c128f659a24e12ed506484496e7acb6714cc4fc3`. All 26 receipts had complete usage
and the expected model. All 26 process registries were closed, with no matching
live survivors among 198 registered identities. Before launch, the Rust suite,
737 Python tests, two native scripted-endpoint checks and six applicable gate
lenses passed. An initial incomplete temporary Python environment was replaced
from the existing dependency lock; no product fix was needed for that failure.
No task, prompt, producer, grader or limit was tuned after launch.

Saved evidence: [report](runs/cli-flag-guidance-haiku-2026-10-02/report.json),
[per-trial measurements](runs/cli-flag-guidance-haiku-2026-10-02/measurements.json),
[setup checks](runs/cli-flag-guidance-haiku-2026-10-02/prerequisites.json), and
[protocol, spelling audit and recommendation](runs/cli-flag-guidance-haiku-2026-10-02/run.json).
Raw transcripts remain private. No further trials or installed-default change
are authorized by this batch.

## Redesigned CLI full benchmark — 2026-10-02

This run does not establish equivalence or noninferiority. The redesigned CLI
passed 93/120, original md passed 95/120, and Unix passed 83/120. The primary
difference, redesign minus original, was -1.7 percentage points, with a 95%
bootstrap interval of -15.0 to +10.8. Observed success rates are close, but the
interval still includes a meaningful regression or improvement.

All 360 scheduled trials finished: the same corrected 24 core tasks, three
conditions and five repetitions. Three canaries and nine public prerequisite
trials also passed. There were zero retries, no missing usage, no CLI permission
denials and no campaign infrastructure faults. Two operational limit stops remain
unsuccessful workflows in the denominator, without invented semantic grades.

| Measurement, all 120 trials per condition | Unix only | Original md available | Redesigned md available |
|---|---:|---:|---:|
| Successful trials | 83/120 | 95/120 | 93/120 |
| Success rate | 69.2% | 79.2% | 77.5% |
| Graded task failures | 36 | 25 | 26 |
| Ungraded limit stops, counted unsuccessful | 1 | 0 | 1 |
| Input tokens | 4,176 | 3,919 | 4,286 |
| Output tokens | 182,477 | 119,388 | 127,110 |
| Cache-read tokens | 7,878,283 | 7,906,696 | 8,997,935 |
| Cache-creation tokens | 542,303 | 715,229 | 611,277 |
| Total tokens, all four categories | 8,607,239 | 8,745,232 | 9,740,608 |
| Reported API-equivalent USD | $2.7946085 | $2.8219866 | $2.7621835 |
| Sum of measured attempt seconds | 2,106.7 | 1,666.4 | 1,747.2 |
| Bash calls | 747 | 695 | 766 |
| Bash error results | 117 | 123 | 145 |
| Bash calls after first error | 397 | 343 | 445 |
| Tool-output bytes | 467,695 | 997,089 | 693,591 |

The redesign used **11.4% more total tokens** than original md. Reported cost was
2.1% lower, while tool-output bytes were 30.4% lower. This is not a demonstrated
total-token saving. Token categories have different prices, and cache state was
observed rather than controlled. Bash error counts include errors in ordinary
tools, not only md. They count deduplicated error results, not every failed
subcommand. Calls after the first error include ordinary later work and are not
a causal measure of recovery overhead.

The descriptive secondary differences were redesign minus Unix +8.3 percentage
points (95% interval -5.8 to +22.5) and original minus Unix +10.0 points
(-5.8 to +25.8). Both md conditions had more observed successes than Unix, but
neither interval establishes a general improvement under this sample.
The unchanged task-first, trial-second bootstrap used seed 1729 and 10,000
replicates. No acceptable-loss margin was declared.

| Shared successful task/repetition pairs only | Pairs | First condition's median USD | Second condition's median USD |
|---|---:|---:|---:|
| Redesigned / original md | 82 | $0.0176437 | $0.02023385 |
| Redesigned / Unix | 72 | $0.0180043 | $0.0155754 |
| Original md / Unix | 71 | $0.0200111 | $0.0171691 |

The redesign's median cost was 12.8% lower than original md on their shared
successes. These conditional medians exclude failures and do not replace the
all-trial totals.

The aggregate result hides remaining extraction losses. Pending-task extraction
with physical source line numbers (T9) and standard inline-link extraction
(T22) each scored 1/5 with the redesign versus 5/5 with original md. Literal
section replacement containing shell metacharacters (T17) scored 5/5 with both.
Task counts alone do not identify causes. All 24 task
counts are in the run record; this full run did not include a complete md-adoption
or causal trace audit.

A targeted follow-up on 2026-10-03 found that all eight redesigned T9/T22
failures contained correct JSON preceded by prose. Removing only that prefix
made each payload pass the unchanged frozen grader. Free replay of the pinned
CLI also returned data that projected correctly onto both answer contracts.
This identifies the immediate submission failure, not why the model added
prose or whether a proposed change would prevent it. Official scores remain
unchanged. [Targeted extraction audit](runs/cli-redesign-full-haiku-2026-10-02/extraction-audit.json)
records checks of all 20 original/redesigned answers and the two free CLI checks.

Unix's pending-task repetition 2 (T9) stopped at the soft cost threshold and
reported $0.1050147. The redesign's vault-wide pending-task count repetition 4
(T16) stopped at 30 turns and reported $0.087958. Both receipts have complete
usage, both remain unsuccessful, and neither was retried.

The candidate was source `649c0131765be00a08e9bd630dfb114785321285`, with native
long and short options. Its rebuilt binary and source/build/schema receipts
match the earlier flag-guidance diagnostic. Original md was reconstructed from
`0a02ee23fa61ae503b5d858e7440f6c22bb7a196`. The existing configurable condition
label `current-compact` selects the redesigned source explicitly in this run;
it does not identify the earlier five-command producer `b8f691c...`.

The model was `claude-haiku-4-5-20251001`, thinking disabled, through preserved
Claude Code 2.1.283. Every attempt retained 180 seconds,
30 turns and a soft $0.10 CLI threshold. Guidance was the unchanged `reference`
policy, with the redesign's producer-owned examples: primarily long options,
plus its existing `-i` examples. This was not the mechanically normalized
long-flags diagnostic condition. Tool choice remained free.

All task, input, expected-answer and grader identities match the previous full
comparison. The 48 Unix/original member records differ from that comparison
only in harness hash after removing locator fields; their prompts, producers,
runtime and limits match. Controls were collected again, not pooled. The same
ordinary toolkit was available to every condition. Seed 1729 fixed the serial
schedule and randomized condition order; the six-trial T14/T23 repetition-zero
prefix was included within the 360 trials.

The earlier five-command comparison scored 72/120 versus original md's 92/120.
It is context, not a fourth condition or a matched redesign-versus-five-command
contrast in this run. The corpus has prior exposure and corrected shared answer
contracts; these results are not unseen-holdout validation, an exact recreation
of the historical runtime, or evidence about other models or Pi/native tools.

Core usage was $8.3787786 equivalent. Canaries used $0.0282116 and the public pilot
$0.1266708, for **$8.533661 for this study**. Failed and limit-stopped attempts
remain included. These are CLI-reported usage estimates, not verified cash charges.

No product or harness code change was needed. Before the core campaign launched,
ten targeted checks passed, including the full synthetic grid with stop/resume and independent
reporting, real scripted-endpoint CLI edits, permission refusal, cost-limit
handling and native containment. The initial test command selected a stale
cached fixture pin; correcting that path resolved its three setup errors. An
initial source export omitted the public task registry; adding the exact
committed registry resolved preparation before any public trial launched.

All three final reports reproduced byte-for-byte from a separate export of
controller `a48ca3cb32ddbd86464aaca386e40dcdf52abf49`. Every one of the 372
receipts had complete usage and the expected model. All 372 attempt registries
were closed; none of the 3,364 recorded process identities had a matching live
survivor. Producer pins were reverified after the run. No task, prompt, producer,
grader, model or limit was tuned after launch.

Saved evidence: [report](runs/cli-redesign-full-haiku-2026-10-02/report.json),
[per-trial measurements](runs/cli-redesign-full-haiku-2026-10-02/measurements.json),
[prerequisite checks](runs/cli-redesign-full-haiku-2026-10-02/prerequisites.json),
and [protocol, task counts and verification](runs/cli-redesign-full-haiku-2026-10-02/run.json).
Raw transcripts remain private. This run performs no installation, release,
push or merge, and does not authorize additional trials.
