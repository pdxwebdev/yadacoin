# Rotation-only v8 JSON schema refactor plan

Status: implemented. Canonical v8 serialization is rotation-only; legacy root
fields are accepted on input and rejected on mismatch. Single-element rotations
represent standalone one-step v8 KEL events (wallet inception, off-chain
password branch), while fused advances use two elements.

## 1. Schema contract

Canonical v8 JSON root keeps only the transaction envelope:

```text
version, time, id/signature, public_key, pq_public_key, inputs, outputs,
fee, masternode_fee, relationship, relationship_hash, counter,
inception_public_key_hash, rotations[]
```

Remove from the v8 root:

- `public_key_hash`
- `prerotated_key_hash`
- `twice_prerotated_key_hash`
- `prev_public_key_hash`

Move them into each `rotations[]` element:

```json
{
  "public_key_hash": "Kn+1",
  "prerotated_key_hash": "Kn+2",
  "twice_prerotated_key_hash": "Kn+3",
  "prev_public_key_hash": "Kn",
  "public_key": "...",
  "signature": "..."
}
```

`prev_public_key_hash` links element 0 to the KEL tip and each later element to
the previous element's `public_key_hash`; every element serializes it
explicitly. Hash preimages are unchanged for fused vectors: the internal root
mirror is derived from `rotations[0]`. A single-element rotation has no extra
rotation-string fragment in the preimage (its fields are already in the mirrored
scalars), preserving legacy root-only single-step hashes.

## 2. Compatibility decisions

- v7 serialization remains exactly as-is.
- v8 `to_dict()` emits the rotation-only schema.
- v8 `from_dict()` accepts both new and legacy root-field forms during
  migration, validates consistency when both exist, and reconstructs internal
  `Transaction` attributes from `rotations[0]`.
- Any v8 transaction with `prerotated`, `twice_prerotated`, or `prev` fields
  must have a `rotations` array.
- Mongo queries and indexes that currently query top-level
  `transactions.public_key_hash` / `prerotated_key_hash` /
  `twice_prerotated_key_hash` / `prev_public_key_hash` must be updated to match
  `transactions.rotations.*` (with legacy `$or` compatibility during rollout).
- PQ wallet-init / off-chain single-step v8 transactions are rotation-bearing:
  `rotations` contains one element with all four hash fields. Precommitment
  fields must be populated on every newly produced v8 transaction; coinbase and
  value-bearing pool payouts are fused two-rotation events on the miner PQ
  chain, and only optional `confirming_*` fields may be blank on single-step
  events.

## 3. Parallel workstreams

### Agent A — Core model and storage
Files: `yadacoin/core/transaction.py`, `dualrotation.py`, `keyeventlog.py`,
`block.py`, `mongo.py`, core unit tests.

- Add `prev_public_key_hash` to rotation element serialization/validation.
- Make v8 `to_dict` rotation-only; make `from_dict` reconstruct/verify root fields.
- Update KEL/block/Mongo queries and indexes.
- Sweep pool payout consumers of coinbase/KEL fields (`miningpoolpayout.py`,
  `miningpool.py`, pool accounting plugin) whenever the v8 envelope/schema
  changes; keep reward detection, spent detection, payout builder, fee
  bump/re-sign, and settlement metadata propagation in the change inventory.
- Unit tests: v7 compatibility, v8 canonical serialization, legacy input
  migration, mismatch rejection, hash/signature stability, pool payout
  round-trip.

### Agent B — Builders and clients
Files: `pqv8.py`, `keyrotation.py`,
`plugins/passwordrotation/packages/core/src/pq.ts`,
`plugins/fileannouncement/service.py`, `plugins/nodeapi/node_announce.py`,
`yadakeyeventwallet/src/shared/pqTx.js`, client vector tests.

- Emit rotation-only v8 transactions with `prev_public_key_hash` in elements.
- Keep transaction hash/signature parity with Agent A vectors.
- Update `yadakeyeventwallet` PQ init/send paths and rebuild browser bundle.

### Agent C — Tests, regnet, and docs
Files: `tests/integration/scenarios/*`, `tests/integration/engine.py`,
`tests/integration/regnet/test_pq*`, `docs/kel_dual_rotation_v8.md`,
`plugins/yadaarchdocs/site/content/02-v8-consensus.md`,
`07-clients-hardware.md`, manifest.

- Update JSON fixtures/scenarios for rotation-only v8.
- Add regnet compatibility test: old root-field v8 input vs new rotation-only output.
- Update docs diagrams/tables to root envelope + nested commitments.
- Add rejection test for malformed/mismatched legacy root fields.

### Agent D — Release/deployment (after A–C)
- Bump core patch version/tag (likely `v14.0.4`), refresh independent plugin tags.
- Rebuild/sync wallet UI, deploy controlled nodes, rerun activation/soak/Playwright gates.
- Verify a real pool win at the activation boundary attaches and records a v8
  payout transaction; include pool payout in the major-update inventory.

## 5. Validation evidence (branch state)

- Unit suite: `3639 passed` with `yadacoin.core` 100% coverage (16,749 stmts).
- Plugin tests: 31 passed; passwordrotation TS typecheck + v8/signing validators;
  wallet `npm run test:pq` 4 passed.
- Integration: PQ vectors, scenario DSL, runner 31 passed.
- Live regnet: canonical multi-rotation endpoint, single-rotation wallet
  initialization mined with rotation-only stored doc, client transition (3),
  PQ QR browser scan, node announcement, derived child, activation/soak (2),
  remaining browser suite (smoke/scroller/explorer/lab), P2P KEM (2),
  transaction endpoint (4), PQ spend (1), and full-cluster fork transition
  (2 passed, 1 strict xfailed) all passed.
- Mongo query/index migration uses wildcard KEL indexes plus a partial unique
  `rotations.prev_public_key_hash` + `rotations.public_key_hash` slot index
  (`kel_slot_unique_v2`).

## 6. Release/deployment state

Core `v14.0.4`, plugin releases, wallet app, and architecture docs are
committed, tagged, and pushed. Controlled-node deployment and the remaining
release gates (24h soak, independent audit, public testnet rehearsal) are still
pending.


## 7. Flat v8 schema update (2026-12-20)

The rotation-array wire format in this plan was superseded by the fixed flat
envelope: root `public_key` + primary KEL hashes and optional `confirming_*`
fields (blank strings when absent). `pq_public_key` and the `|pq:` hash suffix
were removed; v7 uses `public_key` for secp or 1952-byte ML-DSA keys.
