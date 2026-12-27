# Integration Testing: Configurable Scenarios and Dashboard

The repo ships a self-contained integration lab under
`tests/integration`. It exercises the real core modules (v8 rotation scaffold,
token ledger, PQ hybrid envelope, fork gates) without MongoDB, network access,
or a running node. Scenarios are declarative JSON documents, so new coverage
can be added or re-parameterised without touching Python.

## Layout

```
tests/integration/
├── engine.py             # action registry, context, scenario runner
├── runner.py             # CLI runner with JSONL events and live state file
├── scenarios/*.json      # configurable scenario catalog
├── test_scenarios.py     # every active scenario must pass
└── test_runner.py        # runner state/event contract

plugins/integrationlab/        # local (untracked) dashboard plugin
├── handlers.py           # regnet-only Tornado routes
├── lab.py                # spawns the runner, reads state/events
├── static/ · templates/  # dashboard UI
└── tests/                # plugin-side contract tests
```

## Quick start

Run every active scenario (pending scenarios are summarised but not executed):

```bash
./venv/bin/python -m tests.integration.runner --all
```

Run one scenario with config overrides:

```bash
./venv/bin/python -m tests.integration.runner \
  --scenario triple-v8-token-pq \
  --override TOKEN_OPERATIONS_FORK=640000 \
  --override PQ_COMMITMENT_FORK=650000
```

External scenario packs need no code changes: point the runner at another
directory with `--scenario-dir` (repeatable), or drop a JSON file into the
tracked catalog. Duplicate ids across directories are rejected.

```bash
./venv/bin/python -m tests.integration.runner   --scenario my-feature-smoke   --scenario-dir /path/to/scenario-pack
```

Run the framework's own tests:

```bash
./venv/bin/python -m pytest tests/integration -q
```

The dashboard is a **local plugin**, not tracked test code. It lives in
`plugins/integrationlab` (workspace-local, since `plugins/` is gitignored by the
host repo) and shells out to the runner above. Start a node on `regnet` with
the plugin present and open `http://<node>:<port>/integration-lab`; the plugin
answers only on `regnet`. Run state is stored under `.integration-work/runs/`
(gitignored). See `plugins/integrationlab/README.md` for enabling and limits.

## Scenario format

A scenario is a JSON object:

```json
{
  "id": "tokens-ledger-lifecycle",
  "title": "Token lifecycle on the fused KEL path",
  "description": "Human summary for the dashboard.",
  "features": ["tokens", "multi_rotation"],
  "tags": ["ledger", "smoke"],
  "requires_mldsa": false,
  "blocked_by": null,
  "config": {
    "height": 640000,
    "KEL_MULTI_ROTATION_FORK": 630000,
    "TOKEN_OPERATIONS_FORK": 640000
  },
  "steps": [
    {"action": "identity.create", "id": "alice"},
    {"action": "assert.equal", "actual": "$height", "expected": 640000}
  ]
}
```

- `config` is applied to the real `CHAIN` constants for the duration of the
  run and restored afterwards, so fork boundaries are genuinely configurable.
  Unknown keys stay in the scenario config and are available to steps as
  `$config.<key>`. CLI/dashboard overrides follow the same rule: any identifier
  key is accepted, and numeric fork/height keys are coerced to non-negative
  integers.
- `blocked_by` marks a scenario as pending. Pending scenarios are listed in the
  dashboard and reported as `skipped`, never as green.
- `requires_mldsa` skips the scenario with a reason when the installed
  `cryptography` build lacks ML-DSA-65.
- Steps support `label` (display name) and `expect_error` (substring that must
  appear in the raised error; the step is then reported as `expected_error`).
- `features` drives availability. A scenario runs only when the feature code it
  names is present on the current branch (`multi_rotation`, `pq`, `tokens`,
`credentials`, `revocation`);
  otherwise it is reported as `skipped` with `feature unavailable: ...` and
  listed as unavailable in the dashboard. Unknown feature names are treated as
  informational. This lets the same catalog run on master and on every feature
  worktree without code changes.

### References

Step values starting with `$` resolve against the run context:

| Reference | Value |
|---|---|
| `$alice.address` | identity address |
| `$alice.public_key` | identity compressed public key (hex) |
| `$token` | token id saved by `token.op` / `save_as` |
| `$rot` | rotation element list |
| `$rot_keys` | private keys for every rotation element |
| `$h8_txn` | transaction object saved by `txn.hash` |
| `$pqalice.public_hex` | ML-DSA public key |
| `$sig` | signature saved by `pq.sign` |
| `$config.<KEY>` / `$height` | active config / current height |

### Actions

| Action | Purpose |
|---|---|
| `identity.create` | deterministic secp256k1 identity (`private_key`, `public_key`, `address`) |
| `chain.advance` / `chain.reorg` | move the simulated tip; reorg reverses token events above the new tip |
| `token.op` | validate and apply a real `TokenOperation` to `TokenLedger` |
| `assert.token` | balance, supply, allowance, exists, paused assertions |
| `token.roundtrip` | `Transaction` relationship parse/wrap/round-trip for token ops |
| `rotation.build` / `rotation.assert` | build and validate linked `KELRotationElement` arrays |
| `txn.hash` | compute the real v7/v8 preimage (optionally with token op and PQ key) |
| `txn.sign_rotations` | sign each confirming reveal over the transaction hash |
| `txn.verify_rotations` | call the real `_verify_multi_rotation` gate (height or explicit flag) |
| `claim.build` / `claim.verify` / `claim.roundtrip` | sign, verify and Transaction round-trip a claim announcement |
| `credential.build` / `credential.roundtrip` | build a v1/v2 credential announcement and round-trip its relationship |
| `revocation.build` / `revocation.verify` | sign and verify a revocation announcement |
| `revocation.index` / `revocation.assert` | build a verified revocation index and assert issuer/claim decisions |
| `announcement.verify` | call `Transaction.verify` on a claim or revocation announcement, including the fork gate |
| `pq.keygen` / `pq.sign` / `pq.verify` | deterministic ML-DSA keys and hybrid envelope checks |
| `pq.build_txn` / `pq.verify_txn` | build and verify a PQ-only v8 transaction with one ML-DSA signature |
| `pq.parent` / `pq.attach_parent` | synthesize a spent output and attach it to a v8 input |
| `pq.tamper_txn` | corrupt the transaction signature, hash, or an input id before a negative check |
| `pq.verify_consensus` | run the full `Transaction.verify` consensus path on a v8 transaction |
| `pq.build_coinbase` | build the single ML-DSA signed v8 coinbase |
| `pq.build_rotation_txn` / `pq.verify_rotation_txn` | build and verify a fused PQ KEL rotation transaction |
| `pq.tamper_rotation` | corrupt an element signature or revealed key before a negative check |
| `pq.available` | assert ML-DSA availability |
| `fork.assert_order` / `fork.gate` | schedule invariant and per-feature height gates (including `secret_announcement`, `device_branch`) |
| `secret.build` / `secret.roundtrip` | build a `SecretAnnouncement` anchor and round-trip it through `Transaction` |
| `vault.put` / `vault.get` / `vault.versions` / `vault.delete` / `vault.resolve` | exercise the secretvault service with a fake Sia store and fake chain/mempool anchor ledger |
| `keymanager.sign_verify` / `keymanager.data_key` | ML-DSA sign/verify with context binding and hybrid data-key wrap/unwrap |
| `tree.add_branch` / `tree.addresses` / `tree.tip` / `tree.spend_auth` | identity-tree branch docs, tip detection and cross-key spending authorization |
| `deviceprovision.roundtrip` | create a device request, validate/broadcast a signed rotation, reject a mismatch and unseal the seed |
| `assert.equal` / `assert.not_equal` / `assert.var` | generic value assertions |

## Catalog

Active (must pass where available):

- `generic-smoke` — identity/config/height/assertions; runs on any branch.
- `kel-v8-rotation-links` — links, reveal signatures, deterministic preimage, cap.
- `kel-v8-preimage` — v7 vs v8 divergence, rotation and PQ commitment binding.
- `kel-v8-fork-boundaries` — acceptance only at/after the fork, explicit flag.
- `tokens-ledger-lifecycle` — create/mint/transfer/permit/burn/pause.
- `tokens-reorg-rollback` — reorg reverses events exactly, replay at a new height.
- `tokens-invalid-ops` — overspend, allowance, cap, over-burn, non-canonical, unknown.
- `pq-hybrid-envelope` — committed, mismatched, tampered, unbound verification.
- `pq-commitment-binding` — envelope binds to the identity's committed key.
- `pq-v8-signature-consensus` — the single transaction signature authorizes all
  inputs; tampered signatures and a foreign signer are rejected.
- `pq-v8-signature-authorization` — the transaction signer is the KEL owner; no
  per-input signature exists.
- `pq-v8-coinbase-signature` — v8 coinbase is a single ML-DSA signed transaction.
- `pq-element-signatures` — fused PQ KEL rotations carry per-element ML-DSA
  signatures over the transaction hash.
- `triple-v8-token-pq` — token op in a PQ-committed v8 carrier, end to end.
- `credentials-claim-announcement` — claim announcements validate structure,
  round-trip, and are fork-gated; the carrying transaction is the signature.
  Delegator claims list the claim transaction IDs they may issue. Delegation is one hop: only the root may issue a delegator claim.
- `credentials-credential-claim-binding` — v2 requires `claim_transaction_id`
  and commits it to the preimage; v1 keeps its historical preimage including
  the legacy `issuer_username_signature`.
- `credentials-revocation-announcement` — revocations name the grant
  transaction ID they withdraw, carry no nested signature, and revoked grants
  map back to issuer/claim pairs.
- `fork-schedule` — shipped constants satisfy the combined ordering invariant.
- `fork-schedule-invalid` — broken override is rejected.
- `secret-anchor` — secret anchor structure, preimage, Transaction round-trip
  and `SECRET_ANNOUNCEMENT_FORK = 628000` gate.
- `secretvault-lifecycle` — chain-authoritative put/get/versions/delete and
  `vault://` resolution with mempool broadcast timing.
- `keymanager-kms` — ML-DSA sign/verify, context binding and hybrid data-key wrap.
- `identity-tree-spending` — branch docs, nested tree addresses, tip detection
  and cross-key spending authorization.
- `deviceprovision` — provisioning request, signed device-branch rotation,
  software-wrap binding, mismatch rejection and unseal.

Pending (blocked, reported as skipped with the blocking task from the quadruple
plan): `token-pair-driver` (I2), `coinbase-v8-collapse` (I3). Feature scenarios
are additionally skipped, with an availability reason, on branches that do not
contain their modules.

## Runner contract

`tests.integration.runner` writes:

- `--state-file`: atomic JSON snapshot updated after every event, with per-run
  status, counts, steps, notes and error. This is what the dashboard reads.
- `--events-file`: append-only JSONL stream (`scenario_started`,
  `step_started`, `step_finished`, `note`, `scenario_finished`).

Exit code is `1` when any selected scenario fails, `0` otherwise (skips do not
fail the run).

## Browser client transition (Playwright)

`GET /get-height` reports `v8_activation_height` so clients use the node's
actual activation height instead of the mainnet constant. The password client
reads it in `chainUsesV8`.

Install the optional browser dependency once:

```bash
./venv/bin/pip install playwright
./venv/bin/python -m playwright install chromium
```

Run the live client gates:

```bash
YADA_REGNET=1 pytest tests/integration/regnet/test_client_transition.py -q
YADA_REGNET=1 pytest tests/integration/regnet/test_scroller_browser.py -q
```

`test_client_transition.py` covers the pre-fork v7 path, a born-v8 inception
and rotation, and v8 propagation to a peer. The password page is served from a
separate local origin so the node treats it as a normal site branch rather than
its own operator vault. `test_scroller_browser.py` serves the real scroller demo
and asserts its "Pay from this node" flow calls the node `/send-transaction`
route after the fork height is exposed. `test_explorer_browser.py` opens the
first v8 block in the explorer at mobile dimensions.
`test_node_announce_browser.py` unlocks, submits the real announcement form,
and mines the announcement. `test_derived_child_browser.py` upgrades the KEL,
authorizes the next PQ signer, and mines the PQ derived-child rotation. `test_lab_ui_browser.py` runs the smoke test through the lab UI and
checks state, events, and the run log.

### Lab browser provider

Browser tests are first-class lab tests without going through the scenario
JSON DSL. `tests/integration/browser_catalog.py` lists them, and
`python -m tests.integration.browser_runner` runs one or more pytest node IDs
sequentially and writes the same `state.json` + `events.jsonl` contract as the
server scenario runner.

- The lab UI marks them with a `browser` badge.
- Browser runs are serialized: only one may be active at a time.
- Overrides use the same JSON box. `height` moves the regnet start height and
  `KEL_MULTI_ROTATION_FORK` sets the activation height.
- Browser runs create a per-run `artifacts_dir` and record failure screenshots, optional traces, and pytest logs in run state/events.
- The runner exports `YADA_BROWSER_START_HEIGHT`,
  `YADA_BROWSER_V8_HEIGHT`, and `REGNET_LAB_FORKS` to the test process.
- `playwright_available` is reported by `/integration-lab/api/scenarios`; the
  UI disables browser tests when Playwright or Chromium is missing.

## Dashboard plugin API

Served by `plugins/integrationlab`, on `regnet` only:

| Method | Path | Purpose |
|---|---|---|
| GET | `/integration-lab` | dashboard page |
| GET | `/integration-lab/api/scenarios` | catalog metadata plus ML-DSA availability |
| GET | `/integration-lab/api/runs` | run summaries, newest first |
| POST | `/integration-lab/api/runs` | `{"scenarios": [...], "browser_tests": [...], "overrides": {...}, "include_pending": bool}` |
| GET | `/integration-lab/api/runs/<id>` | run state, steps, log tail |
| GET | `/integration-lab/api/runs/<id>/events?since=N` | incremental JSONL events |
| POST | `/integration-lab/api/runs/<id>/stop` | terminate the run's process group |

The plugin does not import the engine or Playwright. It invokes
`python -m tests.integration.runner` or `python -m tests.integration.browser_runner`;
the state file and event stream are the only contract. Keep it off mainnet and
testnet.

## Extending

Add a JSON file to `tests/integration/scenarios/` with a unique `id`, or keep
the pack outside the repo and pass `--scenario-dir`. Existing scenarios need no
Python. A genuinely new operation adds one handler to `engine.py` with
`@action("name")`; the validator, runner, dashboard and external packs pick it
up automatically. When a pending feature lands, remove its `blocked_by` field
and extend its steps; the scenario becomes part of the active gate.
