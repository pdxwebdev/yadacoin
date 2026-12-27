# Key Management + Secret Vault Implementation Plan

Status: design settled in conversation, not started. This is the hand-off
document for a future agent session. It covers the architecture decisions,
what exists today, what must be built, and in what order.

Companion reading:
- `docs/token_design.md` (pattern for relationship types, fork gates, verifier
  "at block height" rules).
- `docs/quadruple_implementation_plan.md` (PQ/v8 state of the signature layer).
- `docs/kel_dual_rotation_v8.md` (KEL rotation semantics).
- `docs/post_quantum.md` (hybrid ML-DSA-65 + secp256k1 roadmap).

---

## 1. Goal

Two plugins, sharing one identity/KEL layer and one seal primitive:

1. **`keymanager`** — a key-management API over the node's KEL identity. No
   blob storage. Resolves the active KEL tip, exposes public key/address and
   version, signs with the current key, rotates, lists versions, and supports
   per-device authorization. Think "KMS interface with the chain as the key
   database."

2. **`secretvault`** — an encrypted secret store. Ciphertext lives on a blob
   backend (Sia, as in `plugins/fileannouncement`); the chain carries an
   anchor (content hash, version, owner, ACL root) so integrity and history
   are verifiable. Secrets are sealed with a hybrid X25519+ML-KEM-768 envelope
   to the owner's KEL key (matching the P2P session cipher; see §3.5).

Non-goals (do not build):
- No on-chain encryption or on-chain secret material.
- No general contract VM.
- No enterprise KMS features (dynamic secrets, PKI issuance, leases).
- `keymanager` does not store key material; derivation is deterministic from
  the identity's root (`seed` + `SECOND_FACTOR`), so there is nothing to store.

---

## 2. Current State (verified in code)

### Identity / KEL
- KEL lifecycle manager: `yadacoin/core/keyrotation.py` (`NodeKeyRotationManager`).
  - `derive_secure_path(priv_key_bytes, chain_code, second_factor)` ->
    `{private_key, chain_code}`; four sequential hardened BIP32 children using
    `idx = SHA256(factor + str(level)) mod 2147483647`
    (`keyrotation.py:190-209`).
  - `SECOND_FACTOR_FILE` / `SECOND_FACTOR` resolution
    (`keyrotation.py:217-230`, `README.md:60-102`).
  - `K0 = derive(BIP32(seed), SECOND_FACTOR)`; `K_n` walked from `K0` by
    `depth` (`keyrotation.py:3618-3622`, `_update_active_kel_key`).
  - Current hot state stored on `config`: `kel_anchor_private_key`,
    `kel_anchor_chain_code`, `kel_anchor_public_key`, `kel_anchor_address`
    (`keyrotation.py:3629-3632`).
- Post-quantum key chain: `yadacoin/core/pqkeychain.py`
  (`pq_kel_seed`, `pq_kel_key`, `pq_kel_precommitments`); ML-DSA via
  `yadacoin/core/pqcrypto.py`.
- **ML-KEM-768 is already implemented and mandatory at the v8/PQ fork**:
  `yadacoin/tcpsocket/base.py:30,138-162` (PyCA `cryptography` ML-KEM-768,
  `encapsulate`/`decapsulate`), hybrid X25519 + ML-KEM-768 session key via
  `SessionCipher.derive` (`base.py:192-220`, `KEM_ALGORITHM = "ML-KEM-768"`,
  `_HKDF_INFO_HYBRID = b"yadacoin-p2p-session-v6"`). Enforced at
  `yadacoin/app.py:1015`, `chain.py:214`, and `tcpsocket/node.py` session
  negotiation. Reuse these primitives; do not add another KEM dependency.

- Announcements model: `yadacoin/core/identityannouncement.py` (`identity`),
  `branchannouncement.py` (`branch`), `revocationannouncement.py`
  (`revocation`), `claimannouncement.py` (`delegates` pattern),
  `recoveryannouncement.py`. Each has a deterministic `to_string()` preimage
  folded into `relationship_hash`.
- KEL read path / fork rules: `yadacoin/core/keyeventlog.py`, `dualrotation.py`,
  `yadacoin/core/chain.py` fork constants.

### Sealing primitives
- `plugins/passwordrotation/box.py:15` — ECIES: ephemeral secp256k1 +
  AES-256-GCM, 12-byte nonce, tag. Reuse this design; factor into a shared
  module.

### Blob storage and anchoring
- Sia backend pattern: `plugins/financialplanner/sia.py:34-80`,
  `plugins/fileannouncement/backends.py:224-460`.
- On-chain anchor pattern: `FileAnnouncement` — `file_id`, `sha256`
  (`backends.py:432`), `to_string()` preimage
  (`yadacoin/core/fileannouncement.py:428-446`).
- Plugin scaffolding: `plugins/fileannouncement/{handlers,store,postboot}.py`,
  `plugins/passwordrotation/{handlers,postboot,auth_session}.py`,
  `plugins/keyrotation/{handlers,postboot}.py`. Install list: `plugins.txt`.
- Operator session / QR hand-off: `plugins/yadacoinwallet/handlers.py:17`.

### Hardware wallet
- QR flow and data structures are unchanged by v8; the interface adds a
  wallet-type selector (Secp / PQ). See
  `docs/quadruple_implementation_plan.md` §0.

---

## 3. Architecture Decisions (settled)

### 3.1 Identity root and portability
- The **cold root** is `seed` (offline, recovery only). The node does not need
  it to run.
- The node's hot state is the KEL tip key plus its chain code. Per-device
  enrollment replaces moving a seed: a new host is a new device, the old
  enrollment is revoked.
- Portability = re-provision, not restore. The cold root can always re-derive.
- Accepted limit: anything that reconstructs `K0` is root-equivalent. Do not
  pretend otherwise in docs. Removal of `seed` from the node while keeping
  `K0` buys nothing; the only real lever is not keeping a rooting secret on
  the node and making revocation cheap.

### 3.2 Device authorization model

Decisions settled in conversation (2026-12-24):

- **Master does not sign per-operation.** Authority is on-chain state.
- **Provisioning event = one-time grant + KEL rotation.** The one-time master
  key is freshly derived for each provisioning event (BIP85 index) and is
  also the key rotation that authorizes the child: the wallet rotation signs
  the branch announcement that commits the child's `prerotated` /
  `twice_prerotated` precommitments. So there is no separate "device
  announcement" payload — **a branch announcement with type `device` signed
  by the rotation that creates it is the device announcement**.
- **No new fields.** The announcement carries only the existing branch shape
  (the precommitment commitments). No `device_pub`, no child-seed
  fingerprint, no expiry — a branch root is a commitment to the child key
  chain by construction, which is the binding.
- **BIP85 parent path** matches the existing derivation scheme
  (`derive_secure_path`, `keyrotation.py:197`), so the wallet derives the
  child seed the same way the node derives `K0..Kn` today. **The hardware
  wallet does not yet implement BIP85** — this is a new section to add
  there; the provisioning payload format is designed to match it.
- **Child seed lives on the device** (per decision), wrapped by the binding
  backend; it is the only device secret needed after provisioning.
- **Cross-branch spending (DECIDED: identity-wide tree).** One identity =
  the main KEL plus **all** branches at any depth. The balance is one pool
  across the entire tree, and the live key of any branch (or the main tip)
  can spend any output owned by any key in the tree. The branch `type` field
  (`device`, `livestream`, peer/ratchet) still distinguishes branch kinds,
  but does not segment the balance. Implemented in core:
  - `KeyEventLog.get_branch_tree_docs(inception_pkh)` walks off-chain
    `key_event_log` branch docs recursively (nested branches, superseded
    excluded); `branch_tree_addresses_from_docs` collects their addresses;
    `is_identity_tree_tip(address, inception_pkh)` identifies a live branch
    tip (highest counter non-superseded doc's `public_key_hash` /
    `prerotated_key_hash`).
  - `KeyEventLog.get_kel_addresses` includes the tree's branch addresses, so
    balance and UTXO selection (`get_wallet_balance`,
    `select_inputs_v8`, graphapi) cover the entire tree.
  - `KeyEventLog.get_inception` resolves a branch address (via
    `inception_public_key_hash` on branch docs) to the main identity
    inception, which makes `is_same_kel` and
    `_output_owned_by_kel_spender` accept tree-wide ownership.
  - `Transaction.get_kel_cross_key_auth` authorizes a live branch tip of the
    same identity (after the cross-key fork height).
  - Revoked branches are not yet excluded from the tree (pending the branch
    revocation mechanism).
- **Branches never expire.** No TTL. A branch is valid until revoked.
- **Revocation extends existing mechanisms.** `RevocationAnnouncement`
  (`revocationannouncement.py:96`) references a `grant_transaction_id`; that
  reference field is what names the branch root. Extend it to accept a branch
  transaction ID, and check revocations **during the sibling-branch spend
  validation** (not only for grants).
- **Migration solves itself under TPM**: the device key is unexportable, so
  moving to a new host is a new provisioning + revoke old branch. Under
  VPS-wrap, the key can be copied but is useless without the deploy secret;
  a stolen live host is still a revocation event.
- **Device binding**: the TPM (or wrap, or hardware wallet) is how the device
  is bound to the branch announcement it signs. The binding is local
  enforcement; the chain sees only the branch.
- **Backend selection**: most-compatible default — use TPM when a chip is
  present, otherwise software/manual wrap. Configurable. Software fallback
  is always available so no step requires a chip.
- **Explicit user disclosure**: the operator must be told which backend is
  in use (hardware TPM / software TPM / software wrap), the difference in
  risk, and how to upgrade to TPM hardware where supported. **Mechanism/UX is
  deferred; the requirement is recorded here and must land in the
  keymanager plugin's operator surface.**
- **CI**: `swtpm` (software TPM) for the TPM code path; software-only
  fallback for everything else.

- **Device binding** — one assertion: the device key can only be used on that
  machine while its storage is intact. Backends:
  - TPM 2.0 (`tpm2-tools`, `systemd-creds`, `tpm2-pytss`, `clevis`): seal the
    device key to the chip. Unexportable; only a signing oracle on the live
    host can use it. Used when `/dev/tpmrm0` is present.
  - Typical VPS (no vTPM): wrap the device key with a machine-derived secret
    (machine-id + operator deploy secret). Honest guarantee: a copied disk is
    useless without the deploy secret; a stolen live host is a revocation
    event.
  - Software TPM (`swtpm`) is CI only, never a security boundary.
- Sockets/TCP are **not** device binding. Use mTLS + channel binding for API
  authentication and anti-replay only.
- Binding is enforced by enrollment + revocation, not by consensus detecting
  unauthorized hardware.

### 3.3 Where authorization lives (DECIDED — option A, typed branch)
Option A was chosen in conversation: **branch announcements fit this use
case**, and the model is a **separate branch type for devices**, reusing the
existing branch mechanism rather than inventing a new relationship key.

- Add a typed branch, `device`, alongside `peer` and `livestream`
  (`branchannouncement.py:39-57`, `KNOWN_BRANCH_TYPES`), with
  `normalize_branch_type` extended. **The `type` field in the branch
  relationship is what distinguishes a device-provisioning branch from a
  ratchet/authentication branch** — it is required on the device branch and
  gives verification its first filter. The branch root commitment consumes a
  normal main-KEL rotation like every other branch (`transaction.py:1602-1620`
  validates it under `CHAIN.KEL_BRANCH_ANNOUNCEMENT_FORK`; typed branches
  additionally require `CHAIN.KEL_BRANCH_TYPE_FORK`).
- **Consensus surface is therefore not free**: adding a typed branch means a
  new fork height constant in `yadacoin/core/chain.py` (following
  `KEL_BRANCH_TYPE_FORK` at `chain.py:148-150`), plus block-template and
  replay tests. This is a smaller change than option B (KEL entry field) but
  it is still a protocol-visible change, not a pure plugin change.
- The device branch root commitment carries the device `prerotated` and
  `twice_prerotated` addresses; device-signed operations carry their own
  branch entries off-chain, same shape as peer branches.
- **No new announcement fields.** The signing of the precommitment in the
  branch relationship is the whole device announcement.
- Verification rule for device-signed operations: the signer must belong to an
  active, unrevoked device branch of the identity at the height of the
  signature. Reuse the "at block height" pattern from permits
  (`docs/token_design.md`).
- Revocation: extend `RevocationAnnouncement` (see §6) so a branch root can
  be revoked; validated against the identity KEL like grant revocations.



### 3.4 `keymanager` boundary
- Interface only: auth (operator session / KEL), operation allowlist (sign,
  verify, rotate, list versions, resolve tip). No generic "derive arbitrary
  path" endpoint. No persistence of the second factor or root.
- No Sia for KMS: keys are deterministic; the chain is the key database.
- Startup check: verify the current tip against the chain before signing.

### 3.5 `secretvault` boundary
- Ciphertext on Sia private storage (no share key); anchor on chain.
- **Data encryption keys are post-quantum and reuse the existing hybrid
  primitive**, matching the P2P session cipher (`tcpsocket/base.py:127-220`):
  - Wrap: ephemeral **X25519 + ML-KEM-768** to the recipient's hybrid
    public key (X25519 pub + ML-KEM pub); derive the wrap key with
    `HKDF-SHA256(salt=context/AAD, info=domain-separated label)` over
    `X25519_shared || KEM_shared` (the `SessionCipher.derive` pattern);
    encrypt the DEK with **AES-256-GCM** (12-byte nonce).
  - The KEM/cipher constants live in a shared module; do not fork
    `SessionCipher`'s logic — factor it.
  - Data keys are derived deterministically from the identity's PQ seed
    material with domain separation `yada/data-key/v1` + key id + version +
    context, or generated fresh for `GenerateDataKey`; either form returns
    plaintext + wrapped ciphertext.
- Envelope: DEK per record, wrapped per recipient; AAD binds anchor hash +
  version + owner + context.
- Delete = rotate key + tombstone anchor; hard delete only in the store.
- Never hash plaintext for anchors; anchors commit to ciphertext.

### 3.6 Security improvements explicitly deferred
Derivation hardening (KDF with per-key salt, ratcheting, threshold/hardware
factors, TPM attestation to the network) is discussed and deferred. Do not
silently redesign `derive_secure_path`; any change must be a versioned path
that preserves existing KEL resolution.

### 3.7 Key identity model (KMS parity)
- **Single-tenant**: the plugin is scoped to the node's own identity. No
  multi-tenancy — decided for v1; a tenant namespace/auth principal model is
  a deliberate future extension, not a v1 concern.
- **Key ID** = the identity inception (KEL inception transaction/address).
- **Key name / alias** = `username` (unique chain-wide, `identityannouncement.py:25,37-48`;
  lookup at `identityannouncement.py:349`). No alias store: the username is
  the alias.
- **Key version** = rotation index / KEL tip at the time of the operation.
  Requests accept "latest" or an explicit version.
- **Key spec**: `ML-DSA-65` (signing), hybrid X25519+ML-KEM-768 + AES-256-GCM
  (data key wrapping). Responses return `{key_id, key_name, key_version,
  key_spec, ...}`.
- KMS-style operation surface to target: `DescribeKey`, `ListKeys`,
  `CreateKey` (identity inception), `Sign`, `Verify`, `Encrypt`/`Decrypt`
  (data-key wrap/unwrap), `GenerateDataKey`, `GenerateRandom`,
  `GetKeyPolicy` / `PutKeyPolicy`, `ListAliases`. There is no `EnableKey` /
  `DisableKey` / `ScheduleKeyDeletion`: main-KEL keys retire only by
  node-driven rotation, and branch/device invalidation exists only as a
  `RevocationAnnouncement` in the mempool or on chain. Error taxonomy and
  versioned request/response JSON are part of the contract.


---

## 4. Plugin 1: `keymanager`

### 4.1 Layout
```
plugins/keymanager/
  __init__.py
  postboot.py          # Mongo index setup: token records, (later) policy docs
  service.py           # core: identity resolution, sign, rotate, version list
  handlers.py          # HTTP API + operator session gate
  auth.py              # session/KEL auth, token mint/validate/revoke, DLP
  templates/           # minimal operator page (shows active binding backend)
  tests/
```

### 4.1a Auth model (decided)
- Single identity: the node's own. No multi-tenancy. `key_name` is
  informational (the node's username); auth is always the operator.
- **Operator session** comes from browser-extension / mobile-app sign-in
  (same pattern as `passwordrotation/auth_session.py` / `yadacoinwallet`).
- **Token minting is a separate endpoint** (Vault-style): the operator session
  mints short-lived tokens for apps. Token = self-describing claims JSON
  `{version, subject, key_id, scopes: [...], expires_at, audience}` stored
  hashed, never logged. Default TTL is configurable with a sane default.
- **Authorization is centralized** in one `authorize(token_claims, operation,
  key_id)` function that consults a `get_key_policy(key_id)` hook (returns
  allow-all for the single identity in v1). This is what keeps IAM/policies an
  additive later change: add claim fields + policy evaluation in one place.
- Token revocation is independent of KEL rotation.

### 4.1b State
`keymanager` persists **only**:
- the token records (hashed tokens, claims, expiry, revocation),
- (later) per-key policy documents.
Everything else — active key, version, KEL history, identity — is derived from
`config.kel_anchor_*` + the KEL on chain. There is no key material store.

### 4.1c Naming and fields
- JSON uses **snake_case** (`key_id`, `key_name`, `key_version`, `plaintext`,
  `ciphertext_blob`, `algorithm`, `context`).
- A compatibility table in the README maps AWS KMS names (`KeyId`,
  `Plaintext`, `CiphertextBlob`) to the snake_case fields so clients arriving
  from AWS KMS know the deltas.

### 4.2 Operations (KMS-parity surface)
Request/response schemas are versioned JSON; every response carries
`{key_id, key_name, key_version}`. Errors follow the KMS taxonomy
(`not_found`, `disabled`, `invalid_signature`, `validation_error`).

- `DescribeKey` — `{key_name | key_id}` -> identity inception, active version,
  state, `key_spec` (`ML-DSA-65`), creation block, algorithm list.
- `ListKeys` / `ListAliases` — identities visible to the caller.
- `CreateKey` — new identity inception (`username`); returns `key_id`.
- `Sign` — `{key_name, version?, message | digest, algorithm, context?}` ->
  `{signature, key_version, algorithm}`. Algorithm must match the key spec;
  payload is a digest, not arbitrary raw text; allowlisted contexts only.
- `Verify` — signature + message/digest + version -> pass/fail; rejects
  algorithm/spec mismatch.
- `Encrypt` / `Decrypt` — data-key wrap/unwrap: hybrid X25519+ML-KEM-768 +
  AES-256-GCM (`tcpsocket/base.py:127-220` pattern), AAD = context.
- `GenerateDataKey` — derive (or generate) a PQ DEK for `key_name` +
  `context`; returns plaintext DEK + ML-KEM-wrapped ciphertext. Scoped to
  key/context/purpose — not a generic derivation oracle.
- `GenerateRandom` — OS entropy (`os.urandom`), never KEL-derived.
- `GetKeyPolicy` / `PutKeyPolicy` — per-key access policy document.
- `RotateKey` — node-driven KEL step; returns new `key_version`. There is no
  `EnableKey` / `DisableKey` / `ScheduleKeyDeletion` and no local disabled
  state; revocation is only a `RevocationAnnouncement` in the mempool or on
  chain (never for a main-KEL key).

### 4.3 Reuse
- `keyrotation.py` `_resolve_latest_kel_anchor`, `_update_active_kel_key`,
  KEL transaction build paths.
- `transactionutils._send_with_kel` pattern for broadcasting paired KEL ops.
- `passwordrotation/auth_session.py` for session gating.
- `tcpsocket/base.py` `SessionCipher` KEM/HKDF primitives for data-key
  wrapping (factor into a shared module used by both).

### 4.4 Tests
- Unit: sign/verify with current tip, algorithm/spec mismatch rejected,
  accept/reject device enrollment states, allowlist rejection.
- Data key: GenerateDataKey -> unwrap round trip; context mismatch fails;
  ciphertext tamper fails.
- Integration: rotate then sign; revocation then sign must fail; startup with
  stale snapshot must detect tip mismatch and refuse to sign.

---

## 5. Plugin 2: `secretvault`

### 5.1 Layout
```
plugins/secretvault/
  __init__.py
  postboot.py
  store.py             # metadata, versions, ACL, tombstone
  service.py           # seal/open, anchor build, version chain
  envelope.py          # DEK + recipient wrap + AAD (shared with keymanager)
  sia.py               # thin Sia backend (copy pattern from financialplanner)
  handlers.py
  templates/
  tests/
```

### 5.2 Anchor record (DECIDED — new `secret` relationship)
Reuse of `FileAnnouncement` was rejected: its hash preimage does not cover
`extra_fields`, so anchor fields stored there would be unsigned. The anchor is
a new relationship type, `SecretAnnouncement` (`yadacoin/core/secretannouncement.py`):

- Wire format `{"secret": {secret_id, version, content_hash, owner,
  key_version, acl_root, supersedes, tombstone}}`.
- `to_string()` (the `relationship_hash` preimage) covers **every** field
  with `|` delimiters; unknown extra fields, when present, are appended as
  canonical JSON so they are signed too.
- Validation: `secret_id`/`owner`/`acl_root`/`supersedes` must not contain
  whitespace or `|`; `content_hash` is lowercase 64-hex sha256 of the
  canonical ciphertext envelope; `version >= 1`; `key_version >= 0`;
  `tombstone` must be bool.
- Consensus wiring: `Transaction.__init__` parses `{"secret": ...}`,
  `verify` dispatches it and rejects below `CHAIN.SECRET_ANNOUNCEMENT_FORK`,
  `generate_hash` uses `to_string()`, `to_dict` emits `{"secret": ...}`.
  Fork constant `SECRET_ANNOUNCEMENT_FORK = 628000`.
- Vault side (DONE): `put_secret` builds the anchor (with the current KEL
  `key_version`) and stores `anchor` + `anchor_preimage` on the record;
  `get_secret` returns the anchor; `delete_secret` builds the tombstone
  anchor (and stores `tombstone_anchor`). `supersedes` is "" until anchor
  transactions are published.
- DONE: anchor broadcast via `yadacoin/core/kelannouncement.py` (extracted from
  the fileannouncement plugin; fileannouncement imports it back), `anchor_txid`
  recorded, `supersedes` populated from the previous txid. Chain-authoritative
  reads DONE: `get_secret`/`get_secret_by_anchor_txid`/`list_secret_versions`
  resolve blocks then mempool, fail closed on missing/tombstone/mismatch, and
  `put`/`delete` return after mempool visibility.)

### 5.3 Operations
- `POST /secretvault/secrets` -> seal + upload to Sia + anchor.
- `GET /secretvault/secrets/:id` -> anchor verify + fetch + open (authorized).
- `POST /secretvault/secrets/:id/version` -> new version with `supersedes`.
- `POST /secretvault/secrets/:id/rotate-key` -> rewrap DEK, new version.
- `DELETE` -> tombstone anchor; store hard delete.
- Wrapping uses the shared hybrid X25519+ML-KEM-768 + AES-256-GCM module
  (`tcpsocket/base.py` primitives, §3.5); context is part of the AAD.
- Index on `secret_id`, `owner`, `content_hash`.

### 5.3a Developer workflow (DONE)
- **`vault://` config references**: `plugins/secretvault/resolver.py` resolves
  `vault://<secret_id>[@<version>]` and `vault://<anchor_txid>` (the anchor
  transaction id; each anchor is one immutable version, `@version` not
  allowed with a txid) config attributes in place at startup
  (`postboot.py`); failures are logged and leave the reference untouched. The
  plaintext lives only in memory. Env fallbacks `SECRETVAULT_SIA_*`.
  `service.get_secret_by_anchor_txid` opens the exact version by its anchor
  txn id (looks up the record's `anchor_txid`).
- **`run` helper**: `python -m plugins.secretvault.run --env NAME=vault://... --
  COMMAND` fetches secrets and injects them into the child process environment
  (never disk); `--dry-run` prints the mapping; `--config` defaults to
  `$YADA_CONFIG` or `config/config.json`.
- **Broker read access**: the node is the secrets broker. Keymanager tokens
  carry a `secret_read` scope (in `ALL_SCOPES`; there is no `secret_write`).
  Vault read routes accept an operator session OR a keymanager bearer token /
  `keymanager_token` cookie with that scope (`Authorization: Bearer` or
  cookie; query-string tokens are rejected), subject to keymanager policy
  narrowing. Write/delete routes require an operator session. This keeps the
  seed and Sia app key on the node so app servers/serverless functions fetch
  secrets at cold start (then cache in memory) instead of holding keys.
- **httpOnly token-cookie exchange**: `POST /keymanager/session` (operator
  session) mints a token and sets the httpOnly `keymanager_token` cookie
  (same scopes/TTL as `/keymanager/tokens`), so browser code never holds a
  token in localStorage; `DELETE /keymanager/session` revokes + clears.
  Auth reads the cookie wherever a bearer token is accepted.
- **Operator UI**: `templates/keymanager.html` exposes scope checkboxes, TTL
  (default 3600s, max 86400s), raw-token mint, browser-session start, and
  session revoke.

### 5.4 Provisioning app (new, shared)
```
plugins/deviceprovision/
  ...
```
- QR ingest of one-time master payload; verifies payload binds this device
  (`device_pub` + nonce in signed body).
- Derives device keypair from child seed (or on-device seed), wraps it via TPM
  or deploy secret, builds and signs device announcement, broadcasts, waits
  for inclusion, then zeroizes the one-time key.
- Non-persistable key discipline: no logs, no config writes, no crash dumps.
- Hardware-wallet BIP85 support: out of scope for this plugin's first cut;
  the wallet side is a separate hardware/firmware effort. The plugin accepts
  a payload format compatible with it.

---

## 6. Device Authorization on Chain (typed branch, option A)

1. Extend `BranchAnnouncement` with `BRANCH_TYPE_DEVICE = "device"` and allow
   it in `normalize_branch_type` / `KNOWN_BRANCH_TYPES`
   (`branchannouncement.py:39-57`). The branch documentation block
   (`branchannouncement.py:15-37`) gets a device example.
2. Add a fork constant in `yadacoin/core/chain.py` next to
   `KEL_BRANCH_TYPE_FORK` (`chain.py:148-150`) so the device type is rejected
   below the activation height; mirror the check in
   `transaction.py:1612-1620`.
3. Provisioning: the wallet's one-time master rotation signs the branch
   announcement committing the child `prerotated`/`twice_prerotated`
   addresses. Branch entries are off-chain, derived from the child seed.
   No extra fields on the relationship.
4. Verifier rule for device-signed operations: signer must belong to an
   active, unrevoked `device` branch of the identity at the height of the
   signature — reuse the "at block height" pattern from permits
   (`docs/token_design.md`). Tests: enrolled, revoked, wrong identity,
   pre-fork rejected.
5. **Cross-branch spending (DONE — identity-wide tree)**: outputs owned by
   any key in the identity tree (main KEL + all branches, any depth) are
   spendable by the live tip of any branch or the main tip; balance and UTXO
   selection walk the whole tree. Core helpers: `get_branch_tree_docs`,
   `branch_tree_addresses_from_docs`, `is_identity_tree_tip`; wiring in
   `get_kel_addresses`, `get_inception`, `get_kel_cross_key_auth`; tests in
   `tests/unittests/core/test_tree_spending.py`. Revoked-branch exclusion
   waits on the revocation mechanism.
6. **Revocation**: `RevocationAnnouncement` (`revocationannouncement.py`
   `RELATIONSHIP_KEY = "revocation"`) references a `grant_transaction_id`;
   that reference carries the revoked branch's transaction ID. Check
   revocations during sibling-branch spend validation. The revocation is
   signed by the identity's KEL and verified with the same issuer-to-KEL
   resolution. Effective from its inclusion block forward; a revoked branch's
   device signatures fail verification regardless of snapshots. Branches do
   not expire; revocation is the only invalidation.
7. Snapshot replay: the keymanager checks the chain for device-branch
   revocation before signing (startup and before each signature).
8. Hardware wallet BIP85: matching the existing `derive_secure_path`
   mechanism but deriving **child seeds**; the QR payload schema will differ
   from the current wallet QR and is deferred to the hardware-wallet work.
   Recorded here, implemented there.
9. **TPM disclosure UX** is deferred (mechanism not yet decided); the
   requirement that operators be told which binding backend is active and
   its risk is recorded in §3.2 and must land in the keymanager plugin.
10. Activation height for the `device` branch type is TBD — do not pick until
    release planning. Keep the fork constant named and gated so it can be set
    without code changes elsewhere.

---

## 7. Ordered Tasks

Order decided: **`keymanager` first**, then `secretvault`. Plugins are included
by default — add to `plugins.txt` and the always-enabled list in
`yadacoin/app.py:1299-1314` (`_plugin_enabled`). The plugin loader
(`app.py:1274-1297`) auto-discovers any package with `handlers.py` or
`__init__.py`.

1. **Add the `device` branch type + fork gate** (DONE): `BRANCH_TYPE_DEVICE`
   in `branchannouncement.py`, `is_device()`, `normalize_branch_type`
   accepts `device`; `CHAIN.KEL_BRANCH_DEVICE_FORK = 628000`;
   `transaction.py` rejects a `device` branch below the device
   fork; tests in `tests/unittests/core/test_branchannouncement.py` and
   `test_transaction.py`. Cross-branch spending and the revocation producer
   are still follow-ons.
2. **Shared seal module** — `yadacoin/core/kemenvelope.py` (DONE): hybrid
   X25519 + ML-KEM-768 + HKDF-SHA256 + AES-256-GCM wrap/unwrap, context as
   AAD, workspace tests in `tests/unittests/core/test_kemenvelope.py`.
   Note: `SessionCipher` keeps its own session-scoped HKDF labels (not
   refactored) — the envelope uses domain-separated labels so the two never
   collide.
3. **`keymanager` service + API** (DONE v1): `plugins/keymanager/` with
   `service.py` (identity resolution, sign/verify, generate-data-key,
   decrypt, generate-random, token mint/validate/revoke, policy hooks),
   `auth.py`, `handlers.py` (describe/keys/sign/verify/encrypt/decrypt/
   generate-data-key/generate-random/policy/rotate/tokens/revoke), snake_case,
   error taxonomy, minimal operator page + README;
   tests `plugins/keymanager/tests` (21). Registered in `app.py`
   `_plugin_enabled`, `plugins.txt`, `app.spec`, `operator/plugins.py`,
   `release.yml`, `docker-entrypoint.sh`. Policy persistence is done
   (`keymanager_policies`, narrowing `authorize()`). Not yet: `CreateKey`
   (identity inception is single-tenant/non-applicable in v1), real
   `RotateKey` wiring (rotation is coupled to mining).
4. **Device branch verifier** (option A) — the typed branch is
   added (task 1); still to do: cross-branch spending (sibling branches of
   one identity share a balance; `get_kel_addresses`/spend auth must resolve
   a device branch to its identity root) and the device-branch revocation
   verification in the spend path. Prerequisite for provisioning.
5. **Provisioning app** (QR ingest, device bind, sign, confirm-wait,
   zeroize), with TPM and VPS-wrap backends behind one interface — not started.
6. **`secretvault`** (DONE v1, Sia-only — no MongoDB): `plugins/secretvault/`
   with `service.py` (seal/open via `kemenvelope`, versions, tombstone,
   content-hash integrity), `sia.py` (private Sia object storage, own fixed
   App ID `yadacoin-secretvault-v1`, no share key; `list_objects` via
   `object_events`), `onboard.py`, `handlers.py`, operator page + README;
   tests `plugins/secretvault/tests` (30). Every version is one Sia object
   whose metadata carries the record (secret_id, version, owner, key_version,
   content_hash, anchor, tombstone); lookups list Sia objects and filter by
   metadata; the Sia app key is the bootstrap credential in config/env, not in
   the vault. Registered as default-enabled. Anchor record: new `secret` relationship
   (`SecretAnnouncement`) with fork gate `CHAIN.SECRET_ANNOUNCEMENT_FORK`
   (`628000`), built on put/delete and returned in responses; tests
   in `tests/unittests/core/test_secretannouncement.py`,
   `test_transaction.py`, `plugins/secretvault/tests`. Anchor publishing DONE:
   core helpers extracted from fileannouncement into
   `yadacoin/core/kelannouncement.py`; put/delete publish the anchor and return
   once visible in the mempool; chain-authoritative reads resolve anchors from
   blocks then mempool and fail closed. Broker access: read endpoints accept
   operator session or `secret_read` bearer token; writes remain operator-only.
   Not yet: rewrap-on-rotation, per-record ACLs.
7. **Docs**: operator guide for VPS vs TPM, threat model statement (metadata
   leakage, delete semantics, snapshot replay, root-equivalent recovery),
   AWS-KMS compatibility table (in `plugins/keymanager/README.md` v1),
   `plugin_release_manifest.md` entry.
8. **Audit pass**: invoke the `security-auditor` subagent on envelope, anchor
   validation, and provisioning one-time key handling before release.

---

## 8. Open Questions

- **Cross-branch spending rule** (DECIDED): identity-wide tree — whole tree,
  any depth, any branch type, one balance, any key can spend; implemented.
- **Device branch revocation shape**: using `RevocationAnnouncement`'s
  existing transaction-ID reference is the current direction; confirm the
  branch-root ID is accepted by the same validator.
- **BIP85 path scheme and QR schema**: match `derive_secure_path`
  (`keyrotation.py:197`) for deriving child seeds; the output schema differs
  from the current QR payload. Deferred to the hardware-wallet work.
- **TPM disclosure UX**: exact text/state telling an operator which backend
  is active, the risks, and how to upgrade — requirement recorded, mechanism
  deferred to the keymanager plugin.
- Activation height for the `device` branch fork constant: TBD (release
  planning), keep it named and gated.
- **Data-key derivation domain**: exact HKDF label/inputs for
  `GenerateDataKey` (`yada/data-key/v1` + key id + version + context) and
  whether the plaintext DEK is deterministic-derivable or fresh-random per
  call; confirm both output forms (`plaintext` + wrapped `ciphertext_blob`).
- **Key policy model**: per-key policy document shape and where it is stored
  (Mongo vs chain reference), and how device-branch authority is expressed
  as policy grants. Deferred — `authorize()` hook is the seam.
- **Sign payload schema**: raw digest vs typed payload + context allowlist;
  decide before exposing any HTTP endpoint.
- **Revocation timing** (DECIDED): there is no local "disabled" state;
  revocation is effective only when the `RevocationAnnouncement` is in the
  mempool or on chain. Main-KEL keys retire only by node-driven rotation.
  Open: what `Verify` accepts for a version while a rotation is pending.
- **Secret anchor format** (DECIDED): new `secret` relationship type
  (`SecretAnnouncement`), not `FileAnnouncement` `type: "secret"` — the file
  preimage does not cover `extra_fields`. Done; chain broadcast still to come.
- **Sia onboarding for the vault** (DONE): own App ID
  (`yadacoin-secretvault-v1`), `plugins/secretvault/onboard.py`, config keys
  `sia_app_key` / `sia_indexer_url` (top level, same as planner) with
  `SECRETVAULT_SIA_*` env fallbacks.

---

## 9. Constraints (do not violate)

- No secret material in logs, config, crash dumps, or HTTP responses.
- One-time provisioning key must not be persisted and must be wiped only after
  confirmed inclusion.
- No generic derive or sign-anything API without an allowlist.
- Do not change `derive_secure_path` semantics without a versioned path.
- Do not add Sia or any blob store to `keymanager`.
- Hash ciphertext, never plaintext, for anchors.
- Consensus-affecting changes require a fork constant in `chain.py` and tests
  for reorg rollback.
