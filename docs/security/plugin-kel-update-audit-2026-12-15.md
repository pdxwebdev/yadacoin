# Plugin KEL / PQ Update Audit

Date: 2026-12-15
Core branch: `feat/quadruple-implementation`

v7 secp transactions remain valid, so these plugins still work for legacy users.
They are blockers for a PQ/v8 product path and, for the pool/explorer, for
correctly displaying or accounting for v8 blocks.

## Must build PQ/v8 KEL paths

### 1. `plugins/keyrotation/handlers.py` — High (pending)

Builds v7 KEL transaction pairs and probes:

- inception: `version=7` at 875-897
- unconfirmed + confirming pair: 499-582
- probe transactions: 1118-1136
- server-side rotation: 1271-1286

All use `NodeKeyRotationManager._sign` and P2PKH addresses. This plugin cannot
create a PQ KEL or a v8 rotation. Needs a v8 builder using ML-DSA keys,
`yada1` precommitments, per-element rotation signatures, and the fused/two-step
rules.

### 2. `plugins/fileannouncement/service.py` — High (pending)

Builds and repairs KEL pairs for file announcements:

- `_synthesize_confirming`: `version=7` at 370-389
- unconfirmed + confirming pair: 535-578
- `_sign_kel_txn`: 523

Needs the same v8/PQ pair support. Its `_find_confirming_for` and
`_walk_to_address` also assume P2PKH addresses and secp derivation.

### 3. `plugins/passwordrotation/handlers.py` — High (done: PQ verification + body-aware v8 client)

The off-chain password ratchet verifies secp signatures only:

- `_verify_txn_sig`: 171-185 (`coincurve.verify_signature`)
- `_addr_from_pub`: 188-190 (`P2PKHBitcoinAddress`)
- off-chain ratchet validation: 194-310

This does not construct on-chain pairs, but it will reject PQ-signed ratchet
steps and PQ addresses. Needs ML-DSA verification and `yada1` address handling
if the password wallet moves to PQ.

### 4. `plugins/nodeapi/node_announce.py` — High (pending)

Node announcement/collateral transactions are hard-coded v7:

- `Transaction(... version=7)` at 284-298
- signing via `kel_manager.generate_signature` at 312-322

PQ node identities must emit v8 node announcements and collateral spends.
Currently the v8 P2P identity and the v7 announcement identity are split.

### 5. `plugins/yadacoinpool_plugin/handlers.py` — High for pool accounting (done: PQ identity + v8 coinbase matching)

Pool reward detection reads v7 coinbase fields:

- `prerotated_key_hash` matching at 604-611
- `pool_address` is derived from the secp config address

A v8 coinbase has no `prerotated_key_hash` and pays a `yada1` address, so pool
reward and payout accounting will show zero/partial rewards on v8 blocks.
Needs PQ coinbase matching via the block public key/`pq_public_key` and a PQ
pool address.

### 9. `plugins/yadacoinwallet/wallet_api.py` + Yada Scroller — High

The scroller purchase button calls `POST /send-transaction` in
`plugins/fileannouncement/demos/yadascrollerdemo/app.js:2250`. That route is
implemented by `SendTransactionView` in
`plugins/yadacoinwallet/wallet_api.py:79-137`, which calls `TU.send` /
`TU.send_batched`.

`TU.send` with an active KEL goes through `_send_with_kel`, which constructs
v7 unconfirmed/confirming pairs in
`yadacoin/core/transactionutils.py:562-597` and signs with
`NodeKeyRotationManager._sign` (optional hybrid). It is not a v8/PQ spend path.
Legacy secp purchases remain valid indefinitely, but a PQ wallet cannot use the
scroller until `TU.send` gains a v8 branch and the wallet route handles
an ML-DSA transaction signature, PQ change outputs, and `yada1` recipients.

## Read-only consumers that need PQ address support

### 6. `plugins/explorerapi/explorer.py` — Medium (done: yada1 resolution)

`_address_for_public_key` at 232-239 is P2PKH-only. PQ addresses and public keys
will not resolve in explorer views/balances.

### 7. `plugins/graphapi/graph.py` — Low (done: endpoint tests, upstream fallback)

The `/transaction` route is version-agnostic and now passes live PQ and
multi-rotation endpoint tests. Relationship/address rendering elsewhere may
still assume secp, and the plugin copy used by the lab has a local
`operator`-import fallback. Upstream that fallback and audit `yada1` display.

### 8. `plugins/kel/keyeventlog.py` — Low

Read-only KEL status uses `Transaction(public_key=...)`; core lookup now handles
1952-byte PQ keys, but there is no explicit `yada1` test for this plugin.

## Not affected

- `plugins/explorerapi` and `plugins/yadacoinpool_plugin` only read KEL data;
  their gap is display/accounting, not transaction construction.
- `plugins/integrationlab`, `plugins/regnetlab`, `plugins/nodeapi` mine-block
  handler are lab/deployment code; nodeapi fixes still need upstreaming.
- No other plugin constructs `Transaction(...)` or hard-codes `version=7` in the
  current checkout.

## Suggested order

1. Upstream the ignored `nodeapi` and `graphapi` plugin fixes.
2. Add v8/PQ builders to `keyrotation` and `fileannouncement`.
3. Update `passwordrotation` verification and `node_announce`.
4. Fix pool coinbase accounting and explorer address rendering.
5. Add plugin-level PQ tests, especially `yada1` and fused rotations.
