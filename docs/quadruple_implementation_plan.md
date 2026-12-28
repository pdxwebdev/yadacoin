# Quadruple Implementation: Custom Tokens + ML-DSA-65 + KEL v8 Multi-Rotation + Verifier Claims

Status: **combined scaffolds integrated, consensus wiring still gated off.**
Branch: `feat/quadruple-implementation` (worktree `/home/t/yadacoin-triple-implementation`,
based on `refs/heads/master` @ `c172634b`).
This document is the integration contract for the four feature lines below.
Where it conflicts with an individual design doc, this document wins for the
combined branch; the individual docs remain the detail references.

## 0. Latest design (supersedes hybrid and v7-disable sections below)

- **v8 is PQ-only**: ML-DSA-65 keys, addresses, KEL keys, rotation elements,
  transaction signatures, block signatures, coinbase and P2P identity. There
  is no hybrid envelope and no secp half in v8.
- **v7 remains accepted indefinitely**: secp addresses, KEL pairs and
  transactions stay valid; no forced migration and no pair-removal deadline.
- **Outputs may pay either address type**: a v7 transaction may pay a PQ
  address, and a v8 transaction may pay a v7 address. This is an ordinary
  payment output, not a conversion transaction. There is no conversion
  concept, conversion fee or conversion rule.
- **One signature per transaction; no per-input signatures.** A YadaCoin
  transaction is signed once by its signer, and that signer is authorized to
  spend every input in the transaction. v7 is secp-signed; v8 is ML-DSA-signed.
  There is no input witness, scriptSig, or per-input signature model.
- **v8 may spend v7 outputs.** Inputs are not typed by scheme; authorization
  comes from the transaction signer's KEL identity. A v8 transaction may spend
  v7/secp outputs, PQ outputs, or both, while paying either address type.
- **PQ addresses are Bech32m hashes of ML-DSA public keys**, prefixed with
  `yada1`. Untyped addresses are secp256k1/Bitcoin-style by default; the
  `yada1` prefix is the only PQ marker. The payload is a version byte plus a
  32-byte SHA-256 hash of the ML-DSA public key (domain-separated); the signer
  reveals its public key in the transaction's `public_key`, and the verifier
  hashes it and checks the transaction signature. Rotation addresses remain
  specific to their key; KEL precommitments store the same typed addresses.
- **Hardware wallet** mechanics are unchanged: same seed, rotation flow, data
  structures and QR schema. The interface adds only a wallet-type selector
  (Secp Wallet / PQ Wallet); everything after that is the same. The device
  provisions the expanded ML-DSA private key (4,032 bytes), **not the seed**;
  because it cannot fit one QR, the same payload is chunked across multiple QR
  frames. The JS wallet signs. Only the YadaCoin JS blockchain module changes;
  BSC/Base remain secp.
- **Authorization follows the transaction signer**, not the input or output
  address type. The KEL proves the signer owns the identity; the transaction
  signature authorizes all inputs.
- **PQ can be the KEL inception key**: a new KEL may start with an ML-DSA key
  and a PQ-signed inception. Existing KELs upgrade secp→PQ through a typed
  rotation; after a PQ address is committed, every later precommitment must be
  PQ, and secp precommitments/downgrades are rejected. No separate enrollment
  exemption is needed.
- **Superseded: per-input ML-DSA witnesses.** YadaCoin never signs inputs
  individually. All per-input witness language below is historical; v8 uses a
  single ML-DSA transaction signature.
- **Tokens and verifier claims are v8-only**; v7 users can still transfer
  legacy value and may receive or pay either address type like any other
  output.
- **Activation is 627000.** v8, PQ, tokens and claims go live there; v7
  remains accepted indefinitely. Block signatures are ML-DSA-only after the
  fork; v8 blocks may include v7 non-coinbase transactions. v7 coinbase
  transactions are rejected after the fork; only v8 coinbases are valid.
- **Typed prefixes** identify every address/precommitment type; the verifier
  dispatches on the prefix, not on position or key length.
- **`MAX_ROTATIONS_PER_TXN = 2`** at launch.
- **Version 14.0.0**; `MIN_VERSION` moves at activation because old nodes
  cannot validate v8 blocks, even though v7 transactions remain valid.

Detailed hybrid/v7-disable text below is historical and must be rewritten when
the PQ-only implementation starts.

## 1. Why these four belong together

All four features modify the same KEL/transaction spine:

| Feature | Source | Base | Carries changes in |
|---|---|---|---|
| Custom tokens | `feat/custom-tokens` | `7d98dbd7` | `chain.py`, `transaction.py`, new `tokenoperation.py` |
| Post-quantum hybrid | `feat/post-quantum-hybrid` | `130239c1` | 12 core files incl. `transaction.py`, `block.py`, `keyrotation.py`, `node.py`, new `pqcrypto.py` |
| KEL v8 multi-rotation | `feat/kel-dual-rotation` | `c172634b` | 10 core files incl. `transaction.py`, `keyeventlog.py`, `keyrotation.py`, new `dualrotation.py` |
| Verifier claims | `feat/verifier-onboarding` | `aa09d68e` | `claimannouncement.py`, `revocationannouncement.py`, `trustanchor.py`, `yadacoin/verifier/*`, plus `chain.py`, `transaction.py`, `mongo.py`, 3 lab scenarios |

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

- The transaction signature is hybrid (ML-DSA-65 + secp256k1) for version-8
  KEL transactions at/after `PQ_SIGNATURE_FORK`
  (`Transaction.verify_signature`, `requires_pq_signature`). Version 7 KEL
  transactions remain accepted with classical secp256k1 signatures; hybrid
  signatures on version 7 are rejected. Coinbase keeps its hybrid exception
  until a coinbase-format decision.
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

Unknown-version rejection is unconditional: `Transaction.verify` rejects any
version above `MULTI_ROTATION_TXN_VERSION` (8). v7 is valid only before the
activation fork; v8 is the only valid version at/after it.

### 2.5 Fork schedule constraints

Required ordering, with all live features at one coordinated activation height:

```
PQ_COMMITMENT_FORK = 627000
KEL_MULTI_ROTATION_FORK = 627000
TOKEN_OPERATIONS_FORK = 627000
PQ_SIGNATURE_FORK = 627000
KEL_ROTATION_PAIR_REMOVAL_FORK = dormant (v7 pairs remain)
```

- Everything goes live at 627000: v8, PQ, tokens and claims. v7 transactions
  remain accepted indefinitely; legacy pairs are not removed. Block signatures
  are ML-DSA-only after the fork; v8 blocks may include v7 non-coinbase
  transactions. Only v8 transactions may be coinbases after the fork.
- There is **no pre-fork PQ enrollment window**. New identities may use PQ for
  KEL inception; existing KELs upgrade through a typed secp→PQ rotation. No
  separate enrollment transaction or exemption is needed. Once a KEL commits a
  PQ address, every later entry is PQ.
- Activation is fixed at `627000`; `KEL_ROTATION_PAIR_REMOVAL_FORK` is dormant.
  `MAX_ROTATIONS_PER_TXN` moves to 2 at launch.
- Nothing in this branch activates any of these forks.
- Versions above 8 are rejected at every height. v7 remains accepted
  indefinitely; v8 activates at 627000. v7 coinbases are rejected after 627000.
- Version policy: this line is **14.0.0** because it changes block validation
  rules and adds consensus forks. `MIN_VERSION` stays at its current value
  until the activation release, then moves to 14.0.0; bumping it early would
  fence existing v7-compatible nodes.
- **Clean-break launch**: `KEL_MULTI_ROTATION_FORK` is also the v7-disable
  height. At/after it, only version 8 transactions are accepted; v7 and legacy
  rotation pairs are rejected. `KEL_ROTATION_PAIR_REMOVAL_FORK` collapses to
  the same height. There is no v7 buffer.

### 2.6 Clean-break v8 launch and client cutover

Decision: at `KEL_MULTI_ROTATION_FORK` the chain stops accepting version 7.
Version 8 is the only transaction version from that height:

- KEL steps carry the fused `rotations` array; standalone unconfirmed +
  confirming pairs are rejected at the same fork.
- Coinbase is a single version 8 transaction with no rotations.
- Pool payouts, wallet spends, identity/branch announcements and token ops
  all emit version 8.
- Unknown transaction versions are rejected.

There is no v7 fallback and no compatibility buffer. Every client must ship
version 8 before the fork; old clients are cut off by consensus, so the fork
height must follow a coordinated client release.

Known client implementations:

| Client | Source / artifact | State and required work |
|---|---|---|
| JS KEL wallet + Base/BSC bridge | `/home/t/yadakeyeventwallet` (repo `pdxwebdev/yadacoinwallet`); built bytes copied into `plugins/yadacoinwallet/web/assets/main-Dmyzboa0.js` | YadaCoin v7 builder in `src/blockchains/YadaCoin.js`, plus Base/BSC bridge support; scans the ESP32 QR payloads with `jsqr`. Add ML-DSA-65, v8 rotations/preimage, hybrid element signatures, PQ key storage, Web Worker signing, then rebuild and copy `dist/` |
| Hardware KEL wallet | `/home/t/yada-wallet` (repo `pdxwebdev/yada-wallet`), ESP32 firmware | Air-gapped YadaCoin/BSC/Base key derivation, rotation index and QR key display. It keeps both the legacy secp256k1 path and a new PQ path (ML-DSA keygen/addresses/precommitments); the JS wallet supports both. Currently no transaction broadcasting or on-device signing. |
| Clients workspace / Yada Password | `clients/` in the host repo (gitignored via `clients/*/`), which contains the password app and the distributable JavaScript library (`packages/core`) | Directory is **absent in this checkout**; obtain/sync it, update the shared transaction/crypto module, then rebuild `plugins/passwordrotation/static/mobile/js/main.js` |
| Yada Password plugin | `plugins/passwordrotation` (repo `pdxwebdev/passwordrotation`) | Ships only the built mobile bundle; source of record is the clients workspace / `packages/core` |

Shared upgrade checklist for every JavaScript client:

1. Add ML-DSA-65 (pure JS `@noble/post-quantum` or WASM) with the same 32-byte
   seed derivation as Python and the exact `YPQ1` hybrid envelope.
2. Build v8 transactions: `rotations`, the v8 preimage, and per-element
   hybrid signatures over the transaction hash.
3. Store the PQ commitment and private key in the existing secure storage and
   keep the seed/second-factor backup model.
4. Run signing in a Web Worker, feature-detect native WebCrypto ML-DSA, and
   keep a pure-JS/WASM fallback for iOS/Safari.
5. Prove compatibility with cross-language test vectors and a regnet run
   before rebuilding the committed browser artifacts.
6. Benchmark on target phones. Current desktop baseline for
   `@noble/post-quantum` 0.8.0 ML-DSA-65: keygen ~0.6 ms, sign ~1.1 ms (p95
   ~2.8 ms), verify ~0.4 ms; expect 3-10x slower on mobile. Acceptance target:
   sign p95 under ~50 ms on mid-range phones and a four-signature v8
   transaction under ~200 ms.

Rollout order: every producer (node wallet, pool, coinbase, announcements) and
every client ships v8 **and ML-DSA** before the single activation fork. The
mining header/miner protocol surface (§2.12) must remain XMRig-compatible or
ship with a coordinated miner update. There is no staged launch: v8, PQ
signatures, token ops and verifier claims activate together; a client that
cannot produce hybrid v8 transactions is cut off at the fork.

### 2.8 Verifier claims, credentials and revocations

The verifier branch (`feat/verifier-onboarding`, `80de7ec1`) adds the fourth
feature line:

- `ClaimAnnouncement` publishes a claim definition on-chain (claim id,
  version, description, fields, optional delegates). There is no nested
  signature; the carrier transaction, signed by the publisher's KEL key, is
  the authority.
- `CredentialAnnouncement` v2 references the claim transaction id and commits
  it into the relationship preimage; v1 keeps its historical shape and is
  sunset at `CREDENTIAL_CLAIMS_FORK`.
- `RevocationAnnouncement` withdraws exactly one trust grant by transaction
  id; revocation is final for that grant, and a later grant supersedes it.
- `TrustAnchor` resolves the pinned Center Identity root through its KEL and
  supports a signed anchor-rotation statement, so root key rotation does not
  require an app update.
- `yadacoin/verifier/{claim_registry,credential_verifier,presentation}.py`
  enforce the published claim registry, subject-field disclosure policy and
  presentation verification.

Activation: `CREDENTIAL_CLAIMS_FORK` collapses into the single `ACTIVATION`
height. Claim and revocation announcements are v8 transactions with hybrid
signatures at launch; v1 credentials are rejected at activation. Claim and
revocation validation must be wired into block and mempool verification, not
only transaction parsing.

Open verifier decisions:

- Trust-root pinning and rotation procedure (who signs the anchor rotation,
  how the pin is distributed).
- Whether the trust list anchor hash is stored on-chain or only pinned
  off-chain.
- Claim registry governance: who may publish claims, canonical ids/aliases,
  registry versioning and delegation policy (current code allows one hop).
- Revocation finality and replacement semantics, plus the verifier index
  source of truth.
- Credential v2 issuance/receipt migration and the exact v1 sunset behavior.
- Verifier HTTP/API/UI surfaces, issuer/trust-root tooling, and how wallets
  present credentials.
- Claim requirements for token operations and the trust list used for them.
- Subject-field disclosure policy and privacy review.

### 2.7 Hardware/JS QR interoperability

The JavaScript KEL wallet and the ESP32 hardware wallet are a pair: the device
derives and displays keys, and the browser wallet scans those QR codes to build
transactions. Today the YadaCoin payload is pipe-separated:

```
WIF_n|prerotated|twicePrerotated|prevPublicKeyHash|rotationIndex
```

BSC/Base bridge scans use a different six-field payload, and solo mode emits a
bare WIF or raw private key. A v8/PQ upgrade must ship both sides together.

Contract decisions:

- Version the QR payload while keeping the current format readable, so an old
  JS wallet rejects a new payload cleanly and a new wallet still accepts v1.
- The JS wallet needs private keys for every rotation element it signs, not
  just `WIF_n`. Add `WIF_{n+1..n+N-1}` to the payload (or a compact derivation
  seed plus the derivation rule); do not try to send a multi-KB ML-DSA private
  key in one QR (the firmware QR buffer is capped and version 13 is the ceiling).
- PQ signing needs either a 32-byte PQ seed that the JS wallet expands with the
  same HKDF as Python, or precomputed ML-DSA signatures from the device. Pick
  one and pin the hybrid envelope format across both repos.
- Define chunking/multi-QR behavior, chain id, rotation index, payload version
  and checksum; keep the current chain-mismatch errors.
- Accept v1 QR only before the v8 fork; v2 is required at/after it. There is
  no v7 fallback once v8 launches.

Required tests: v1 QR -> v7 transaction before the fork; v2 QR -> v8
transaction at/after the fork; v2 + PQ QR -> v8 hybrid where PQ is active;
old v7 JS/firmware rejected at the fork; wrong-chain QR; truncated/chunked
payload; new JS with old firmware only in the pre-fork window.

### 2.10 Key event log transition from secp256k1 to PQ

A KEL may transition key type without creating a new identity. The rule:

- Every `public_key_hash`, `prerotated_key_hash` and
  `twice_prerotated_key_hash` value is a typed address/hash: legacy secp
  P2PKH, or the PQ address format. Legacy untyped values are interpreted as
  secp.
- The verifier chooses the address/hash algorithm from the typed value. It
  never guesses from field position or key length.
- A rotation entry signed by the current secp key may commit to PQ next/twice
  addresses. That entry is a v7 transaction (secp authorization). Once the PQ
  key is recognized, subsequent KEL entries are v8 PQ-only transactions.
- `prev_public_key_hash`, `twice_prerotated_key_hash` and slot uniqueness must
  work across the type boundary; each link carries its own type.
- A PQ address is a branded hash of the ML-DSA public key (32-byte hash plus
  type/version/checksum), not a transaction reference. The precommitment stores
  that typed address; the signer reveals the public key in the transaction.
- Value transfer and key-type transition are separate: v7 UTXOs remain
  spendable, a transaction simply pays the destination address type, and KEL
  transition changes the authorization key for future entries.

Resolved: **one-way KEL upgrade.** Untyped precommitments are secp. Once a KEL
commits a PQ (`yada1`) address anywhere in its rotation chain, every later
precommitment for that KEL must be PQ; secp precommitments and PQ-to-secp
downgrades are rejected. Value can still move to v7 addresses in either
direction; only the KEL's future key type is locked to PQ.

Open details: the exact branded prefix, the 32-byte PQ address hash algorithm,
whether transition is a distinct transaction type or just a typed rotation
entry, legacy KEL indexing, hardware precommitment provisioning and the
mixed-type test matrix.

### 2.11 One signature per transaction; no per-input authorization

YadaCoin signs transactions, not inputs. Each transaction has one signer and one
signature:

- v7 transactions are secp-signed. v8 transactions are ML-DSA-signed.
- The transaction signer is authorized by the KEL and may spend every input in
  the transaction. There is no input witness, scriptSig, or per-input signature.
- v8 transactions may spend v7/secp outputs, PQ outputs, or a mixture of both.
  Outputs may pay either a secp or a PQ address.
- A secp sender can pay a PQ address; the recipient later spends that output in
  a v8 transaction. No conversion transaction or mixed-scheme rule applies.
- Block signatures are ML-DSA-only after 627000. Coinbase is v8 PQ-only; v7
  coinbases are rejected. v8 blocks may include v7 non-coinbase transactions,
  whose fees flow to the v8 coinbase.

Block and mempool validation verify the single transaction signature and the
KEL ownership of the signer; they never require a signature per input.

### 2.12 Mining header and miner protocol surface (XMRig)

The block header is both the consensus hash preimage and the exact byte string
miners hash, so a mass upgrade must treat it as its own migration surface next
to consensus, P2P, wallets and clients. A change can be valid for every node
and still halt the network if the stratum job delivered to miners changes
shape.

Current v5 header contract used by `rx/yada` miners:

- `Block.generate_header()` builds:
  `version` (1) + `time` (10) + `public_key slot` (66) + `index` (6) +
  `prev_hash` (64) + `{nonce}` (7) + `target` (64) + `merkle_root` (64) =
  **282 bytes** (564 hex chars).
- `miningpool.generate_job()` hex-encodes the header and replaces the `{nonce}`
  hex with `00000000` + `extra_nonce`; the result is the stratum `blob`.
- XMRig's `rx/yada` implementation (6.25/6.26) has `Job::kMaxBlobSize = 408`
  and `Job::setBlob` rejects a blob whose byte length is `>= 408`.
  `Job::nonceOffset()` returns a hardcoded **147** for `RX_YADA`.
- The nonce starts at byte 147 only while the fields before it keep their
  widths: the 66-hex public-key slot, 10-digit time and 6-digit index. At block
  index 1,000,000 (7 digits) the nonce offset shifts unless the layout is
  adjusted and/or XMRig is updated.

Fork-627000 failure mode (fixed in v14.0.7):

- v8 blocks carry a full 1952-byte (3904-hex) ML-DSA-65 block public key.
  Embedding it directly in the header made the header 4,120 bytes (8,240 hex),
  moved the nonce to offset 3,985 and exceeded `kMaxBlobSize`. XMRig rejected
  every job and reconnected in a ~6s loop, so the pool had templates but no
  accepted shares and the chain stalled at 626,999.
- Fix: `Block.header_public_key()` keeps the header slot at 66 hex chars by
  using `"00" + sha256("yadacoin/pq-block-header/v1" || public_key_bytes)` for
  `index >= CHAIN.KEL_MULTI_ROTATION_FORK`. The full ML-DSA key remains in the
  block body (`block.public_key`) for signature and coinbase verification, and
  the header commitment binds that key to the block hash. Header stays 282
  bytes, blob 564 hex, nonce offset 147, so existing XMRig miners work
  unchanged.

Inventory checklist for any block/header/transaction/coinbase-affecting change (including major updates such as the v8/PQ fork):

- [ ] Recompute header byte length, nonce offset and stratum blob size; keep
  blob under 408 bytes and nonce offset at 147 unless a coordinated XMRig
  update ships.
- [ ] Never put variable-width or large values (full ML-DSA keys, rotations,
  token/claim payloads) in the header; keep them in the block body and commit
  with a fixed-width domain-separated digest.
- [ ] Keep header field order and widths stable; account for time/index width
  growth against the hardcoded nonce offset.
- [ ] Update header generation, block hash verification, pool job generation
  and share validation together; test the fork boundary at `h-1/h/h+1`.
- [ ] Verify with a live stratum login probe: blob byte length `< 408`, nonce
  at offset 147, correct height, and a submitted nonce reproduces `hash1`.
  Include a real XMRig `rx/yada` miner in the activation rehearsal.
- [ ] Treat external miners as clients that do not auto-upgrade; either
  preserve header compatibility or ship and distribute a miner update before
  activating.
- [ ] Update the pool payout path end to end whenever the coinbase or
  transaction format changes: coinbase reward detection
  (`PoolPayer.is_pool_won_coinbase`, `pool_reward_value`), unpaid-win discovery
  and spent detection (`collect_settlement_batches`,
  `get_same_kel_spent_coinbase_ids`), template payout construction, coinbase
  fee bump/re-sign, and settlement metadata recording after `Block.copy()`
  (`pool_settlement_meta`).
- [ ] Exercise pool settlement in both template paths (pre-tree legacy and
  `tree_rules`) with a real `Block.generate` -> `Blockchain.test_block` round
  trip at `h-1/h/h+1`, plus catch-up of previously unpaid wins and miner-share
  accounting (`share_payout` rows and settled-share cleanup).
- [ ] Update pool consumers in lockstep: share/job protocol
  (`tcpsocket/pool.py`, `miningpool.py`), pool accounting plugins
  (`plugins/yadacoinpool_plugin`), explorer pool views, and every reader of
  `prerotated_key_hash`, `inception_public_key_hash`, or coinbase version.
- [ ] Sweep for silent payout regressions: a template that builds and verifies
  while attaching no payout transaction (without an error log) is a pool outage
  even though block verification stays green. Assert the winning template
  carries payout txn ids and settled indexes at the activation boundary.

## 3. Merge provenance and conflict resolution

Patches were exported from the three worktrees without modifying them, applied
in dependency order (v8 -> tokens -> PQ) with `git apply --3way`.

| Conflict | Resolution |
|---|---|
| `chain.py` fork constants | Kept the v8 + classmethods, token fork and PQ forks blocks (additive); the verifier branch adds `CREDENTIAL_CLAIMS_FORK` on merge. |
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
- Verifier claims: merged from `feat/verifier-onboarding` in `b12f6cda`;
  claim, revocation, trust-anchor and verifier modules plus the three
  credentials lab scenarios are present.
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
3. Coinbase re-anchor and pool payout v8 collapse (kel P3.3) — **done**:
   every v8 coinbase and pool payout carries non-empty flat precommitments
   (no empty `public_key_hash` / `prerotated_key_hash` /
   `twice_prerotated_key_hash` / `confirming_*`) and is a fused two-rotation
   event on the node's deterministic ML-DSA miner chain. `PoolPayer` chains
   payout batches after the coinbase, bumps/re-signs both rotations for
   settlement fees, and `Block.generate` attaches settlement in both the legacy
   and `tree_rules` template paths. `Block.copy()` preserves
   `pool_settlement_meta` so `record_template_settlement` writes `share_payout`
   rows and deletes settled shares. Pool protocol and accounting plugins must
   still be verified in lockstep for any format change.
4. `Block.validate_transactions`: enforce Phase B legacy-pair rejection.
   Exit: mixed-format blocks accepted during the buffer; legacy pairs rejected
   after `KEL_ROTATION_PAIR_REMOVAL_FORK`; miner/pool round trips green.
5. Mining header and pool job compatibility (§2.12): preserve the 282-byte
   header, nonce offset 147 and blob `< 408` bytes for `rx/yada` XMRig, or ship
   a coordinated miner update. Exit: stratum login probe asserts blob size and
   nonce offset, and a submitted share reproduces `hash1` at `h-1/h/h+1`.

### I7 — Verifier claims integration

1. Merge/rebase `feat/verifier-onboarding` onto the quadruple branch; resolve
   `chain.py`, `transaction.py`, `mongo.py`, engine/doc conflicts.
2. Collapse `CREDENTIAL_CLAIMS_FORK` into `ACTIVATION`; wire claim and
   revocation validation into block/mempool verification with v8 + PQ gating.
3. Make claim/revocation announcement carriers v8 hybrid transactions; update
   the verifier lab scenarios from `627000` placeholders to the activation
   height.
4. Decide and implement trust-root anchoring (pinned identity txn and/or
   on-chain trust-list anchor hash), registry publishing/governance and
   delegation policy.
5. Add verifier storage indexes, credential v2 issuance/receipt migration, v1
   sunset, disclosure-policy enforcement and verifier API/UI surfaces.
6. Add quadruple lab scenarios: claim/credential/revocation in hybrid v8,
   combined token-claim gating, v1 sunset at activation, reorg/restart.
7. Tests, regnet soak, coverage and audit for the verifier modules.

### I6 — Wallet, P2P, surfaces, activation
1. `TU._send_with_kel` / `build_multi_rotation_txn` selection and anchor
   bookkeeping advancing two steps (kel P5).
2. P2P protocol/min version bumps at Phase B (kel P4); KEL anchor negotiation
   and peer caches reflect multi-element advances.
3. Clients (§2.6–2.7): JS KEL/bridge wallet and Yada Password/clients workspace
   get ML-DSA-65, v8 builders, hybrid element signatures, secure PQ storage,
   Web Worker signing, cross-language vectors, rebuilt artifacts and version
   reporting. Ship the versioned QR payload with the ESP32 hardware wallet in
   lockstep; the device emits the additional element/PQ material (and signs
   only if its scope expands).
4. Token HTTP/CLI surfaces (token design §11) and protocol docs.
5. Activation: collapse all forks to one height; v8 launch is the v7-disable,
   pair-removal, PQ-signature and token-activation fork, so every producer and
   client in §2.6 must ship v8 + ML-DSA before it. Exit: two-node simulator run
   with v8-only hybrid transactions, token ops, PQ enrolled identities, and a
   reorg.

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
- v8 + claim/credential/revocation: relationship parse/round-trip, fork gate,
  hybrid carrier signature, v1 credential sunset, revocation index mapping.
- v8 + token + claim: token requirement/gating against the verifier trust
  list, if that coupling is in scope.
- Reorg rollback of token events written by fused transactions.
- Key-event indexing: two entries per fused txn, tip = last element, spend from
  fused tip.
- Block template: no split of a fused unit; Phase B pair rejection.
- Mining header/XMRig compatibility (§2.12): pre/post-fork header length,
  nonce offset 147, blob `< 408` bytes, pool job parse and share/hash
  round-trip.
- Pool payout v8: every coinbase/plain v8 transaction carries non-empty flat
  precommitments; fused two-rotation miner-chain coinbase and chained payout
  batches spend prior/template outputs, fee bump/re-sign both rotations,
  `share_payout` rows, `pool_settlement_meta` survival through `Block.copy()`,
  and `Block.generate` -> `Blockchain.test_block` at both `627xxx` (legacy
  template path) and `628xxx` (`tree_rules`).

Verified in this worktree so far:

- `test_dualrotation.py`, `test_pqcrypto.py`, `test_tokenoperation.py`,
  `test_transaction.py`, `test_block.py`: **418 passed**.
- Verifier and claim/revocation/trust-anchor tests: **148 passed**.
- Integration lab (`pytest tests/integration`): **25 passed**; scenario runner
  `--all`: **15 passed, 0 failed, 3 skipped (pending)**; plugin contract tests
  (`pytest plugins/integrationlab/tests`): **4 passed**.
- Broader core regression (transaction, keyeventlog, keyrotation, chain,
  identity/branch announcements, mongo, miningpool, payout, blockchain):
  **1155 passed, 11 failed**. All 11 are `test_keyeventlog.py` failures from
  the pre-existing local environment issue `AttributeError: module 'pyrx' has
  no attribute 'PyRX'`; the same failures reproduce on `master` at
  `c172634b` before any of this work.

## 7. Open decisions

Resolved:

- v8 is PQ-only (ML-DSA-65 keys, addresses, KEL, rotations, signatures,
  block, coinbase, P2P); no hybrid and no secp in v8.
- v7 remains accepted indefinitely; secp addresses, KEL pairs and
  transactions stay valid. No forced migration or pair-removal deadline.
- Outputs may pay either address type; this is an ordinary payment, not a
  conversion transaction. There is no conversion fee or rule.
- One signature scheme per transaction: v7 secp, v8 ML-DSA. Inputs are not
  mixed.
- PQ addresses are Bech32m `yada1` values: version 1 + 32-byte SHA-256 hash of
  the ML-DSA public key; untyped addresses default to secp.
- KELs upgrade secp→PQ one-way through a normal typed rotation entry; there is
  no special transition transaction. After a PQ address is committed, no secp
  precommitments or downgrade.
- Activation is 627000; `MAX_ROTATIONS_PER_TXN=2`.
- Block signatures are ML-DSA-only after 627000; v8 coinbase only; v8 blocks
  may include v7 non-coinbase transactions.
- v8 uses one ML-DSA transaction signature over all inputs; there are no
  per-input signatures. v8 may spend v7/secp and PQ outputs.
- PQ may be used for KEL inception; existing KELs upgrade secp→PQ; no
  enrollment exemption.
- The block body structure and coinbase matching rules are unchanged. The
  block `signature` field becomes ML-DSA and the full ML-DSA block
  `public_key` stays in the block body; the header carries a fixed-width
  33-byte commitment to it (see §2.12) so the 282-byte mining header and XMRig
  nonce offset 147 stay unchanged. Coinbase output matching against the block
  public key/miner identity stays the same.
- Tokens and verifier claims are v8-only; v7 users need a PQ output to use
  them, like any other recipient.
- Token operations are exempt from automatic content takedown. Token state and
  token KEL entries are not cleared; a takedown cannot cascade through the
  token ledger. Only an issuer pause affects transfers.
- Tokens use **permits only**: no approve, transfer_from or allowance state.
  The owner signs an off-chain ML-DSA permit (token, owner, spender, value,
  nonce, expiry block, domain); the spender submits it with the transfer and
  the ledger verifies it, burns the nonce, and applies the transfer.
  Permits are one-time, nonce is monotonic per owner/token, and expiry is a
  block height.
- Token authority: creator is issuer, optional minter, issuer/minter pause,
  recipient must have a KEL inception, hard supply cap, batch/size limits and
  fee priority.
- Tokens are generic: there is no bridge/wrapped token type. Anyone can create
  a token that represents a wrapped or bridge asset; the bridge trust model is
  external and off-protocol. The protocol does not validate or endorse bridges.
  Protocol-level escrow/bridge machinery is deferred; add it later as a
  separate feature if needed.
- Token-claim coupling: no mandatory verifier claims for token operations at
  launch.
- Verifier decisions are resolved by the verifier branch: one-hop delegation,
  credential v1 sunset/v2 migration, pinned trust root with signed rotation,
  and the published claim registry. Remaining verifier work is implementation
  alignment, not a decision.
- Hardware wallet keeps the same mechanics for both key types: same seed,
  rotation index, precommitment flow and QR schema. The interface adds a
  wallet-type selector (Secp Wallet / PQ Wallet). The PQ path provisions the
  expanded ML-DSA private key (not the seed), chunked across multiple QR frames;
  only the derived key and address encoding differ. No schema/data-structure
  change; only the YadaCoin JS blockchain module is affected.
- Versions above 8 are always rejected.
- `VERSION` is 14.0.0; `MIN_VERSION` moves to 14.0.0 at activation.

No open decisions. Release gates remain a checklist: 100% core coverage, full
suite, audits, regnet soak, `h-1/h/h+1` rehearsal and `MIN_VERSION 14.0.0` at
activation.

## 8. Hard prohibitions on this branch

- Do not activate any fork constant without an explicit coordinated release.
- Do not weaken PQ checks to make another feature pass.
- Do not apply token ops from an unconfirmed half or twice from a fused txn.
- Do not recompute token state from stored relationships (takedown clears them).
- Do not mix legacy pair assumptions into the v8 driver after Phase B.
- Do not commit unrelated operator/plugin changes into this branch.
