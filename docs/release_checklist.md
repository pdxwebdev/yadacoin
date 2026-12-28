# Quadruple Release Checklist

Status as of the `feat/quadruple-implementation` branch.

## Code gates

- [x] `VERSION` is `14.1.0`; `MIN_VERSION` remains `11.0.27` until activation.
- [x] All production activation heights are at or below `628000` (`SECRET_ANNOUNCEMENT_FORK`, `KEL_BRANCH_DEVICE_FORK`, `KEL_ROTATION_PAIR_REMOVAL_FORK`).
- [x] PQ-only v8: single ML-DSA transaction signatures (no per-input signatures), PQ KEL
  keys/rotations, `yada1` precommitments, PQ block signatures, v8 coinbase.
- [x] V8 precommitment fork at **627330**
  (`CHAIN.KEL_V8_PRECOMMITMENT_REQUIRED_FORK`): transaction and block
  verification reject v8 transactions with blank `public_key_hash`,
  `prerotated_key_hash`, or `twice_prerotated_key_hash` from that height.
- [x] Pool payout v8: every v8 coinbase/payout carries non-empty flat
  precommitments and fused two-rotation chain steps spending coinbase outputs
  to the pool's precommitted `yada1` keys; settlement runs in both legacy and
  `tree_rules` template paths, preserves `pool_settlement_meta` through
  `Block.copy()` for `share_payout` recording, and is covered by unit tests
  plus `Block.generate`/`Blockchain.test_block` round trips at 627xxx and
  628xxx.
- [x] v8 block headers commit to the ML-DSA block public key with a 33-byte
  domain-separated SHA-256 value, preserving the 282-byte rx/yada mining header
  and nonce offset 147 at and after `627000`.
- [x] v7 secp transactions remain valid and includable as non-coinbase.
- [x] Keymanager KMS surface (sign/verify/encrypt/decrypt/data-key/random/policy/token scopes, operator-editable context allowlist, no local disabled state), secretvault broker (Sia-only hybrid envelope, chain-authoritative blocks→mempool anchors, `secret_read` tokens, operator-only writes/admin), and `deviceprovision` plugin (TPM 2.0 / VPS-wrap / software binding, signed device-branch rotation validation and mempool broadcast).
- [x] Yada Password fetches chain height, switches to v8 site/inception transactions at activation, and derives parallel PQ branch keys while preserving the password-ratchet schema.
- [x] P2P sessions negotiate hybrid X25519 + ML-KEM-768 and legacy sessions are dropped at `ML_KEM_FORK`.
- [x] `/transaction` rejects PQ before activation and accepts PQ token and fused multi-rotation payloads after activation.
- [x] KEL one-way secp-to-PQ upgrade; PQ inception allowed.
- [x] Hardware wallet selector (`YadaCoin PQ`) and chunked ML-DSA private-key QR
  provisioning (`YADA-PQ1` H/M/D frames, firmware 1.7.0); host PQ benchmarks in
  `utils/bench_pq.py`.
- [x] Derived-child key rotation returns a fused v8 PQ successor after activation,
  with PQ continuation material and browser credential storage.
- [x] Node announcements advance the PQ KEL successor, sign with ML-DSA, and
  broadcast the transition package.
- [x] Operator/scroller node spends route to a fused v8 PQ KEL transaction at
  the activation fork and keep the legacy U/C path before it.
- [x] Tokens are permits-only with one-time nonces, expiry, ML-DSA owner proof,
  issuer/minter pause, recipient KEL inception, caps, and takedown exemption.
- [x] `yadacoin.core` unit coverage: **100.00%** (17,372 statements, 3,363 core tests).
- [x] Full unit suite: **3,755 passed**.
- [x] In-process integration scenarios: **24 passed**.
- [x] Browser client transition (Playwright): v7 password inception before the
  fork, node-reported activation height, then v8 `yada1` site registration;
  scroller node-pay route after the fork, born-v8 rotate, peer propagation,
  explorer fork-block rendering, node-announce funded 12.5 collateral and
  mined broadcast, mined PQ derived-child rotation, and lab UI browser run:
  **10 passed**.
- [x] Live regnet `h-1 / h / h+1` rehearsal: v7 coinbase at `h-1`, PQ block key
  and v8 coinbase at `h` and `h+1`: **1 passed**.
- [x] Four-node v8 regnet convergence soak over 30 blocks (TCP propagation).
- [x] Extended four-node soak: 80 blocks, converged at 624507 in 190.8s, PQ tip.
- [x] Four-node token activity: signed v8 token create mined and applied on all nodes.
- [x] Full-cluster fork transition regnet tests: **2 passed, 1 xfailed** (strict expected xfail).
- [ ] 24h soak with sustained token activity.
- [x] Live `h-1 / h / h+1` regnet rehearsal.
- [x] Live post-fork four-node handshake confirms every peer uses X25519+ML-KEM-768.
- [ ] Independent security audit.
- [ ] Public testnet activation rehearsal.

## Protocol-change inventory

Check every item on any major change (new transaction/coinbase format, fork,
header change, address type, or signature scheme). Update this inventory and
the matching checklists in `docs/quadruple_implementation_plan.md` §2.12 and
`docs/kel_dual_rotation_v8.md` P3.3 when the surface changes.

- [ ] Block header, hash preimage, block signature, and XMRig/stratum job
  compatibility (header length, nonce offset 147, blob `< 408` bytes).
- [ ] Coinbase construction, reward/address detection, fee bump and re-sign.
- [ ] Pool payout/settlement end to end: won-block recognition, unpaid-win
  discovery, spent-coinbase detection, payout transaction builder, template
  attach in every block-generation path, and settlement metadata propagation to
  `share_payout` / share cleanup.
- [ ] Pool job/share protocol and accounting surfaces: `tcpsocket/pool.py`,
  `miningpool.py`, `plugins/yadacoinpool_plugin`, explorer pool views, and any
  code reading `prerotated_key_hash` or `inception_public_key_hash`.
- [ ] Wallets, operator sends, announcements, tokens, and credentials that
  construct or parse transactions.
- [ ] Assert a real pool win at `h-1/h/h+1` carries payout txn ids and settled
  indexes; a verified template with no payout must fail the gate, not pass
  silently.

## Independent audit scope

- ML-DSA-65 key derivation, address domain separation, and seed handling.
- v8 transaction preimage and single ML-DSA transaction signature over all inputs.
- KEL v8 fused rotation expansion, hash links, element signatures, and one-way
  secp-to-PQ transition.
- v8 coinbase construction, block signing, and coinbase matching.
- Pool payout v8: coinbase reward detection, fused miner-chain payout ownership
  and precommitments, value conservation, fee bump/re-sign, spent detection,
  catch-up batches, and `share_payout` record integrity.
- Token permit domain, nonce monotonicity, expiry, caps, and reorg state.
- Verifier claim/revocation carriers and trust-anchor pinning.
- DoS review: batch/size limits, ML-DSA verification cost, mempool admission.
- Mining header/XMRig compatibility: 282-byte v5 header, nonce offset 147,
  blob under `kMaxBlobSize` (408), pool job generation, and share/hash
  round-trip at the fork boundary.

## Regnet soak acceptance

Command:

```bash
YADA_REGNET=1 pytest tests/integration/regnet -q
```

Full-cluster variant requires `YADA_REGNET_FULL=1`. Soak passes when:

- All nodes converge to the same tip after each mined block.
- v8 blocks propagate over TCP to every peer.
- Token operations apply identically on every node and reverse cleanly on reorg.
- No node logs invalid-signature, KEL-transition, or token-state errors.
- Monitored memory remains below the MongoDB 3 GB cgroup cap.

## Activation rehearsal

- Run four nodes at `h-1` with the release build.
- Confirm v7 transactions and a v7 coinbase are accepted at `h-1`.
- Mine across `h`: exactly one v8 coinbase, PQ block key, and v8 transactions.
- Confirm the first v7 post-activation transaction is accepted but cannot be a
  coinbase.
- Exercise a KEL upgrade, a token permit, and a reorg across `h`.
- Verify the pool job to an XMRig `rx/yada` miner has a 282-byte header, nonce
  offset 147 and blob under 408 bytes, and that a submitted share validates.
- Verify a pool win at `h-1`, `h` and `h+1` attaches a payout transaction
  paying miner shares and pool change, records `share_payout` rows with the
  payout txn ids, and settles any previously unpaid wins.
- Verify all nodes converge and restart cleanly.

## Deferred

- Device benchmarks (ESP32 keygen latency, stack and heap on physical hardware).
  Host baselines live in `utils/bench_pq.py`; the parity proof remains in
  `pq_poc`.
- Client PQ UI beyond the recovered passwordrotation signing library.

- [x] Start-up fail-fast for ML-DSA/ML-KEM readiness before the v8 fork.
