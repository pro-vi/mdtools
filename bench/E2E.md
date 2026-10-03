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

### Faults and interruption

- **Drive:** inject unknown usage, denied permission, an unfinished start, a
  stale baseline, a competing lock and incomplete decision publication.
- **Observe:** admission holds before another launch; records and unresolved
  reservations remain visible. Rejection never substitutes for an infrastructure
  fault, and missing confirmation trials stay missing.
- **Cleanup:** stop only test-owned processes. Never use process-pattern kills
  or remove a shared workspace to recover a test.
