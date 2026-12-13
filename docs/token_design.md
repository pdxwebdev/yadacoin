## Latest token decisions

- Permits only; no approve/transfer_from/allowance.
- Permits are one-time, nonce monotonic per `(token_id, owner)`, expiry is a
  block height, signature is domain-separated ML-DSA-65.
- Creator is issuer, optional minter, issuer/minter pause, recipient must have a
  KEL inception, hard supply cap, batch/size limits, fee priority.
- Tokens are generic; there is no bridge/wrapped token type. Bridge or wrapped
  assets are ordinary tokens whose trust model is external to the protocol.
  Protocol-level escrow/bridge machinery is deferred and can be added later.
- No mandatory verifier claims for token operations at launch.


## Approval removal — permits only

**Latest decision:** `approve`, `transfer_from` and all allowance state are
removed. They are replaced by owner-signed permits. The older approval
sections in this document are historical and must not be implemented.

Permit payload:

```
{"permit": {
  "version": 1,
  "domain": "yadacoin/token-permit/v1",
  "token_id": "<create txn id>",
  "owner": "<yada1 owner address>",
  "spender": "<spender address>",
  "value": "<canonical integer string>",
  "nonce": <positive int>,
  "expires_at_block": <block height>
}, "signature": "<ML-DSA-65 signature by owner>"}
```

Rules:

- The owner signs the canonical permit bytes with ML-DSA-65. The permit carries
  the owner public key; the verifier hashes it to the owner `yada1` address.
- The spender submits the permit with a `transfer_with_permit` operation.
  Transfers in that operation must total at most `value`.
- `expires_at_block` is a block height, not wall-clock time. Expired permits
  are rejected.
- The nonce is monotonic per `(token_id, owner)`; a used or lower nonce is
  rejected. There is no allowance storage.
- Permits are one-time authorizations. A partial transfer consumes the whole
  permit; issue a new permit for more.
- No `approve` or `transfer_from` operation, no allowance events, no allowance
  fields in token state.

# YadaCoin Custom Tokens — Implementation Design

Status: ready for orchestrator intake.
Branch base: `feat/custom-tokens` (branched from `master` @ `7d98dbd7`).
Companion doc: `docs/custom_tokens_plan.md` (design rationale and open decisions).
This document is the implementation contract. Where the two disagree, this document wins.

All line references are against `master` @ `7d98dbd7`. They drift; treat them as hints and re-locate by symbol name.

---

## 0. Orchestrator instructions

Read order: Sections 1–6 (what we are building), 8 (state and storage), 9–11 (consensus, block template, reorg), 12 (fork activation), 14 (test plan), 15 (task list).

Ground rules:
- Do not change `Output` hashing, `get_output_hashes`, or the value conservation equation. Tokens do not become native outputs.
- Do not add a general contract VM. Fixed-schema operations only.
- All token amounts are integers. No floats anywhere in the token path, including test fixtures and API responses (serialize as decimal strings).
- Every consensus-affecting change is gated on `CHAIN.TOKEN_OPERATIONS_FORK`.
- Token state is derived from `token_events` at inclusion time. It is never recomputed from `relationship` on disk (takedown can clear it).
- Each task in Section 15 ends with passing unit tests, not manual verification.

Merge model for the feature branch: one merge from `master` before the first task, then small PRs per milestone (`M1`, `M2a`, `M2b`, …). Takedown, keyeventlog, and block-template files are the conflict hotspots; take `master` whenever those conflict unless the change is consensus-critical.

---

## 1. Goal and non-goals

Goal: ERC20-style fungible tokens on YadaCoin, usable for a wrapped bridged asset, without touching UTXO outputs.

In scope:
- `create`, `transfer`, `approve`, `transfer_from`, `mint`, `burn`, `pause`, `unpause`.
- Token balances and allowances keyed by KEL inception tag.
- Fork-gated activation.
- Rollback on reorg.

Out of scope for v1:
- Native multi-asset outputs (change `get_output_hashes` format).
- General contracts, loops, or storage opcodes.
- Off-chain permits. Signed off-chain approvals are replaced by `approve`.
- Bridge adapter implementation (Section 13). Only the mint path needed by the bridge is in v1.
- Non-fungible tokens.

---

## 2. Confirmed decisions

1. **Option A**: account-style token ledger inside typed `relationship` entries. UTXO stays YDA-only.
2. **Every token op is two KEL entries**: one unconfirmed entry carrying the `TokenOperation` relationship, then one confirming entry (pure rotation, no relationship). The op takes effect when the confirming entry is included.
3. **Non-KEL addresses are excluded** from tokens entirely. Recipients must have an on-chain KEL inception.
4. **Fees are optional**, exactly as for KEL entries today. No new fee rule in v1.
5. **Block cap governs inclusion.** 1000 txns per block after `DYNAMIC_NODES_FORK`, enforced in `block.py` ~L1676. Pair-aware selection required (Section 11).
6. **Drivers consume the pair atomically** or the block excludes both. Partial inclusion is not an acceptable state.
7. **Single-transaction migration is expected later.** Keep pairing and apply-on-confirm logic in one module.

## 3. Fixed invariants

1. Every token op's acting identity is a KEL inception. The KEL entry is signed by that identity's current key (`transaction.py` `verify_signature`, secp256k1 / coincurve).
2. The token ledger's `account` key is the inception `public_key_hash`, not the current key and not a plain address.
3. A reorg reverses token state exactly to the fork point. `insert_block` deletes blocks at `index >= block.index`; token reversal happens there, before the delete.
4. Two ops from the same tip cannot both apply. Slot uniqueness (`TRANSACTION.is_kel_slot_scoped`, `is_kel_slot_taken`, enforced from `KEL_UNIQUE_SLOT_FORK = 625000`) already prevents this on-chain. Below that fork, token ops must not be activated.
5. Takedown never clears a token op. `_apply_content_takedowns` is not extended to token relationships.

## 4. The transaction payload

Relationship shape (unchanged hashing rules apply; `relationship_hash` commits to `relationship` when version >= 7, see `transaction.py` ~L1260):

```json
{
  "token": {
    "op": "transfer",
    "token_id": "<hex tx sig of the create op>",
    "transfers": [{"to": "<inception pkh>", "amount": "12345"}]
  }
}
```

`TokenOperation` is the single top-level class for all ops. One `RELATIONSHIP_KEY` (`"token"`), one `__init__` dispatching on `op`.

### 4.1 Encoding rules

- `amount`, `max_supply`, `value`: decimal strings, parsed to Python `int`, range `[0, 2**128 - 1]`. Reject floats, floats in JSON, and non-canonical strings (leading zeros, `+`).
- Reject unknown ops and unknown fields at parse time. No forward-compatibility in v1.
- `to` / `owner` / `spender` are inception `public_key_hash` strings. Validate with `Config().address_is_valid` and require an on-chain inception (Section 6.4).
- `token_id` is a 64-hex char transaction id of the `create` op.
- `batched` ops (`transfer`) cap at `MAX_TOKEN_TRANSFERS_PER_ENTRY = 32`. Enforce before hashing.
- `RELATIONSHIP_MAX_SIZE` (20480 bytes) still applies. With 32 transfers, worst case ~2 KB, well under the cap.

### 4.2 Op semantics

| op | Acting identity | Required fields | Effect on confirm
|---|---|---|---|
| `create` | any KEL identity | `name`, `symbol`, `decimals` (0–18), optional `max_supply`, `minter` (KEL inception pkh), `paused` | creates `tokens` row; `token_id` = this txn's id |
| `transfer` | holder | `token_id`, `transfers[]` | moves balances |
| `approve` | holder | `token_id`, `spender`, `value` | sets `allowance[token_id][holder][spender] = value` |
| `transfer_from` | spender | `token_id`, `owner`, `transfers[]` | moves balance `owner -> transfers`, decrements allowance |
| `mint` | minter only | `token_id`, `to`, `amount` | mints, bounded by `max_supply` |
| `burn` | holder | `token_id`, `amount` | reduces balance and total supply |
| `pause` / `unpause` | issuer (or `minter` if unset) | `token_id` | sets `paused` |

Rules:
- All balances checked against `transfers` sum, integer.
- `approve` stores the literal value. `uint128` max means "do not decrement on `transfer_from`".
- If `allowance < total` on `transfer_from`, the op is invalid; no partial fills.
- Non-issuer `mint` or `pause` by anyone else is invalid. `create` has no `token_id`.
- All ops require version >= 7.
- Every op is an unconfirmed KEL entry. It must pass KEL verification rules.

### 4.3 Canonical serialization

Only `Transaction.to_dict()` output is hashed by the protocol. `TokenOperation.to_string()` must be a deterministic concatenation used only for the relationship preimage. Keep it minimal: concatenate fixed-order, length-prefixed integer strings. Do **not** use JSON and do not sort keys at runtime.

---

## 5. Module layout

New file: `yadacoin/core/tokenoperation.py`

Contents:

```
class TokenOperationException(Exception)
class TokenOperation:
    RELATIONSHIP_KEY = "token"
    OPS = frozenset({"create","transfer","approve","transfer_from","mint","burn","pause","unpause"})
    def __init__(self, op, **kwargs)
    @staticmethod from_dict(data: dict) -> TokenOperation
    @staticmethod from_relationship(relationship: dict) -> TokenOperation
    def to_dict(self) -> dict
    def to_string(self) -> str            # hash preimage
    def validate_structure(self)           # no DB access, pure
class TokenLedger:                       # pure functions over a Storage adapter
    @staticmethod apply(op, block_index, txn_id) -> list[TokenEvent]
    @staticmethod reverse(events)         # exact inverse, in reverse order
class TokenStorage:                      # mongo thin wrapper
    async def apply(events)
    async def reverse(events)
    async def balance_of(token_id, account)
    async def allowance_of(token_id, owner, spender)
    async def token_exists(token_id) / get_token(token_id)
    async def has_onchain_inception(inception_pkh) -> bool
```

Rollback lives in `consensus.insert_block` next to the existing `blocks.delete_many({"index": {"$gte": block.index}})` (`consensus.py` ~L798). Mirror the `KeyEventLog.clear_output_tags_for_reorg` call pattern: call it *before* the delete, reverse events with `index >= block.index` ordered by `index DESC, seq DESC`.

Do not hook takedown. Do not hook `Block.save`. Do not recompute from `relationship` on disk.

---

## 6. Consensus integration

### 6.1 `Transaction` wiring

`transaction.py` changes, in order of appearance:

1. `__init__` relationship dispatch (~L200-345): add `TokenOperation` dispatch next to `ContentTakedownAnnouncement`. Unparseable token relationships must raise, not pass through, — tokens must never be silently dropped.
2. `verify()` signature: add `check_token_ops=False` flag, threaded from `block.py` alongside `check_content_takedown`.
3. `generate_hash` / `relationship_hash`: unchanged. Token relationships are version-7 and commit through the existing path (~L1217).
4. `to_dict()` relationship wrap list (~L2640): add `TokenOperation` → `{"token": ...}`.
5. `TransactionConsts`: no new constant needed. `RELATIONSHIP_MAX_SIZE` is reused.
6. No change to `get_output_hashes`, `verify()` value equation, or `Input`/`Output`.

### 6.2 `_apply_token_operations` (new hook in `consensus.py`)

Called after `self.mongo.async_db.blocks.insert_one(...)`, alongside `_apply_content_takedowns` (~L846):

```
if block.index >= CHAIN.TOKEN_OPERATIONS_FORK:
    await self._apply_token_operations(block)
```

For each txn in `block.transactions` in order:
1. Skip if relationship is not `TokenOperation`.
2. Skip unless this txn is a **confirming** KEL entry whose pair is an unconfirmed entry in the same block (`classify_key_event_flag` from `keyeventlog.py`). The pair logic is the only place that knows both halves are present; do not duplicate it in the hook. Encapsulate in `TokenLedger.pair_and_select(block.transactions)`.
3. For each pair, build `TokenOperation` from the unconfirmed entry, check `version >= 7`, then `TokenLedger.apply` with `block_index` and `txn_id`.
4. Write `token_events` rows with `(token_id, block_index, txn_id, seq, op, account, delta_balance, delta_allowance, ...)`. `events` rows plus `token_balances`/`token_allowances` deltas are written in one transaction if the deployment runs replica-set transactions; otherwise idempotent upserts keyed by `(txn_id, seq)` make replay safe. **Decision for orchestrator**: match existing patterns in `mongo.py`; if no multi-document transactions exist there, use idempotent upserts.

### 6.3 Ordering within a block

KEL `select_kel_chains_for_block` already enforces root-first ordering and prefix truncation. Token ops inherit that order. Do not re-sort in the hook. `token_events.seq` is the index within the txn's `transfers[]` plus a block-level monotonic counter for rollback.

### 6.4 Validation in `Transaction.verify()`

New flag `check_token_ops`, default False. When true, run, in this order:

1. `self.version >= 7`, else `InvalidTransactionException`.
2. `relationship` is `TokenOperation`, else pass (not a token op).
3. `validate_structure()` (no DB).
4. Acting identity resolution: `self.prev_public_key_hash` must map to an on-chain KEL inception. Reuse `KeyEventLog` lookup path used by spend authorization. Reject if the actor has no inception.
5. Recipient / owner / spender resolution for `transfer`, `mint` (`to`), `approve` (`spender`), `transfer_from` (`owner`): each must have an on-chain inception. Plain addresses are rejected. Query `key_event_log` for the earliest on-chain entry with `inception_public_key_hash == target` (or the existing helper used by `inception_for_address`).
6. Balance / allowance / supply checks against `tokens`, `token_balances`, `token_allowances`, using a consistent snapshot of the state **before** this block plus prior ops in this block (pass a mutable per-block overlay from `block.py`; identical pattern to in-block KEL tagging). If a block overlay is impractical for the first milestone, apply sequentially and keep the block-scoped overlay in `Block.verify` only.
7. `mint`: `total_supply + amount <= max_supply` unless `max_supply` is absent. `minter` must equal the acting inception.
8. `burn`: balance sufficient; reduce `total_supply`.
9. `pause`/`unpause`: actor is issuer (the `create` op author) or `minter` if set.
10. `paused` blocks `transfer`, `transfer_from`, `mint`, `burn`. `approve` stays allowed.

Raise `TokenOperationException(message, txn=self)` for all failures; subclass `KELException` only if you want it logged by the KEL path. Do not reuse takedown exceptions.

### 6.5 Read path

Add `TokenLedger` helpers only. No HTTP in `core/`. UI reads come from a new HTTP surface (Section 12) reading `token_balances` / `token_events` directly or through `GraphUtils`-style helpers. Keep in mind `graphData` is separate and must not be the only source of truth.

---

## 7. Mongo collections (in `mongo.py`, next to existing index defs ~L223-620)

| Collection | Key | Notable indexes |
|---|---|---|
| `tokens` | `token_id` | unique `token_id` |
| `token_balances` | `(token_id, account)` | unique compound |
| `token_allowances` | `(token_id, owner, spender)` | unique compound |
| `token_events` | `(txn_id, seq)` | `token_id`+`block_index`, `account`+`block_index`, unique `(txn_id, seq)` |

`token_id` is a string (64 hex). `account` is the inception `public_key_hash` string. All amounts are stored as `Decimal128` or as int64-safe decimal strings — pick strings in v1 (matches output encoding).

Reorg reversal: `reverse_events(events)` applies inverse deltas in reverse `(block_index, seq)` order. `_apply_content_takedowns` must never touch these collections.

---

## 8. KEL pairing and block template

Token op = unconfirmed entry + confirming entry. Wallets must broadcast both together. Template selection breaks this today.

Required changes in `block.py`:

1. **Before the `miner_transactions.find(...).limit(1000)` fetch** (~L270-285):
   - Load *all* KEL-carrying candidate pairs, not just 1000.
   - Rank candidate units (regular txns individually, KEL pairs as one unit) by pair fee, sum, descending, then `time` ascending.
   - Take the top N pairs that fit the cap, then backfill with single non-KEL transactions by fee.
   - Both members of a pair must land in the block or neither does.
2. `select_kel_chains_for_block` already defers a partial or over-cap chain instead of discarding (`_defer`). Keep that. Change only the pre-selection cut so pairs survive to it.
3. **Do not** extend `_discard` to delete token pairs. A lone unconfirmed token entry whose confirming half is missing must be deferred, not deleted, with an expiry (default 10 blocks) tracked in `miner_transactions` via the existing mempool expiry mechanism if present; otherwise add `token_op_first_seen` and purge by age in `clean_*_mempool` routines.
4. Capacity: 1000 txn cap ⇒ 500 pairs max per block. Document this.

`verify_kel_step` already enforces KEL chain legality. Do not duplicate KEL validation in token code. `select_kel_chains_for_block` stamps inception/counter on accepted entries; reuse those fields.

**Confirm before M1**: which entry carries the user-facing fee and which carries the KEL rotation commitments (unconfirmed can carry a fee; the confirming entry can also carry one). Until this is answered, implement pair ranking using the sum of both, which is order-independent.

---

## 9. Reorgs and fork boundary

`insert_block` (`consensus.py` ~L788): before `blocks.delete_many({"index": {"$gte": block.index}})`:

1. `events = db.token_events.find({"block_index": {"$gte": block.index}}).sort([("block_index", -1), ("seq", -1)])`
2. Apply inverse deltas to `token_balances` / `token_allowances` / `tokens`.
3. `delete_many(token_events, {"block_index": {"$gte": block.index}})`

For competing forks during sync (`extra_blocks`), token state must be computed against the parent state. `Transaction.verify` already accepts `extra_blocks`; the token check must use the same overlay. Simplest correct approach for v1:

- `TokenStorage.snapshot()` returns an object capturing `tokens`, `token_balances`, `token_allowances` at a fixed `min_index` into a temp set of dicts.
- Overlay only the token deltas of `extra_blocks` onto the snapshot for verification.
- On accept, write events; on reject, drop the overlay.

Do not attempt in-place reversal across extra-block candidates. Reject-with-discard is sufficient.

---

## 10. Fork activation

Add to `chain.py` near the other fork constants:

```python
TOKEN_OPERATIONS_FORK = 0  # placeholder; set before release
```

Activation rules:

- Below the fork: token `relationship` payloads are rejected by `validate_transactions` and the block cap path; `check_token_ops` is not called; takedown logic unchanged; wallets display a clear "fork not active" error.
- At and above: enforcement as in Section 6.
- Genesis tokens: none. The first `create` defines its own token.
- Migration: no state migration; collections are empty until activation.
- Mainnet height must be chosen before the feature-branch merge; use the highest existing fork constant + 1000 as a placeholder, then the node operator council sets the real height.
- Because takedown can clear `relationship`, `token_events` is authoritative. Never derive token state by re-scanning blocks after a takedown.

---

## 11. HTTP, CLI, and wallet

HTTP (new small plugin, not core): `plugins/tokenapi/handlers.py` following the plugin model in `yadacoin/app.py` (`_load_plugin_handlers`, `HANDLERS` list). Endpoints (read-only GET):

- `/token/v1/list`
- `/token/v1/info?token_id=`
- `/token/v1/balance?inception=`
- `/token/v1/allowance?token_id=&owner=&spender=`
- `/token/v1/history?token_id=&account=`

All responses use string amounts and inception pkh accounts. No signing endpoints in the plugin.

CLI (`cli/`): commands under a new `token` group following `cli/EXAMPLES.md`:

- `token create --symbol XXX --name ... --decimals 8 [--max-supply N] [--minter <pkh>]`
- `token transfer --token-id ... --to pkh --amount N`
- `token approve --token-id ... --spender pkh --value N`
- `token transfer-from --token-id ... --owner pkh --to pkh --amount N`
- `token balance --token-id ... [--account pkh]`
- `token mint`, `token burn`, `token pause`, `token unpause`

Each op builds the unconfirmed + confirming pair, signs both with the local keystore, and broadcasts both. Wallet backup tooling must warn that each op consumes two prerotated keys.

Client wallet (`static/`) out of scope for v1. The CLI is the reference implementation of pair broadcast.

---

## 12. Testing plan

Unit (`tests/unittests/core/`):
- `test_tokenoperation.py`: op round-trip, canonical string, invalid amounts, unknown op, size cap.
- `test_token_ledger.py`: `create`/`transfer`/`approve`/`transfer_from`/`mint`/`burn`/`pause` effects, uint128-max allowance, overspend rejection, max_supply overflow, paused rejection.
- `test_token_rollback.py`: build a block with 2 ops, apply, reorg to before it, assert balances and allowances are restored exactly.
- `test_token_pairing.py`: unconfirmed without confirming is rejected from state; confirming-without-root is rejected; both in one block apply once.
- `test_token_mempool.py`: two ops on the same tip are rejected; chaining via mempool works; `select_kel_chains_for_block` keeps both entries of a pair above the cap cut.
- `test_token_kel.py`: token op must be KEL-signed; non-KEL actor rejected; `transfer` to plain address rejected; inception resolution for actor and recipient.

Block tests (`test_block.py`):
- fork boundary: block at `FORK - 1` with a token op is rejected; at `FORK` accepted.
- 1001-txn block with embedded token pairs under cap: must not split a pair.
- Takedown on the confirming entry does not erase token state (state survives).

Integration (`tests/simulator/`): two-node devnet run issuing and transferring a token across a reorg. Run before activation rehearsal.

Target: 100% branch coverage on `tokenoperation.py` and the new `consensus._apply_token_operations`, matching the existing `test_contenttakedown.py` standard.

---

## 13. Bridge (post-v1, not blocking v1)

Mint requires a bridge attestation bound to `burn` on the source chain. Attestation = M-of-N dynamic-node signatures over `{source_chain, source_tx_id, token_id, amount, recipient_inception_pkh}`. Store `attested_burns` collection with unique `source_tx_id`. Reject replays. The attestation rides inside the `mint` op's relationship as `attestation: {sigset, signers[], source_tx_id, source_chain}` so it is committed by the relationship hash and needs no new signature scheme. A burn on YadaCoin is the reverse release condition. This section exists so that v1's `mint` op can carry the attestation field without a second hard fork.

## 14. Risks and required decisions

| # | Item | Needed by | Owner |
|---|---|---|---|
| R1 | Takedown exemption for token KEL entries — **resolved: exempt**; no automatic takedown, no cascading token-state deletion, issuer pause only | M2 | consensus |
| R2 | Pair ranking: sum vs minimum fee | M2 block template change | consensus |
| R3 | Fee placement on the two entries (both? root only?) | M1 report | consensus |
| R4 | Current chain tip and the real `TOKEN_OPERATIONS_FORK` height | M6 | release |
| R5 | Max transfers per op (32 proposed), `symbol` length | M1 | product |
| R6 | Lone-entry expiry length (10 blocks proposed) | M2 | consensus |
| R7 | Whether `pair` ranking must also be applied to coinbase/payout templates | M2 | miner template |
| R8 | Replica-set transactions availability for atomic state apply (if absent, idempotent upserts) | M2 | ops |

Accepted risks (documented, no action): allowance overwrite race, per-identity sequential throughput, two prerotated keys per op, 1000-txn block cap.

---

## 15. Task breakdown

Dependency-ordered. Each task lists its exit test.

**M1 — Schema and parse (no consensus)**
1. `core/tokenoperation.py` skeleton: ops, validation, `to_dict`/`to_string`, `TokenLedger` interface with an in-memory implementation for tests. Exit: unit tests for parse/validate pass.
2. Wire `TokenOperation` into `Transaction.__init__`, `to_dict`, `generate_hash` dependency (verify hash stability), `RELATIONSHIP_MAX_SIZE` untouched. Exit: `test_transaction.py` unchanged, new round-trip tests pass.
3. `CHAIN.TOKEN_OPERATIONS_FORK = 0` placeholder and `Transaction.verify(..., check_token_ops=False)` parameter, not yet called. Exit: all existing tests pass.

**M1 done exit**: ledger unit-tested in memory; no block changes.

**M2 — State, consensus, and block**
4. Mongo collections + indexes in `mongo.py` (`tokens`, `token_balances`, `token_allowances`, `token_events`). Exit: index creation test.
5. `TokenStorage` mongo implementation + `TokenLedger.apply/reverse`. Exit: unit tests.
6. `token_events` write inside `consensus.insert_block` gated on fork; reorg reversal before the blocks delete. Exit: `test_token_rollback.py` passes.
7. `verify()` token checks + `check_token_ops=True` wired through `block.py` (`validate_transactions`, `verify`), behind the fork. Exit: fork-boundary test passes.
8. Pair-aware selection in `block.py` (R2 decision applied). Single-block test: cap split never breaks a pair. Exit: `test_block.py` extended tests pass.
9. KEL pair helper: select/verify pair as one unit; use it in `Transaction.verify` and the hook. Exit: unit tests.
10. Fork constant set to real height in config; deploy behind regtest + testnet. Exit: full simulator run green.

**M3 — Surface**
11. Read-only HTTP plugin `tokenapi` + CLI read commands. Exit: handler tests.
12. CLI wallet write commands: build pair, sign, broadcast. Exit: unit test with mocked network; manual devnet test.
13. Docs: `docs/protocol_tokens.md`, CLI README update, fork activation note for operators.

**M4 — Bridge groundwork (not in v1 release)**
14. `attestation` field on `mint` op; `attested_burns` collection; verifier skeleton. Not activated.

**Merge order**: M1 in one PR, M2 as 4–6 PRs (4+5, 6, 7, 8+9, 10), M3 separate. Do not mix M2 consensus changes with M3 surface changes.

**Branch hygiene**: rebase `feat/custom-tokens` onto `master` before each milestone PR. Never force-push `master`. Tag `token-m2-freeze` at the consensus freeze before M2 review.

---

## 16. What an orchestrator must not do

- Do not change `get_output_hashes`, the value equation, or `Output`.
- Do not let a partial pair confirm.
- Do not recompute token state by scanning blocks on every startup; use `token_events` and the documented reverse pass only on reorg.
- Do not extend takedown operations to token ops.
- Do not activate mainnet without R1–R8 closed and a security review.
