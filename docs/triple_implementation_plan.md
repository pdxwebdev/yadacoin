# Triple Implementation: Custom Tokens + ML-DSA-65 + KEL v8 Multi-Rotation

Status: **combined scaffolds integrated, consensus wiring still gated off.**
Branch: `feat/triple-implementation` (worktree `/home/t/yadacoin-triple-implementation`,
based on `refs/heads/master` @ `c172634b`).
This document is the integration contract for the three feature lines below.
Where it conflicts with an individual design doc, this document wins for the
combined branch; the individual docs remain the detail references.

## 1. Why these three belong together

All three features modify the same KEL/transaction spine:

| Feature | Source | Base | Carries changes in |
|---|---|---|---|
| Custom tokens | `feat/custom-tokens` | `7d98dbd7` | `chain.py`, `transaction.py`, new `tokenoperation.py` |
| Post-quantum hybrid | `feat/post-quantum-hybrid` | `130239c1` | 12 core files incl. `transaction.py`, `block.py`, `keyrotation.py`, `node.py`, new `pqcrypto.py` |
| KEL v8 multi-rotation | `feat/kel-dual-rotation` | `c172634b` | 10 core files incl. `transaction.py`, `keyeventlog.py`, `keyrotation.py`, new `dualrotation.py` |

The individual designs already anticipated each other:

- The token design states the single-transaction model is expected and requires
  keeping pairing/apply logic in one module (`docs/token_design.md` §2.7, §8).
- The v8 design fuses exactly the unconfirmed + confirming pair that token ops
  were designed to ride (`docs/kel_dual_rotation_v8.md` §1–2).
- The PQ design makes KEL and block signatures hybrid and is explicit that KEL
  transaction formats must not silently downgrade
  (`docs/post_quantum_merge_orchestrator.md` §7.2).

Combining them is therefore not a convenience merge: tokens need v8 to avoid
building a pairing model that v8 removes, and PQ must cover the v8 element
signatures or the fused form would be a signature downgrade.

## 2. Combined architecture

### 2.1 One KEL step = one transaction (v8)

- A KEL advance is one version-8 transaction whose `rotations` array carries
  the unconfirmed element plus N confirming elements
  (`yadacoin/core/dualrotation.py`, `Transaction._verify_multi_rotation`).
- Element 0 keeps the transaction-level scalar KEL fields, inputs, outputs and
  the transaction signature. Elements >= 1 are bare key reveals that each carry
  their own signature.
- Legacy unconfirmed + confirming pairs stay valid until
  `CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK` (Phase B).

### 2.2 Token operations ride the fused transaction

- Every token op is `TokenOperation.RELATIONSHIP_KEY = "token"` attached to
  element 0's relationship. The fused transaction is signed by the acting
  identity's current key and consumes the same slots as any KEL step.
- Token semantics previously defined as "apply when the confirming entry is
  included" become "apply when the fused transaction is included". The fused
  transaction *is* the pair; there is no separate confirming transaction.
- The pairing/apply logic must live in one module (`tokenoperation.py`) and be
  driven from two drivers: the legacy v7 pair driver (pre-Phase B) and the v8
  driver (Phase B onward). A token op is never applied twice and never applied
  from an unconfirmed half alone.
- Token balances remain keyed by KEL inception tag, so they survive rotation.

### 2.3 PQ hybrid signatures

- The transaction signature is hybrid (ML-DSA-65 + secp256k1) for KEL-carrying
  transactions at/after `PQ_SIGNATURE_FORK` (`Transaction.verify_signature`,
  `requires_pq_signature`).
- Every rotation element signature must also be hybrid at/after
  `PQ_SIGNATURE_FORK`. The element signature path
  (`Transaction._verify_detached_signature`) currently verifies secp256k1 DER
  only; it must accept the hybrid envelope and require it on the same schedule.
  This is **not yet implemented**; it is task I4 below.
- The PQ commitment is per KEL inception and unique. Resolution must see the
  fused transaction's commitment fields and every element, not only element 0.
- Ordinary wallet transfers remain legacy; tokens are KEL-carried, so token ops
  are inside the PQ boundary by construction.

### 2.4 Hash preimage

The v8 preimage is the v7 preimage plus `rotations_to_string(self.rotations)`
appended after `prev_public_key_hash`. The integration additionally appends the
same `|pq:<ml_dsa_public_key>|` suffix used by v7 when a commitment is present.
This was a gap found during integration: the textually merged v8 branch omitted
the PQ suffix, which would have let a v8 transaction's PQ commitment be swapped
without invalidating the transaction signature. Fixed in
`Transaction.generate_hash`.

Unknown-version rejection (`version > MULTI_ROTATION_TXN_VERSION` raises) is
still deliberately not implemented; it must land with Phase B, never earlier.

### 2.5 Fork schedule constraints

Required ordering, with real heights to be set by one coordinated release:

```
KEL_MULTI_ROTATION_FORK
  <= KEL_ROTATION_PAIR_REMOVAL_FORK
  <  TOKEN_OPERATIONS_FORK
  <= PQ_COMMITMENT_FORK
  <  PQ_SIGNATURE_FORK
```

- Tokens activate only after v8 is the accepted carrier; the combined branch
  does **not** support token ops on legacy v7 pairs (decision D2).
- Current placeholders: v8 `630000`, pair removal `630144`, tokens `10**9`,
  PQ commitment `1_000_000_000`, PQ signature `1_000_000_001`. The token
  placeholder collides with the PQ commitment placeholder and must be moved
  before activation; the ordering invariant above is the contract.
- Nothing in this branch activates any of these forks.

## 3. Merge provenance and conflict resolution

Patches were exported from the three worktrees without modifying them, applied
in dependency order (v8 -> tokens -> PQ) with `git apply --3way`.

| Conflict | Resolution |
|---|---|
| `chain.py` fork constants | Kept all three blocks (v8 + classmethods, token fork, PQ forks + ordering assert). Additive, no semantic overlap. |
| `keyrotation.py` KEL anchor derivation | Kept the newer target-walk derivation with `DERIVE_TIP_SIGNER_MAX_STEPS` from master; the PQ patch only supplied stale context there. PQ derivation changes elsewhere applied cleanly. |
| `transaction.py` class defaults | Kept both `rotations = ()` and `_normalize_pq_public_key`. |
| `transaction.py` `__init__` / `from_dict` | Kept both `rotations` and `pq_public_key` fields. |
| `transaction.py` `verify` signature | Kept both `check_multi_rotation` and `check_token_ops`. |
| `transaction.py` v8 preimage | **Semantic fix**: added the PQ suffix to the v8 preimage (see §2.4). |

All remaining files applied cleanly: `block.py`, `blockchain.py`,
`branchannouncement.py`, `identityannouncement.py`, `keyeventlog.py`,
`miningpool.py`, `miningpoolpayout.py`, `mongo.py`, `transactionutils.py`,
`tcpsocket/node.py`, `websocket/base.py`, `graphutils.py`, `docs/index.md`.

## 4. What is merged and what is not

Merged scaffolds:

- `yadacoin/core/dualrotation.py` + `test_dualrotation.py` (40 tests)
- `yadacoin/core/pqcrypto.py` + `test_pqcrypto.py`
- `yadacoin/core/tokenoperation.py` + `test_tokenoperation.py`
- All tracked modifications from the three worktrees, conflict-resolved above
- Design docs: `docs/custom_tokens_plan.md`, `docs/token_design.md`,
  `docs/post_quantum.md`, `docs/post_quantum_merge_orchestrator.md`,
  `docs/kel_dual_rotation_v8.md`
- Integration lab: `tests/integration/` with 14 configurable JSON scenarios
  (11 active, 3 pending) and a JSONL runner with live state. The kickoff /
  monitoring dashboard lives in the local `plugins/integrationlab` plugin and only
  invokes the runner CLI. See `docs/integration_testing.md`.

Still gated off / not wired:

- No token consensus validation: `check_token_ops` is threaded but has no body
  implementation yet; no token collections; no `_apply_token_operations`.
- No v8 element-level `key_event_log` writes (kel P2), so tips and PQ
  commitments for elements >= 1 are not yet persisted.
- No v8 rotation array indexes in `mongo.py` (kel P2.2).
- No hybrid element signatures (I4).
- No PQ commitment resolution across `rotations` elements (I4).
- No block-template changes for fused/token units (I3).
- Coinbase/pool payout v8 collapse not done (kel P3.3).

## 5. Integration work, dependency-ordered

### I1 — Storage and indexing foundation (blocking everything else)
1. `mongo.py`: rotation array indexes on `transactions.rotations.*` and
   `miner_transactions.rotations.*` (kel P2.2) plus the existing PQ indexes.
2. `KeyEventLog.init_async` / on-chain writes: one entry per rotation element
   with `element_index`, correct `counter`, tip = last element (kel P2.1).
3. Ensure `Transaction.ensure_kel_slot_index` covers per-element slots (kel
   P2.3). Exit: fused txn yields N key_event_log entries; spend from a fused
   tip resolves; UTXO paid to Kn+3/Kn+4 is spendable.

### I2 — Verification wiring
1. Thread `check_multi_rotation` through all call sites listed in
   `docs/kel_dual_rotation_v8.md` §6 (kel P1.1) and `iter_key_event_txns`
   through `KeyEvent` / `KeyEventLog` (kel P1.2–P1.4).
2. Token verification: implement the `check_token_ops` body from
   `docs/token_design.md` §6.4, driven by the fused transaction's element 0.
3. PQ: add hybrid element-signature verification and commitment resolution
   across all rotation elements (I4 dependencies), gated by
   `PQ_COMMITMENT_FORK` / `PQ_SIGNATURE_FORK`.
Exit: v8 accepted at/after fork and rejected below; token ops rejected below
`TOKEN_OPERATIONS_FORK`; pre-fork legacy suite unchanged.

### I3 — Token ledger on the fused path
1. `TokenLedger.apply/reverse` + `TokenStorage` (§5–7 of the token design) with
   a single apply point for fused transactions.
2. `consensus.insert_block`: `_apply_token_operations` after block insert,
   reversal before the reorg delete (token design §9).
3. Pair/fused driver consolidation in `tokenoperation.py` so the legacy pair
   and v8 paths cannot diverge. Exit: create/transfer/approve/transfer_from/
   mint/burn/pause tests; reorg rollback; no double apply.

### I4 — PQ on the fused path
1. Hybrid `Transaction.verify_signature` already landed; extend
   `_verify_detached_signature` for element signatures.
2. Commitment resolution must scan `rotations[*].public_key` /
   per-element KEL entries (I1) and reject conflicting keys per inception.
3. Block validation: hybrid block signature and per-element commitment checks
   (`block.py` PQ path). Exit: hybrid v8 txn verifies only with the committed
   key; mixed legacy/hybrid element signatures rejected after the signature
   fork; pre-fork rejection covered.

### I5 — Block production and selection
1. `Block.select_kel_chains_for_block`: a fused transaction occupies the whole
   step; never split or defer half of it (kel P3.1).
2. Token fee/priority: one fused unit per op; no pair ranking once v8 is
   mandatory (replaces token risk 16).
3. Coinbase re-anchor and pool payout collapse to one v8 transaction each
   (kel P3.3); pool protocol updated in lockstep.
4. `Block.validate_transactions`: enforce Phase B legacy-pair rejection.
   Exit: mixed-format blocks accepted during the buffer; legacy pairs rejected
   after `KEL_ROTATION_PAIR_REMOVAL_FORK`; miner/pool round trips green.

### I6 — Wallet, P2P, surfaces, activation
1. `TU._send_with_kel` / `build_multi_rotation_txn` selection and anchor
   bookkeeping advancing two steps (kel P5).
2. P2P protocol/min version bumps at Phase B (kel P4); KEL anchor negotiation
   and peer caches reflect multi-element advances.
3. Token HTTP/CLI surfaces (token design §11) and protocol docs.
4. Activation: set all five heights from one release plan; operator note.
   Exit: two-node simulator run with v8 token ops, PQ enrolled identities, and
   a reorg.

## 6. Test matrix

Combined regressions must cover:

- v8 txn structural/links/preimage/expansion (existing 40).
- Token op round-trip and validation (existing).
- PQ envelope/commitment (existing).
- v8 + token relationship: parse, hash, verify, slot uniqueness.
- v8 + PQ: hybrid txn and element signatures, preimage includes commitment,
  conflicting commitments rejected, pre-fork rejection.
- v8 + token + PQ in one transaction: preimage stability, signature coverage,
  acceptance only at/after all relevant forks.
- Reorg rollback of token events written by fused transactions.
- Key-event indexing: two entries per fused txn, tip = last element, spend from
  fused tip.
- Block template: no split of a fused unit; Phase B pair rejection.

Verified in this worktree so far:

- `test_dualrotation.py`, `test_pqcrypto.py`, `test_tokenoperation.py`:
  **114 passed**.
- Integration lab (`pytest tests/integration`): **19 passed**; scenario runner
  `--all`: **11 passed, 3 skipped (pending)**; plugin contract tests
  (`pytest plugins/integrationlab/tests`): **4 passed**.
- Broader core regression (transaction, keyeventlog, keyrotation, chain,
  identity/branch announcements, mongo, miningpool, payout, blockchain):
  **1155 passed, 11 failed**. All 11 are `test_keyeventlog.py` failures from
  the pre-existing local environment issue `AttributeError: module 'pyrx' has
  no attribute 'PyRX'`; the same failures reproduce on `master` at
  `c172634b` before any of this work.

## 7. Open decisions

Consolidated from the three design docs; resolve before activation, not before
integration work.

1. Activation heights for the five forks (ordering invariant in §2.5).
2. Whether token ops must also be supported on legacy v7 pairs during the
   buffer, or v8-only (recommended and assumed: v8-only).
3. Fee policy for fused transactions: one tx carrying N rotations pays for one
   slot or N (affects miner preference and Phase B).
4. `MAX_ROTATIONS_PER_TXN` (currently 4) and rotation-aware block weighting if
   raised.
5. PQ migration of existing identities and whether element keys require their
   own PQ commitments.
6. Takedown exemption for token KEL entries.
7. Token recipient inception requirement, pause scope, batch caps.
8. Bridge trust model (federation vs dynamic-node threshold vs light client).
9. Unknown-version hash rejection timing (must ship with Phase B).

## 8. Hard prohibitions on this branch

- Do not activate any fork constant without an explicit coordinated release.
- Do not weaken PQ checks to make another feature pass.
- Do not apply token ops from an unconfirmed half or twice from a fused txn.
- Do not recompute token state from stored relationships (takedown clears them).
- Do not mix legacy pair assumptions into the v8 driver after Phase B.
- Do not commit unrelated operator/plugin changes into this branch.
