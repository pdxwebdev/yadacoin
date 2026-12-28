# Post-Quantum Signatures (ML-DSA-65)

YadaCoin is migrating its signature layer to hybrid **ML-DSA-65 + secp256k1**
(ML-DSA per FIPS 204, NIST security category 3). Hybrid signatures verify only
when **both** components verify.

Implementation: `yadacoin/core/pqcrypto.py`, using PyCA `cryptography`'s
built-in ML-DSA. No new native dependency is required beyond the existing
`cryptography>=49.0.0,<51` pin.

## Current status: implementation, not activation

The code is **not activated on mainnet**. The two activation heights are
deliberately disabled placeholders:

* `CHAIN.PQ_COMMITMENT_FORK` — permits PQ-carrying transaction formats and
  starts the migration window. PQ-carrying transactions are invalid before
  this height.
* `CHAIN.PQ_SIGNATURE_FORK` — requires hybrid KEL signatures and established
  commitments.

Both must be set only in a coordinated release. `PQ_COMMITMENT_FORK` should be
followed by `PQ_SIGNATURE_FORK` after the identity-enrollment window closes.

Until `PQ_COMMITMENT_FORK`, nodes create legacy secp256k1-only signatures and
reject PQ-carrying transactions. Between commitment activation and signature
activation, upgraded nodes accept hybrid/PQ-committed transactions while
legacy KEL transactions remain valid so identities can enroll. At signature
activation, legacy KEL signatures and uncommitted identities become invalid.

This staged rollout is intentional. Setting either constant without a
coordinated upgrade would unsafely split the network.

## What this implementation provides

| Stage | KEL/node signatures | Block signatures | Ordinary wallet transfers |
|---|---|---|---|
| Before commitment fork | Legacy accepted; PQ encodings invalid | Legacy | secp256k1 |
| Commitment window | Hybrid/PQ-committed accepted; legacy still accepted | Hybrid allowed; legacy allowed | secp256k1 |
| After signature fork | Hybrid + KEL commitment required | Hybrid required | secp256k1 |

"KEL transactions" are transactions with `coinbase` or populated KEL fields:
identity announcements, re-anchors, rotations, confirmations, recovery KEL
transactions, and miner/KEL transactions.

## Hybrid envelope format

Base64 of:

```
b"YPQ1"                  magic (4 bytes)
pq_public_key  1952 B    ML-DSA-65 public key
secp_sig_len    2 B      big-endian
secp_sig        var      DER-encoded ECDSA signature
pq_sig        3309 B     ML-DSA-65 signature
```

Both components sign the same message bytes. The embedded ML-DSA key makes
the envelope self-describing, but it is **not trusted by itself**. Consensus
and authenticated P2P verification supply the ML-DSA key from an on-chain
commitment and reject mismatches.

## Commitments

### Identity announcements

An identity announcement may carry `pq_public_key`, a hex-encoded 1952-byte
ML-DSA-65 public key. When present:

* it is included in the announcement's signed/hash input;
* KEL transactions for that identity must use a matching hybrid signature;
* block validation rejects KEL transactions whose ML-DSA key differs from the
  identity commitment.

Identity announcements without `pq_public_key` remain valid pre-activation
transaction encodings, but cannot satisfy the post-activation KEL rule.

### Branch announcements

A branch announcement carries a per-peer branch `pq_public_key`, committed in
the signed announcement. Branch ratchet transactions use that branch key,
instead of the node's main identity key. This preserves branch unlinkability
better than signing every branch with one global key.

Branch commitments are bound to the identity by verifying the branch
announcement against the identity ML-DSA commitment before trusting the
branch key for P2P authentication.

### Derivation

* Node identity ML-DSA key: HKDF-SHA256 from the existing seed and
  `SECOND_FACTOR`; no new backup secret is required.
* Branch ML-DSA keys: HKDF-SHA256 from the node ML-DSA seed and a public
  peer-branch context. Branch keys are independent and per-peer.
* Branch keys are not derived from secp256k1 private keys.

## Transaction commitment format

A KEL transaction can carry an optional top-level `pq_public_key` (hex-encoded
ML-DSA-65 public key). It is included in the v7 transaction preimage, so it is
sealed by the transaction signature. A transaction that carries this field is
committing the identity's ML-DSA key for all later KEL transactions. PQ-carrying
transactions are invalid before `PQ_COMMITMENT_FORK`; the commitment-format
fork must therefore be a coordinated upgrade of the whole network.

The commitment resolver checks:

* the transaction's identity-announcement commitment, if it is an
  identity announcement;
* the transaction's own `pq_public_key`, for an enrollment transaction;
* previously committed transactions for the same `inception_public_key_hash`;
* the in-memory block being validated and any supplied side-chain blocks.

Any two different ML-DSA keys for the same KEL inception chain are rejected.
This makes enrollment consensus-enforcable once the fork is active.

From `PQ_COMMITMENT_FORK` through `PQ_SIGNATURE_FORK`, enrollment
transactions may establish the first commitment. After `PQ_SIGNATURE_FORK`, a
non-identity KEL transaction cannot introduce a first-time top-level
commitment. Existing chains must have enrolled before that height. New identity
announcements carrying a PQ key are permitted from the commitment fork onward.

`YADACOIN_PQ_ENROLL=1` is the migration switch for existing identities. It
causes supported transaction-construction paths (inception, branch announcement
KEL pairs, and re-anchor/payout KEL transactions) to add the node's
ML-DSA-65 public key to the transaction preimage and to sign the transaction
with a hybrid ML-DSA-65 + secp256k1 signature. It is only accepted at or after
`PQ_COMMITMENT_FORK` and before legacy signatures are disallowed. Once one such
transaction is confirmed, the KEL chain has a binding commitment. The flag can
be cleared once migration is observed, because it emits larger transactions. It
is not a runtime bypass of consensus rules.

An existing identity does not need a second identity announcement and does not
change usernames. Its first PQ-committed KEL transaction becomes the commitment
for the entire KEL chain. Conflicting later commitments are rejected.

## On-chain and block validation

At and after `PQ_SIGNATURE_FORK`:

1. A KEL transaction is rejected unless its secp256k1 and ML-DSA components
   both verify.
2. The verifier resolves the identity commitment from the transaction's
   identity announcement or from its KEL inception (`inception_public_key_hash`).
3. The signature's ML-DSA component must use exactly that committed key.
4. A KEL identity may have only one committed ML-DSA key; a second, different
   commitment is rejected even if its secp256k1 signature is valid.
5. Block validation repeats this check for every KEL transaction in the block.
6. Block signatures must also be hybrid.

Ordinary wallet transfers remain legacy at this stage because current address
and wallet formats do not commit to a PQ key. They require a separate address
migration and are intentionally outside this activation.

## P2P authentication

The ratchet verifier accepts legacy chains while peers upgrade. It resolves a
peer's confirmed commitment from an identity announcement or a confirmed KEL
transaction that carries `pq_public_key`; unconfirmed self-selected ML-DSA keys
are not accepted as an identity anchor. When a peer commits to a PQ identity,
it enforces:

* the peer identity announcement carries an ML-DSA commitment;
* a branch, when used, carries its own ML-DSA commitment;
* the branch announcement is signed by the identity ML-DSA key;
* every branch ratchet entry uses the committed branch key;
* mixed hybrid/legacy chains and inconsistent ML-DSA keys are rejected.

Without those preconditions, accepting a self-selected ML-DSA key would prove
nothing about the peer's identity.

## Activation prerequisites

Before setting `CHAIN.PQ_COMMITMENT_FORK` and then `CHAIN.PQ_SIGNATURE_FORK`,
the network needs all of the following:

1. A decided height and client-release coordination process.
2. Operators run the PQ-enabled release and cause each existing identity to
   confirm at least one KEL transaction with `YADACOIN_PQ_ENROLL=1` before the
   fork height. New identities created after the participating release carry
   the commitment in their identity announcement.
3. Coordinated upgrade of all full nodes/miners before `PQ_COMMITMENT_FORK`;
   PQ-carrying transactions are invalid to unupgraded nodes.
4. An enrollment window long enough for every active identity to confirm one
   commitment transaction with `YADACOIN_PQ_ENROLL=1`.
5. Wallet/address support for ordinary transfers if those are in scope.
6. Miner, seed, signing, backup, and recovery tooling updated and tested,
   including the mining header/pool job contract: the rx/yada XMRig block
   header must stay within `kMaxBlobSize` (408 bytes), keep the nonce at byte
   offset 147, and preserve the 282-byte v5 header layout (see
   `docs/quadruple_implementation_plan.md` §2.12). Pool payout/settlement must
   be part of the same update: coinbase reward detection, payout transaction
   construction, fee bump/re-sign, spent-coinbase detection, and share
   accounting are coupled to the coinbase/transaction format and fail silently
   for miners if omitted.
7. Network-wide readiness metrics and an abort plan.

Until those exist, keep the height placeholder disabled. The block and
transaction checks are implemented but are not a license to flip the constant
unilaterally.

## Remaining limitations

* Existing identities do not automatically commit. Operators must enroll each
  identity before the fork. A node that never enrolls cannot authorize KEL
  transactions afterward.
* The current migration path authenticates the KEL/KEL-node layer. It does not
  make arbitrary wallet sends post-quantum-safe.
* PQ migration is deliberately fail-closed. There is no fallback that accepts
  an uncommitted ML-DSA key chosen by a later signer.
* `username_signature` remains secp256k1.
* Ordinary P2PKH wallet transfers are not post-quantum authenticated or
  protected against theft by a quantum adversary.
* `YADACOIN_PQ_POLICY` only changes P2P admission behavior (`off`,
  `optional`, `required`); it is not consensus and must not be used as an
  activation mechanism.
* 32-bit ARM builds without OpenSSL >= 3.5 cannot sign or verify ML-DSA. At
  the PQ fork such nodes must not mine or validate KEL transactions.

## Verifying a hybrid signature manually

```python
from yadacoin.core import pqcrypto

ok = pqcrypto.verify_hybrid(
    sig_b64,
    message_bytes,
    bytes.fromhex(secp_public_key_hex),
    expected_pq_public=committed_pq_public_key,
)
```

`expected_pq_public` is mandatory whenever the caller has an on-chain or
announcement commitment. Omitting it verifies only that the envelope is
self-consistent; it does **not** establish identity.
