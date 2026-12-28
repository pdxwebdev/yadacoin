# KEL multi-rotation transactions (transaction version 8)

Status: **implemented; v8 wire/JSON schema is rotation-only.** Branch:

> **Current v8 schema update (2026-12-20):** v8 transactions are flat rather
> than rotation-array-based. The root carries the primary signer `public_key`
> and KEL hashes (`prev_public_key_hash`, `public_key_hash`,
> `prerotated_key_hash`, `twice_prerotated_key_hash`). The optional confirming
> half uses `confirming_*` fields (including `confirming_public_key` and
> `confirming_signature`), which are serialized as empty strings for
> single-step events. `pq_public_key` and the `|pq:<key>|` hash suffix were
> removed; PQ keys are carried in `public_key` (or branch relationship
> `public_key`) and ML-DSA verification is selected when the key is 1952 bytes.
> Sections below describe the earlier rotation-array design.

`feat/quadruple-implementation`. This document retains the design rationale and
is updated for the canonical rotation-only schema.

## 1. Problem

Every KEL advance currently costs **two transactions**, broadcast and mined as a
pair (`yadacoin/core/transactionutils.py:352` `_send_with_kel`):

| | signer | public_key_hash | prerotated | twice_prerotated | prev | counter | outputs |
|---|---|---|---|---|---|---|---|
| Unconfirmed `U` | Kn+1 | Kn+1 | Kn+2 | Kn+3 | tip | tip+1 | spend + change→Kn+2 |
| Confirming `C` | Kn+2 | Kn+2 | Kn+3 | Kn+4 | Kn+1 | tip+2 | single 0-value→Kn+3 |

Both halves must be mined together or the chain rejects the step
(`Block.select_kel_chains_for_block`, `yadacoin/core/block.py:872`;
`KELChainDiscard` at `yadacoin/core/block.py:1056`). Consequences of the split
format:

- Double the block space, double the `miner_transactions` entries, double the
  signature checks for one logical key event.
- Half-pairs can sit in the mempool and poison block templates; several mempool
  cleaners exist only to undo that (`transactionutils.py:781` `clean_mempool`,
  `transaction.py:2220` `purge_kel_slot_siblings`, `keyeventlog.py:446` `get_latest_onchain_tip_for_txn`).
- Two independent broadcast windows: an adversary observing `U` knows Kn+1 is
  spent and has a full confirmation window before `C` lands.
- Miners must keep pair ordering (`keyrotation.py:2694` coinbase +
  `coinbase_confirming`, `miningpoolpayout.py:472` payout pairs), which is a
  recurring source of rejected share bugs.

**Goal:** one transaction containing two (eventually *N*, capped) rotation
elements. After activation the two-transaction format is rejected.

## 2. Design

### 2.1 Shape

Version 8 keeps the KEL hash fields **only inside `rotations[]` elements**; the
transaction root is the signing envelope (v7 keeps its original top-level KEL
scalars unchanged):

```json
{
  "version": 8,
  "public_key": "<Kn+1 pub>",
  "pq_public_key": "<Kn+1 pub>",
  "id": "<sig by Kn+1 over hash>",
  "fee": 0,
  "masternode_fee": 0,
  "inputs": [...],
  "outputs": [ {"to": "<Kn+2>", "value": <change>}, {"to": "<recipient>", "value": <v>} ],
  "counter": 2,
  "inception_public_key_hash": "<root>",
  "rotations": [
    { "prev_public_key_hash": "<tip pkh>",
      "public_key_hash": "<Kn+1>", "prerotated_key_hash": "<Kn+2>", "twice_prerotated_key_hash": "<Kn+3>" },
    { "prev_public_key_hash": "<Kn+1>",
      "public_key_hash": "<Kn+2>", "prerotated_key_hash": "<Kn+3>", "twice_prerotated_key_hash": "<Kn+4>",
      "public_key": "<Kn+2 pub>", "signature": "<sig by Kn+2 over hash>" }
  ]
}
```

A single-element `rotations` array is canonical for standalone one-step v8 KEL
events (hardware-wallet PQ inception, off-chain password branch step). **No
newly produced v8 transaction may carry empty precommitment fields:**
`public_key_hash`, `prerotated_key_hash`, and `twice_prerotated_key_hash` are
always non-empty, and value-bearing transactions (coinbase and pool payouts)
are fused two-element events with populated `confirming_*` fields.
`Transaction.from_dict()` accepts the transitional legacy root-field form,
fills missing per-element `prev_public_key_hash` links, derives the internal
scalar mirrors from `rotations[0]`, and rejects a root/rotation mismatch.
`Transaction.to_dict()` always emits canonical flat v8 (no `rotations` key).

> Naming trap: `Transaction.transaction_signature` is serialized as `"id"` by
> `to_dict` (`transaction.py:2905`, flagged in-place as error-prone). The element
> field is literally `"signature"`. Keep the two straight when adding indexes or
> P2P projections.

Invariant rules (implemented in `yadacoin/core/dualrotation.py`, enforced in
`Transaction._verify_multi_rotation`, `yadacoin/core/transaction.py:2043`):

1. `version == CHAIN.MULTI_ROTATION_TXN_VERSION` (8) transactions always carry
   non-empty flat precommitments derived from the signer PQ chain; coinbase and
   value-bearing pool payouts are fused two-rotation events, and single-step
   events leave only the optional `confirming_*` half blank. Blank v8
   precommitment fields are rejected consensus-wide from
   `CHAIN.KEL_V8_PRECOMMITMENT_REQUIRED_FORK` (627330).
2. `1 ≤ len(rotations) ≤ CHAIN.MAX_ROTATIONS_PER_TXN` (currently 2). Two
   elements represent a fused unconfirmed+confirming advance; one element is a
   standalone one-step event.
3. Every element carries `prev_public_key_hash`; element 0 links to the KEL tip
   (empty for inception), and element *i* > 0's `prev_public_key_hash` equals
   element *i−1*'s `public_key_hash`. Internal root mirrors are derived from
   element 0 so legacy KEL walkers keep working.
4. Hash links between consecutive elements:
   `e[i].prerotated_key_hash == e[i+1].public_key_hash`,
   `e[i].twice_prerotated_key_hash == e[i+1].prerotated_key_hash`, and
   `e[i].public_key_hash == e[i+1].prev_public_key_hash`.
5. No repeated `public_key_hash`; no element may commit its own hash twice
   (`pre == pkh`), mirroring `reject_malformed_kel_mempool_entry`
   (`transaction.py:2137`).
6. Element 0 must **not** carry `public_key`/`signature` — it is the transaction
   signer.
7. Elements ≥ 1 must carry **both** `public_key` and `signature`, and
   `public_key_hash == P2PKH(public_key)`.
8. Element signatures sign the **transaction hash**, exactly like
   `transaction_signature`; they are *not* part of the hash preimage (that would
   be circular). `KELRotationElement.to_string(include_signature=False)`.

### 2.2 Why elements ≥ 1 must be signed (non-negotiable)

A transaction has one signer. If the fused transaction were signed only by
Kn+1, a stolen Kn+1 key could advance the KEL **two steps** and discard Kn+2 —
strictly worse than today, where `U` alone cannot advance the tip without `C`.
The confirming element's own signature is what preserves the pre-rotation
guarantee: compromising Kn never yields control of Kn+1.

### 2.3 Outputs

The fused transaction keeps **only** the unconfirmed half's outputs (change to
Kn+2 plus payments). The legacy confirming half's mandatory single 0-value
output to Kn+3 is **dropped**: Kn+3 is already committed by
`e[0].twice_prerotated_key_hash` and `e[1].prerotated_key_hash`, so the extra
output is pure block-space tax. This is a deliberate, documented relaxation of
`KeyEvent.verify_confirming` (`keyeventlog.py:977`) for the v8 path only —
reached via expansion (§2.5), which must therefore not re-enforce the
single-output rule on synthesized halves.

### 2.4 Hash preimage

`Transaction.generate_hash` (`transaction.py:1229`) v8 branch = the v7 preimage
using the scalar mirrors derived from `rotations[0]`, **plus**
`rotations_to_string(self.rotations)` appended after `prev_public_key_hash` for
multi-element rotations. A single-element rotation omits that duplicate
fragment because its fields are already covered by the mirrored scalars, which
also preserves legacy root-only single-step hashes. Existing fused v8 hash
vectors therefore stay unchanged, and `str(self.version)` is already in the
preimage, which means:

> A pre-fork node hashes a v8 transaction through the legacy `else` branch
> (`transaction.py:1446`+) and gets a different hash, so the signature check
> fails closed. Accidental early adoption is rejected, not accepted.

**Related hazard to fix during implementation:** unknown transaction versions
fall through to the v1 preimage rather than being rejected. Once v8 is defined,
`generate_hash` should `raise InvalidTransactionException` for
`version > CHAIN.MULTI_ROTATION_TXN_VERSION`. That is itself a consensus change
and must sit behind the same fork height so it cannot orphan pre-fork blocks.
Deliberately not done in this scaffold (it changes legacy behaviour).

### 2.5 Verification strategy: expand, don't reimplement

`Transaction.expand_multi_rotation_events` (`transaction.py:1597`) splits a v8
transaction into legacy-shaped v7 halves — element 0 keeps inputs/outputs/fee,
later halves become key reveals (`inputs=[]`, `outputs=[]`,
`relationship=""`, `counter = tip + 1 + i`, `prev = e[i-1].public_key_hash`).
`keyeventlog.iter_key_event_txns` (`keyeventlog.py:306`) returns those halves for
a fused transaction and `[txn]` otherwise, so the existing
`verify_base_and_unconfirmed` / `verify_unconfirmed_and_confirming` /
`verify_base_and_confirming` hash-link rules (`keyeventlog.py:2283`, `:2309`, `:2335`) validate the fused step with zero duplicated logic.

The fused transaction remains **one** transaction on chain; expansion is a
verification and indexing view, not a storage shape.

## 3. Fork plan

Two heights, two constants. Activation first, legacy rejection later:

- **Phase A (activation, height `CHAIN.KEL_MULTI_ROTATION_FORK`)** — v8 accepted.
  Legacy pairs still accepted. Node starts *producing* v8 (wallet flag / config
  `kel_multi_rotation`).
- **Phase B (legacy rejection, same height + buffer, e.g. +144 blocks)** —
  v8 required for rotations; standalone `U`/`C` rotation pairs rejected in
  `Block._verify` and at mempool admission.

Rolling the rejection into the same height is unsafe: a v8 transaction
broadcast before Phase B would still be valid, but a node that upgraded late
would reject in-flight legacy pairs and stall the operator's own spends. Keep
the buffer, and gate Phase B on a **second** constant
(`CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK`) rather than reusing one height.

Pre-fork behaviour is untouched: `_verify_multi_rotation` raises for any v8
transaction below the fork height, in both mempool and block paths.

## 4. What is already in the scaffold

| Piece | Location |
|---|---|
| `KELRotationElement`, `validate_rotations`, `rotations_to_string` | `yadacoin/core/dualrotation.py` |
| CHAIN constants `KEL_MULTI_ROTATION_FORK` (630000 placeholder), `KEL_ROTATION_PAIR_REMOVAL_FORK` (630144 placeholder), `MULTI_ROTATION_TXN_VERSION` (8), `MAX_ROTATIONS_PER_TXN` (4), `multi_rotation_fork_active()`, `rotation_pair_removal_active()` | `yadacoin/core/chain.py:159-190` |
| `rotations` in `__init__` / `to_dict` / `from_dict` | `transaction.py:157`, `:2938`, `:646` |
| v8 preimage branch | `transaction.py:1263` |
| `is_multi_rotation` (1505), `kel_rotation_slots` (1511), `validate_rotations_structure` (1528), `verify_rotation_signatures` (1551), `_verify_detached_signature` (1575), `expand_multi_rotation_events` (1597) | `transaction.py:1505-1640` |
| Multi-slot mempool/batch collision checks | `transaction.py:2080` (`kel_slot_matches`), `:2095` (`is_kel_slot_taken`) |
| Fork gate + structure + element signature enforcement | `transaction.py:2043` `_verify_multi_rotation`, called from `verify` at `:797`; `check_multi_rotation` kwarg at `:775` |
| `iter_key_event_txns` expansion helper (not yet wired) | `keyeventlog.py:306` |
| `TU.build_multi_rotation_txn` builder (not yet wired) | `transactionutils.py:634` |
| Tests: serialization, links, cap, slot collisions, preimage, expansion, builder round-trip, fork boundary | `tests/unittests/core/test_dualrotation.py` (40 tests) |

Legacy paths are deliberately unmodified, so the existing suite must stay green
unedited. Verify with the project runner:
`./run-tests.sh` (enforces 100% coverage on `yadacoin.core`).

## 5. Remaining implementation work

Ordered; each phase is independently reviewable.

### P1 — Verification wiring (no behaviour change pre-fork)
1. `Transaction.verify`: thread `check_multi_rotation` (already added at
   `transaction.py:775`) — compute it at **all 15 call sites** listed in §6.
   `Transaction._verify_multi_rotation` currently runs from `verify` without the
   flag (it needs no DB access); the flag is what will gate the *Phase B*
   legacy-pair rejection, so it must reach `Block._verify` too.
2. `keyeventlog.KeyEvent.verify` / `KeyEventLog.init_async`
   (`keyeventlog.py:1001`, `:1603`): iterate `iter_key_event_txns(txn)` so a
   fused transaction contributes two key-event entries; `verify_confirming`
   must skip the single-output rule for synthesized halves (they carry no
   outputs by construction — pass a flag or make the check
   `if not synthesized`).
3. `verify_kel_step` (`keyeventlog.py:406`): accept an expanded list so block
   root-walks validate fused steps.
4. Parent lookup: `get_onchain_parent` / `get_mempool_parent`
   (`keyeventlog.py:1177`, `:1269`) resolve the tip by `prerotated_key_hash` /
   `twice_prerotated_key_hash`; the *second* element's parent is the first
   element of the **same** transaction, so lookups must consult
   `transactions.rotations.*` or be satisfied from the expansion in-process.

### P2 — Storage and indexing
1. `key_event_log` writes currently project scalar fields only
   (`tcpsocket/node.py:559`, `:2873`, `:2892`, `:3956`;
   on-chain writes: `keyrotation.py:831`, `KeyEventLog.init_async`
   `keyeventlog.py:1603`). For a fused transaction, write one entry per element
   (`id` = transaction id, `element_index` = i) so tip lookups, `counter`
   walks and `get_latest` (`keyeventlog.py:2808`) see the real tip = last
   element, not element 0. **This is the highest-risk change**: every consumer
   of `key_event_log` assumes one entry per transaction.
2. Indexes (`yadacoin/core/mongo.py`): the four legacy root KEL indexes are
   replaced by one wildcard index per collection (`__txn_kel_wildcard` on
   blocks, `__kel_wildcard` on `miner_transactions`) whose wildcardProjection
   covers both legacy root fields and the canonical `rotations.*` fields.
   This keeps the blocks collection under MongoDB's 64-index cap while giving
   canonical v8 and legacy v7 queries index coverage.
3. `Transaction.ensure_kel_slot_index` (`transaction.py:2244`) — the partial
   unique index on `(prev_public_key_hash, public_key_hash)` must also cover
   per-element slots (`transactions.rotations`), or a fused transaction can
   double-book a slot against a pending legacy entry.
4. `Block.tag_kel_chain_entries` (`block.py:585`) — stamp
   `inception_public_key_hash`/`counter` across all elements.
5. `mempool_doc` / `upsert_mempool` (`transaction.py:2197`, `:2213`) carry
   `rotations` (already via `to_dict`); confirm Mongo round-trips the array.

### P3 — Block production and selection
1. `Block.select_kel_chains_for_block` (`block.py:872`) — treat a fused
   transaction as occupying *both* slots of a step; today it drops orphans and
   unpaired halves.
2. `Block.validate_transactions` (`block.py:1257`) — pass
   `check_multi_rotation`, and reject legacy pairs after Phase B.
3. Coinbase re-anchor and pool payout v8 collapse — **done**:
   every v8 coinbase and pool payout carries non-empty flat precommitments and
   is a fused two-rotation event on the node's deterministic ML-DSA miner chain
   (`pqcrypto.pq_chain_keypair_at` / `pq_chain_precommitment_addresses`). The
   coinbase pays its precommitted next-key address; each settlement batch
   builds a chained fused payout (miner shares plus change back to its
   prerotated key), bumps/re-signs both rotations for settlement fees, and runs
   from both template paths (`Block.generate` legacy and `tree_rules`).
   `Block.copy()` preserves `pool_settlement_meta` for
   `record_template_settlement`.
   **Coupled-surface inventory for any future major update:** keep the whole
   payout path in the checklist — coinbase reward detection
   (`is_pool_won_coinbase`, `pool_reward_value`), unpaid-win discovery and
   spent detection (`collect_settlement_batches`,
   `get_same_kel_spent_coinbase_ids`), payout builder and fee bump/re-sign,
   settlement metadata propagation, pool job/share protocol
   (`tcpsocket/pool.py`, `miningpool.py`), accounting plugins
   (`plugins/yadacoinpool_plugin`), explorer pool views, and readers of legacy
   KEL tags (`prerotated_key_hash`, `inception_public_key_hash`). A template
   format change that skips this inventory verifies cleanly while miners go
   unpaid.
4. Branch announcements build their own U/C pair
   (`keyrotation.py:1452-1510`, `confirming_txn` at `:1477`) — a fused branch announcement needs the
   `BranchAnnouncement` payload bound to element 0 while element 1 stays a
   bare reveal (mirrors `verify_branch_announcement_payload`,
   `keyeventlog.py:923`).

### P4 — Broadcast, P2P, resync
1. `send_mempool` / `_accept_txn_package` / ratchet auth
   (`tcpsocket/node.py:1314`, `:1644`, `:2010`, `:2698`, `:3891`;
   handlers `_accept_txn_package` `:1263`, `process_transaction_queue_item` `:1595`, `send_mempool` `:1964`, `_process_ratchet_auth` `:2588`, `_ingest_branch_sync_entries` `:3856`) — no field
   changes needed (`txn.to_dict()` carries `rotations`), but
   `_get_kel_anchor_chain` (`node.py:295` `_get_kel_anchor_chain`) tip negotiation and the peer KEL
   cache (`node.py:553`) must reflect multi-element advance or peers will
   request/resend the wrong ranges.
2. `websocket/base.py:323`, `:408` — route/newtxn admission.
3. Bump `protocol_version` (`config.py:114`) and `MIN_VERSION` for Phase B: a
   node that cannot validate v8 must not be allowed to sync past the fork
   (`tcpsocket/node.py:2458` `ensure_protocol_version`).
4. `VERSION` major bump (validation rules changed — see the rule comment in
   `VERSION`).

### P5 — Wallet/operator surface
1. `TU._send_with_kel` (`transactionutils.py:352`) gains a v8 sibling
   (`build_multi_rotation_txn`, `transactionutils.py:634`, already scaffolded)
   selected by a config flag pre-Phase B and forced after.
2. `keyrotation.py:746` `advance_auth_ratchet` stays single-step off-chain
   (no fork needed there) but the anchor bookkeeping
   (`kel_anchor_*`, `transactionutils.py:621-625`) must advance **two** steps
   after a fused broadcast or the next spend mis-derives Kn+1.
3. Explorer/graph: `graphutils.py:1287-1296` renders one key event per
   transaction; add element rendering. `node_dashboard`/`static` may show
   v8 rotations as a single step.

### P6 — Hardening
1. `generate_hash` unknown-version rejection (§2.4), behind the fork.
2. Anti-DoS: cap on `len(rotations)` is consensus (`MAX_ROTATIONS_PER_TXN`);
   verify cost per transaction scales linearly, so block tx-count limits
   (`block.py:1676`) need a rotation-aware weighting if the cap is ever raised.
3. Fee market: **resolved** — a fused transaction pays one fee and occupies
   one slot regardless of rotation count. `MAX_ROTATIONS_PER_TXN = 4` bounds
   the verification cost; revisit only if the cap is raised.
4. Malleability check: element signatures are over the hash, and the hash
   covers element `public_key` but not `signature`, so a third party cannot
   substitute another element signature without changing the hash. Add an
   explicit test.

## 6. `Transaction.verify` call sites needing `check_multi_rotation`

`core/blockchain.py:265`, `core/blockchain.py:466`, `core/block.py:1337`,
`core/transactionutils.py:330`, `core/transactionutils.py:603`, `core/transactionutils.py:611`,
`core/keyrotation.py:2835`, `tcpsocket/node.py:639`, `tcpsocket/node.py:1314`,
`tcpsocket/node.py:1644`, `tcpsocket/node.py:2010`, `tcpsocket/node.py:2698`,
`tcpsocket/node.py:3891`, `websocket/base.py:323`, `websocket/base.py:408`, plus `graphutils.py:1287-1296` (currently calls
`verify()` with every check off — decide whether that stays permissive).

## 7. Open decisions

1. **Activation buffer** — **resolved**: there is no buffer. v8 activation,
   pair removal and v7 disable share one height.
2. **`MAX_ROTATIONS_PER_TXN`** — currently 4. Higher caps need the fee/slot
   weighting in P6.3 first.
3. **Fused fees** — **resolved**: one fee and one slot per transaction,
   regardless of rotation count.
4. **Coinbase under v8** — **resolved**: coinbase is a single v8 transaction
   at launch. Remove the confirming-template/re-anchor path (`template_kel`)
   as part of the v8 producer migration.
5. **secp256r1 `RotationAnnouncement`** — should each element optionally carry
   its own P-256 announcement, or stay on element 0 only? Currently untouched.
6. **`counter`** — not covered by any signature today (no preimage, no
   enforcement). Expansion assigns `tip+1+i`; if v8 relies on element ordering
   for validation, consider adding the rotation count to the preimage (it
   already is, transitively, via `rotations_to_string`).

## 8. Test plan

Scaffold already covers: array serialization round-trip, canonical preimage
(labelled fields, signature excluded), link/cap/reveal validation, slot
collision on element 1, v8 vs v7 hash divergence, expansion shape parity with
the legacy pair, builder signature verification, fork boundary
(`test_dualrotation.py`, 40 tests).

Must add:
- Block-level: a v8 transaction accepted at/after
  `CHAIN.KEL_MULTI_ROTATION_FORK ± 1` and rejected below; legacy pair rejected
  at/after `CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK ± 1`.
- `KeyEventLog.init_async` producing two key_event_log entries for one
  transaction id, correct `counter`s, and tip = last element.
- Spend-from-fused-tip round trip (the index gap in P2.2 — a regression here
  silently locks funds).
- UTXO set: 0-value link outputs to Kn+3/Kn+4 still resolvable after fusion.
- Mining: `select_kel_chains_for_block` prefers fused, drops mis-linked fused;
  coinbase/pool payout behaviour while both formats coexist; v8 payout
  round-trip (`Block.generate` -> `Blockchain.test_block`) at both legacy and
  tree-spending template heights, including catch-up batches and
  `share_payout` accounting.
- P2P: peer with v8 tip + peer without it (protocol version mismatch path);
  KEL resync range negotiation after a multi-element advance.
- `run-tests.sh` must stay green at 100% coverage on `yadacoin.core`, so every
  new branch in `dualrotation.py` / `transaction.py` needs a test — including
  the `_verify_detached_signature` fallback tiers.

## 9. Risk register

| Risk | Mitigation |
|---|---|
| `key_event_log` assumes one entry per transaction everywhere; multi-entry writing may break tip lookups | Ship P1 behind the fork, dual-read (scalar + element) before P2 writes anything |
| Missing array indexes → funds locked at a fused tip | P2.2 lands **before** P5.1 lets a wallet produce v8; add the P8 spend round-trip test |
| Pool/miner payout paths silently skip settlement or leave empty precommitments when coinbase/tx format changes | P3.3 implemented (fused precommitted v8 payouts); keep pool payout in the major-update inventory, assert payout txn ids + settled indexes + non-empty precommitments in activation rehearsal, and keep pool protocol/plugins in lockstep |
| Branch announcements embed payloads in element 0 semantics | P3.4, plus `verify_branch_announcement_payload` collision rules against *all* element hashes, not just scalars |
| Old nodes accept v8 as a legacy-version transaction | Preimage divergence makes the signature fail closed (§2.4); still bump `MIN_VERSION`/`protocol_version` at Phase B |
| Fee displacement: v8 cheaper per key event than pairs | P6.3 |
| Coverage gate blocks the PR | new module is fully covered by scaffold tests; add tests with each new branch |

## 10. Scaffold compatibility notes

- `Transaction` instances are sometimes built **without** `__init__`
  (`Transaction.__new__` in tests, the block proxy at `block.py:1266`). The
  scaffold therefore defines a class-level default `rotations = ()`
  (`transaction.py:149`) and reads `getattr(self, "version", None)` inside the
  v8 gate. Any new code touching `rotations` must not assume the attribute was
  assigned per-instance — otherwise legacy KEL code paths crash on `AttributeError`.
- `verify_rotation_signatures` reuses `_verify_detached_signature`, which mirrors
  the two coincurve/ecdsa tiers of `Transaction.verify_signature`
  (`transaction.py:714`) but **not** the third `VerifyMessage` tier: element
  signatures are produced by `NodeKeyRotationManager._sign`
  (`keyrotation.py:3171`), which is raw DER-over-hash, never a Bitcoin message.
- `TU.build_multi_rotation_txn` (`transactionutils.py:634`) derives nothing; the
  caller passes the already-derived key chain (Kn+1..Kn+4 from
  `derive_secure_path`, `keyrotation.py:195`). Key derivation stays with the
  existing `_send_with_kel` logic so both formats share one derivation path.

## 11. Sequencing for handoff

Dependencies (→ = must land before):

```
P1 (verify wiring)  →  P3 (block production)  →  P5 (wallet produces v8)
P2 (storage/index)  →  P5
P1 + P2 + P3        →  P4 (P2P/version bumps)  →  P6 (hardening)
```

Parallelizable: P2 and P3 are independent once P1 lands. P6.1 (unknown-version
rejection) is independent of everything but must land in the **same** release as
Phase B, not before.

Definition of done per phase:

- **P1** — a v8 transaction verifies through `KeyEvent`/`KeyEventLog` using the
  existing hash-link rules; a deliberately mis-linked v8 is rejected; pre-fork
  v8 is rejected in both mempool and block paths; legacy tests pass unedited.
- **P2** — a v8 transaction mined on regtest yields two `key_event_log` entries
  with the same transaction id, `counter` tip+1/tip+2, and `get_latest` returns
  the **second** element; a UTXO paid to Kn+3 or Kn+4 is found and spendable.
- **P3** — blocks containing fused transactions are produced by this node and
  accepted by a second node; pool shares, v8 pool payouts, and coinbase
  re-anchor still work while both formats are valid (verified by
  `tests/unittests/core/test_miningpoolpayout.py` v8 builders and
  `Block.generate` + `Blockchain.test_block` round trips at 627xxx/628xxx).
- **P4** — two nodes at different versions sync a chain containing v8; resync
  after a multi-element advance converges on the same tip.
- **P5** — operator config selects the format; anchor bookkeeping advances two
  steps; explorer shows one transaction with N elements.
- **P6** — Phase B rejects a valid legacy pair at/after
  `CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK`; `MIN_VERSION`/`protocol_version`
  bumped; unknown txn versions rejected.

Verification status of the scaffold as committed here:

- `tests/unittests/core/test_dualrotation.py` — 40 tests pass.
- `test_transaction.py`, `test_transaction_extended.py`,
  `test_kel_slot_uniqueness.py`, `test_chain.py`,
  `test_rotationannouncement.py` together with the new file: **469 passed**,
  existing tests unedited (429 pre-existing + 40 new).
- Full `tests/unittests` suite and the `./run-tests.sh` 100% coverage gate on
  `yadacoin.core` — **not yet run**; P1 must be accompanied by tests for every
  new branch or the coverage gate fails the build.
- Nothing is wired into consensus yet: no v8 transaction can be produced by a
  running node, and `_verify_multi_rotation` only fires for transactions that
  already carry a `rotations` array.
