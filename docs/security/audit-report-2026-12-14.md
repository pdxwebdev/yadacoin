# YadaCoin Quadruple Security Audit Report

Date: 2026-12-14
Scope commit: `7a00670f` on `feat/quadruple-implementation`
Worktree: `/home/t/yadacoin-triple-implementation`

## Result

Automated consensus/cryptography gates pass. The build is **not approved for
mainnet activation** until the high-severity plugin and hardware-key findings
are closed, and the dependency/formal/hardware checks listed as gaps are run.

## Evidence

| Check | Command | Result |
|---|---|---|
| Core coverage | `scripts/security_audit.sh --full` | 3,188 passed, `yadacoin.core` 100% |
| Full unit suite | same | 3,568 passed |
| Integration scenarios | same | 29 passed, 5 skipped |
| Security property tests | `pytest tests/security` | 3 passed |
| Live regnet | `YADA_REGNET=1 pytest tests/integration/regnet` | 2 passed, 3 skipped |
| Live four-node soak | earlier run | 80 blocks, converged 624507, PQ tip |
| Token activity | four-node soak test | v8 token create applied on all four nodes |

Static analysis found only hygiene warnings (unused locals/f-strings) in
`block.py`, `transaction.py`, `transactionutils.py`, `miningpool.py`,
`mongo.py`, `console.py`, `keyrotation.py`, and `tcpsocket/node.py`.

## Findings

### SEC-001 High — Production mining fixes exist only in the ignored plugin copy

`plugins/nodeapi/node.py` is a separate, gitignored repository and currently has
uncommitted changes (`git status`: `M node.py`). They are required for v8
regnet operation:

- refresh `LatestBlock` and the block factory before signing;
- rebuild on transient `FatalKeyEventException`;
- delete mined transactions from `miner_transactions`;
- apply token state for locally mined blocks;
- reject empty-hash blocks from the inbound stream.

Without upstreaming these changes, a released node can re-mine a stale template,
re-include a token transaction, or diverge from peers. **Fix:** land the plugin
commit in the nodeapi repository and pin it in the deployment manifest.

### SEC-002 High — Hardware wallet private-key export

The hardware POC exports the expanded 4,032-byte ML-DSA private key (and prints
it in the host POC). This defeats device key protection: a compromised host,
camera capture, or QR frame replay can copy the key. **Fix:** device-side
ML-DSA signing; provision only public key, `yada1` address, and precommitments.
If export remains for low-value provisioning, encrypt to an ephemeral host key,
require physical confirmation, zeroize, and never log.

### SEC-003 Medium — PQ derivation is custom, not BIP-standard

ML-DSA seeds are derived with HKDF-SHA256 and domain-separated salts/info
(`yadacoin-pq-v1`, `yadacoin/mldsa-65/v1`, `yadacoin-pq-kel-v1`). The primitives
are standard; the HD composition is project-specific. One seed controls both
secp and PQ keys, and the second factor is a pepper, not a BIP39 passphrase.
**Fix:** document and version the derivation, keep cross-language vectors, and
migrate to a standardized PQ HD scheme if one is adopted.

### SEC-004 Medium — Automated assurance is still shallow

`tests/security` covers domain separation and key/address shape only. There are
no Hypothesis stateful chain tests, Atheris fuzz targets, or differential
Python/JS/C ML-DSA fuzzers in-tree. No TLA+/Tamarin models are present. These
are required to find interleaving bugs such as the token double-inclusion and
empty-hash sync issues already found manually.

### SEC-005 Medium — Dependency and static security tools not run

`bandit`, `semgrep`, and `pip-audit` are not installed in the audit environment;
the script reports them as skipped. No SBOM, OSV scan, or npm audit evidence is
attached. Run these in a dedicated CI image before release.

### SEC-006 Low — Token recipient check is skipped when the DB lacks `blocks`

`TokenState._validate_recipients` returns early if the database object has no
`blocks` attribute. Production Mongo always has it, and unit FakeDBs rely on the
skip, but this is a fragile fail-open shape. **Fix:** require an explicit
`hermetic=True` test flag instead of duck-typing.

### SEC-007 Low — Takedown exemption recognizes only dict token relationships

`_apply_content_takedowns` exempts token carriers when the stored relationship is
a dict containing `token`. Serialized blocks use this shape, but an object or
alternate encoding would bypass the exemption. **Fix:** normalize the
relationship and assert the serialized form in tests.

### SEC-008 Low — Lint hygiene

Unused variables and f-strings without placeholders remain in core and
tcpsocket code. Not directly exploitable, but they reduce review signal.

## Verified properties

- v8 transaction signatures authorize all inputs; no per-input signatures exist.
- Foreign signers and substituted rotation keys are rejected.
- Parent PQ tips reject secp KEL entries and secp precommitments.
- Empty-hash blocks are rejected before consensus/chain persistence.
- Token permits are one-time, nonce-scoped, expiry-bounded, and ML-DSA signed.
- Token recipients require an on-chain KEL inception.
- Token carriers are excluded from automatic content takedowns.
- v7 secp transactions remain accepted; v8 coinbase/block signatures are PQ.
- Four-node TCP convergence works across activation with token activity.

## Skips and residual risk

- Independent human/third-party audit: not performed.
- 24-hour sustained soak: not performed.
- Public testnet activation: not performed.
- Hardware camera/device-signing HIL: not performed; board/toolchain unavailable.
- Formal models and differential fuzzers: not implemented.
- `bandit`, `semgrep`, `pip-audit`, npm/OSV, SBOM: skipped (tools unavailable).

## Recommendation

Do not activate on mainnet yet. Close SEC-001 and SEC-002, add the automated
assurance from SEC-004/SEC-005, complete a 24h soak, and run the public testnet
rehearsal. The current PQ/KEL/token consensus implementation itself has strong
unit, integration, coverage, and four-node regnet evidence.
