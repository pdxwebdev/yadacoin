# Custom Tokens and Token Wrapping on YadaCoin (Planning Draft)

Status: draft for discussion. No code changed yet.
Branch: `feat/custom-tokens` (worktree at `/home/t/yadacoin-custom-tokens`, based on `master` @ 7d98dbd7).

## 1. Goal

Add ERC20-style fungible tokens to YadaCoin, a UTXO chain, so that wrapped assets
(e.g. a bridged representation of an external asset) can be issued and transferred on-chain.

Assumed meaning of "token wrapping": lock an external asset on its home chain, mint an
equal amount of a YadaCoin-side token, and burn the token to release the external asset.
If you meant wrapping YDA itself into a token, sections 4 and 6 still apply but section 5 is unnecessary.

Requirement: every token operation is a key event log (KEL) entry of the acting identity.

## 2. Constraints found in the current code

| Area | Current behaviour | Implication |
|---|---|---|
| Output model | `Output(to, value)` only (`yadacoin/core/transaction.py` ~L2720). No asset field. | Tokens cannot be native outputs without a consensus change. |
| Output hashing | `get_output_hashes()` (~L1435) hashes `to + value` only. | Any new output field changes the signed hash and must be fork-gated. |
| Inputs | `Input.id` is a whole transaction id. Verify sums **all** outputs in the referenced txn owned by the spender (~L1100-1140). | A txn-level input cannot spend one output and leave another. |
| Value conservation | `sum(inputs) == sum(outputs) + fee` on floats (~L1150-1210). | Token amounts need integer base units and must not go through this path. |
| Balances | Scan of blocks for `outputs.to == address` minus spent (`blockchainutils.py` `get_final_balance` ~L882, `_fetch_received_outputs` ~L1974, wallet caches ~L677-860). | No token index exists. A new one is needed. |
| Smart contracts | Removed at `SMART_CONTRACT_REMOVAL_FORK = 593600`. `contracts/wrappedtoken.py` is commented out ("attack surface reduction"). | No VM. Fixed-schema operations only. Do not revive the disabled wrapped-token contract as-is. |
| Typed relationships | `NodeAnnouncement`, `ContentTakedownAnnouncement`, etc. Dispatch in `Transaction.__init__`, `verify()`, `generate_hash()`, `to_dict()`. Fork-gated via `CHAIN.*_FORK`. | Proven way to add a protocol operation. |
| KEL entries | A KEL entry is a txn with `public_key_hash`, `prerotated_key_hash`, `twice_prerotated_key_hash`, `prev_public_key_hash`. Signed by the current key (`verify()` checks `public_key` matches `public_key_hash`). Each entry reveals the next key. | Token ops inherit one-time-key rotation, ordering, and identity. See section 3. |
| KEL relationship rules | Inception and confirming entries must have no relationship, except recovers and identity-announcement inceptions. Unconfirmed entries may carry a relationship (`keyeventlog.py` `KeyEvent.verify_inception`, `verify_confirming`, `verify_unconfirmed`). | Token ops must be unconfirmed KEL entries. Their rule set must be added for the token relationship. |
| KEL slot uniqueness | One entry per `(public_key_hash, prev_public_key_hash)` (`transaction.py` `is_kel_slot_scoped`, `is_kel_slot_taken`). Enforced from `KEL_UNIQUE_SLOT_FORK = 625000` (`chain.py`). | A KEL tip accepts one child. This is the natural ordering and replay guard for token ops. |
| KEL output rules | Key event txns may not send to their own `public_key_hash` (`KELSelfSendException`). Spend completeness is enforced before `KEL_CROSS_KEY_SPENDING_FORK = 599000`. | Token op outputs must send change to a new key, not the sender's current key. |
| Reorg | `consensus.py` `insert_block` deletes blocks at `index >= block.index` (~L798). Derived KEL output tags are cleared first via `KeyEventLog.clear_output_tags_for_reorg`. | Token rollback follows this precedent. |
| Post-block hooks | `consensus.py` ~L846 `_apply_content_takedowns(block)`. | Token state can be applied the same way. |
| Size limit | `RELATIONSHIP_MAX_SIZE = 20480` bytes. | Enough for batched transfers. Batch size still needs a cap. |

## 3. Design

### Option A: Account-style token ledger, ops carried as KEL entries (recommended for v1)

- YDA stays UTXO. `Output` and hashing are unchanged.
- Every token op (`create`, `transfer`, `mint`, `burn`, `approve`, `transfer_from`, `pause`, `unpause`) is an unconfirmed KEL entry followed by a confirming KEL entry. The unconfirmed entry's `relationship` carries a `TokenOperation` payload, and its `public_key`, `public_key_hash`, `prerotated_key_hash`, and `prev_public_key_hash` follow the KEL rules. The confirming entry is a pure rotation with no relationship.
- The acting identity is the KEL inception. Both entries are signed by that identity's current key. Nothing else signs the op.
- Ordering and replay protection come from the KEL itself. Slot uniqueness rejects a second child of the same tip, and each entry consumes a prerotated key, so a KEL entry cannot be replayed.
- Token balances and allowances are keyed by KEL inception tag, so balances follow the identity through key rotation and recovery.
- The op takes effect when its confirming entry is included, not when the unconfirmed entry is. An unconfirmed op that is never confirmed has no token effect. Each block writes `token_events` so a reorg can roll back.

Consequences:

- The owner must sign and fund every op. The KEL entry spends the owner's YDA for the fee. Relayer-submitted gasless permits are not compatible with this requirement.
- Each op consumes two prerotated keys, one per entry (unconfirmed, then confirming). Wallets must maintain pre-rotation commitments for every op, not only for identity rotations.
- Ops from one identity are sequential, and each op needs two KEL steps. Two ops from the same tip in one block conflict under slot uniqueness. Mempool chaining is allowed by the existing KEL logic, and the confirming entry may chain off an unconfirmed mempool parent (`keyeventlog.py` `verify`).
- Fees are optional. Under the 1000-entry block cap, fee order decides which pairs make it into a block, so a token op's two entries must be ranked and selected together (risk 16).
- Recipients need no action beyond an on-chain KEL inception. A transfer credits the recipient's inception tag. Non-KEL addresses cannot receive tokens at all.
- `permit` / `approve` is an owner KEL entry that sets the allowance. The off-chain signed-message design is removed. See section 4.

Pros: no change to outputs, hashing, or existing wallet and balance code. Replay protection and identity come from the existing KEL.
Cons: a second state machine (the token ledger). Heavier per-op cost (key rotation and confirmation). Gasless UX is lost.

Planned change: a single-transaction model is expected soon. It would likely remove the confirming entry and halve the key and latency cost. The v1 design above is the two-entry model. Keep the pairing and confirmation logic in one module so the switch touches few call sites (see M1).

### Option B: Native multi-asset outputs (Cardano-style)

- Add an optional `asset` field to `Output`. Inputs and value conservation become per-asset.
- Costs: changes the output hash, `get_output_hashes`, `verify()` sums, UTXO selection (`_select_spendable_utxos`), balance caches, and all client wallets. Old nodes would misread token outputs as YDA.
- Not chosen for v1. Revisit once Option A ships.

### Option C: EVM-style global account state contract

- Rejected. It reintroduces the contract layer removed at 593600.

## 4. Token operations (v1)

Integer base units only. Amounts are decimal strings in JSON, stored as integers, capped at uint128.

All ops are unconfirmed KEL entries of the acting identity. Payload shape:

```
{"token": {"op": "<op>", "token_id": "...", ...op fields}}
```

| Op | Acting identity | Notes |
|---|---|---|
| `create` | Any KEL identity | Creates a token. `token_id` = txn id of the create entry. Fields: `name`, `symbol` (<=12 chars), `decimals` (0-18), `max_supply` (optional), `minter` (optional; none means fixed supply), `paused` (optional, issuer only). |
| `transfer` | Holder | Batch of `{to, amount}`, capped per entry. |
| `approve` | Holder | Sets `allowance[token_id][holder][spender] = amount`. Replaces the off-chain permit. Setting it to 0 revokes. |
| `transfer_from` | Approved spender | Acting identity is the spender. Moves tokens from `owner` to `transfers` using `allowance[token_id][owner][spender]`. Decrements the allowance unless it is the uint128 max. Needs no owner signature. |
| `mint` | Minter only | Requires `minter` on the token. Bounded by `max_supply`. Used by the bridge (section 5). |
| `burn` | Holder | Reduces the holder's balance and supply. Used for bridge release. |
| `pause` / `unpause` | Issuer only | Scope to be decided (section 8). |

Rules: no negative amounts, no overflow, the acting identity's current key signs, `token_id` must exist, and `transfer` / `transfer_from` / `mint` / `burn` are rejected while paused.

Replaced from the earlier draft: the EIP-2612 `permit` with a canonical-JSON signed message, nonce, deadline, domain tag, and relayer submission. KEL entry ordering, slot uniqueness, and the owner's own signature cover those roles. Allowance overwrite semantics and the allowance race (section 7, risk 10) still apply.

## 5. Token wrapping (bridge) layer

This is a separate component on top of the token ledger.

1. Lock: user locks asset X on the source chain into a bridge contract or address.
2. Attest: an attestor set signs "lock event L of amount A to YadaCoin address R, source tx H".
3. Mint: a `mint` KEL entry of the minter identity is accepted only with a valid attestation in its payload. Replay protection is keyed on the source tx hash, recorded on-chain.
4. Burn and release: user burns the wrapped token with a destination on the source chain. Attestors sign a release. The source-chain side executes it.
5. Invariant: `wrapped_supply(token) <= locked_on_source(asset)`. Monitor it on-chain and alert on violation.

Trust model options (decision needed):

- (a) Fixed federation (M-of-N keys). Fastest to ship. Most trust.
- (b) Threshold attestation by staked dynamic nodes. Reuses `DYNAMIC_NODES_FORK` collateral (5000 YDA) and node identity, so it fits the codebase best.
- (c) Light-client or SPV proofs of the source chain. Most trustless. Large effort per source chain.

Recommendation: (b) for v1, with per-token mint caps, a rate limit, and a pause op. Design (c) as the long-term path per source chain.

The wrapping layer must be specified separately before implementation, because the attestation format and the source-chain adapters are the largest security surface.

## 6. Implementation plan (by milestone)

### M0: Decisions (no code)

- Confirm the meaning of "wrapping" (section 1).
- Choose Option A or B (section 3). Option A is recommended.
- Choose the bridge trust model (section 5).
- Pick the token op set for v1 (section 4).
- Confirm the KEL step shape for a token op (section 8, item 2). Resolved: unconfirmed plus confirming entry.
- Choose the reorg strategy (see risks).
- Pick a placeholder fork height above the current tip. Activation is coordinated with node operators.

### M1: Data model and serialization

- `yadacoin/core/tokenoperation.py` (new), modelled on `contenttakedown.py`:
  - `TokenOperation` class with `RELATIONSHIP_KEY`, `from_dict`, `to_string`, `to_dict`, and structural validation.
  - Integer amounts, size and count caps, name and symbol validation.
- `transaction.py`: dispatch in `__init__` (~L200-345), `generate_hash` (~L1217), `to_dict` (~L2641), and a `check_token_ops` flag in `verify()`.
- `keyeventlog.py`: classify token-carrying entries as unconfirmed KEL entries. Extend `verify_unconfirmed` for the token relationship. Confirm `verify_inception` and `verify_confirming` still reject it.
- Put the unconfirmed-to-confirming pairing and the "apply on confirm" rule in one module (for example `tokenoperation.py`), so the planned single-transaction switch changes one place.
- `chain.py`: `TOKEN_OPERATIONS_FORK` and related constants.
- Unit tests: `tests/unittests/core/test_tokenoperation.py`.

### M2: Consensus validation and state

- Validation in `Transaction.verify()`: the KEL checks above, plus the balance check, the authorised-key check (KEL-aware), and token existence.
- `approve` and `transfer_from` checks: allowance overwrite, decrement, and the uint128-max convention.
- KEL output rules: change must go to a new key, never the sender's current `public_key_hash` (`KELSelfSendException`).
- Block-candidate ordering and in-block deltas, similar to the takedown dedup at ~L1285-1300. Two ops from one tip in one block are rejected by slot uniqueness.
- Pair-aware block selection in `select_kel_chains_for_block`: select token KEL pairs as units before the template's `limit(1000)` cut, and exclude split pairs as a unit until a later block (risk 16). Without this, fee priority can break token ops.
- Apply token effects on confirming entries only. Pair each unconfirmed token entry with its confirming entry, and reject unpaired unconfirmed token entries from state.
- New collections: `tokens` (keyed by `token_id`), `token_balances` (keyed by `token_id` + `account`), `token_allowances` (keyed by `token_id` + `owner` + `spender`), `token_events` (per txn and block index, for history and rollback). Add indexes in `mongo.py` next to the existing ones (~L223-620).
- `consensus.py`: `_apply_token_operations(block)` after insert, analogous to `_apply_content_takedowns`. Rollback in `insert_block` before the block delete.
- Tests in the style of `test_contenttakedown.py`, `test_consensus_branches.py`, `test_keyeventlog.py`, and `test_block.py`.

### M3: Mempool and read APIs

- Mempool acceptance checks against confirmed state plus pending mempool deltas, and KEL mempool rules (chaining, slot conflicts).
- Check that the KEL mempool cleaners (`clean_unreachable_kel_mempool`, `reject_malformed_kel_mempool_entry`, `purge_kel_slot_siblings`) do not drop valid token ops.
- Pending `transfer` and `transfer_from` amounts are tracked against balance and allowance.
- HTTP endpoints in `yadacoin/http/` (the takedown work touched `graph.py`): token info, balance, allowance, and history.

### M4: Wallet and send

- `transactionutils.py` `send()` (~L215): build token KEL entries, select YDA inputs for the fee, and produce the change output to the next prerotated key.
- Pre-rotation management: derive and commit the next keys for each op. The existing key-rotation code (`keyrotation.py`) is the reference.
- CLI commands under `cli/` (see `cli/DEVELOPMENT.md`).
- Client wallet UI in `static/` is out of scope for v1 unless required.

### M5: Bridge (after M2 is stable)

- Attestation format and attestor registry, built on dynamic nodes.
- Mint and release ops, replay protection, caps, and the supply invariant monitor.
- Source-chain adapters as separate projects, one per source chain.
- Test on the simulator in `tests/simulator/` before any testnet.

### M6: Docs and activation

- Protocol doc (similar to `docs/protocol_v5_upgrade.md`), CLI docs, and a fork activation note for operators.
- Pre-fork release that understands but does not yet enforce the new ops, then activation at the fork height.
- Security review before activation.

## 7. Risks

1. Consensus divergence. Token amounts must be integers, and all nodes must compute identical state. Avoid floats entirely in the token path.
2. Reorg handling. Token state must roll back with the chain. `insert_block` deletes blocks from `block.index` upward. Token rollback reverses `token_events` at `index >= block.index` in reverse order. Validating a competing fork needs token state at the fork point, so replay `extra_blocks` onto the parent state, as `is_input_spent` does.
3. KEL rotation. Balances follow the KEL inception tag, so they survive rotation and recovery. Mistakes in the tag resolution strand funds.
4. Bridge key compromise. Wrapped supply is only as safe as the attestor set. Caps, pause, and supply monitoring are required before mainnet.
5. State growth. Token ledger rows grow with holders. Index and prune deliberately.
6. Spam. Each op costs two KEL entries. Fees stay optional, as they are today, so fees are not a spam brake for token ops, just as they are not for KEL entries now. Rely on per-identity sequencing (one op per KEL step), a max batch size per entry, and an explicit rate or bond policy if spam appears. Decide before mainnet.
7. Index contention and size. The 20480-byte relationship limit and the `MAX_INPUTS` rule interact with batch transfers. Test the upper bound.
8. Coupled outputs. Inputs are whole-txn references, so a token op's YDA change should be a fresh output in a fresh txn. Document this for wallet authors.
9. Key consumption. Every op uses two prerotated keys (unconfirmed and confirming). Lost pre-rotation state means lost control of the identity and its tokens. Wallet backup must cover pre-rotation state.
10. Allowance race. Overwriting with `approve` lets a spender use the old and new allowance back to back. Decision: accepted, not handled at the protocol level. Owners are expected to manage allowances and not set them to max. Wallets should default to exact-amount allowances.
11. Per-identity throughput. Each op needs two sequential KEL steps, and ops from one identity are sequential under slot uniqueness. Heavy users (exchanges, bridge minter, DEX routers) may need several identities or must accept the limit. Latency per op is at least two block-inclusion cycles.
12. Takedown vs. KEL entries. `_apply_content_takedowns` clears the `relationship` of stored transactions on compliant nodes. A cleared KEL entry breaks `relationship_hash` and the stored token payload. Token state must be written at inclusion (`token_events`) and never recomputed from stored relationships. Exempting token KEL entries from takedown is recommended.
13. Legacy addresses (resolved). Non-KEL addresses are excluded from tokens entirely: they cannot receive, hold, or send. Enforce on `transfer`, `mint`, and `transfer_from` recipients as well as on the acting identity.
14. Transaction version. Token ops require `version >= 7` so the relationship is covered by `relationship_hash`. Enforce on both the mempool and block paths.
15. Fee priority under the block cap. Fees are optional. Once the block's transaction cap binds, fees decide inclusion, which is existing behaviour: `block.py` template selects `miner_transactions` sorted by `fee` desc, `time` asc, `limit(1000)`, and `select_kel_chains_for_block(max_transactions=1000)` fills KEL chains in root order. Consensus rejects blocks over 1000 transactions after `DYNAMIC_NODES_FORK` (`block.py` ~L1676). A token op uses two of the 1000 slots, so the cap allows at most about 500 token ops per block.
16. Token ops are pairs, and the template's pre-selection cut can split them. The template fetches `miner_transactions` sorted by fee then time with `limit(1000)` before KEL selection runs. Cutting by entry can split a pair:
    - Root in, confirming entry out: the root is an incomplete chain and is deleted (`block.py` ~L1205, `_discard`, which deletes from `miner_transactions`). `is_kel_chain_complete` requires a confirming tip (`keyeventlog.py` ~L491).
    - Confirming entry in, root out: the confirming entry is an orphan and is deleted (`block.py` ~L1243).
    Required behaviour: a pair that does not fit is excluded as a unit and stays in the mempool until a later block. Cap-driven exclusion inside the chain walk already works this way (`_longest_fitting_prefix` returns nothing for a partial chain, and `_defer` keeps both entries). The gap is the pre-selection cut.
    Fix: select pairs atomically before the cut. Rank by pair fee (sum or minimum, still open), then fetch both members of each selected root.
    Wallets broadcast pairs together, so a lone entry should only appear during propagation delay or after abandonment. Give lone entries an expiry instead of deleting them at the first template.

## 7a. Pre-implementation checklist

Decisions needed before M1 starts:

- Current chain tip, to pick a real `TOKEN_OPERATIONS_FORK` height. Not yet read from the node; the local log grep returned nothing.
- Token KEL-entry shape: each op is an unconfirmed entry plus a confirming entry (section 8, item 2). Fees are optional on both entries, as today.
- Takedown exemption for token KEL entries (risk 12).
- Fee policy for token KEL entries: fees are optional. Once the 1000-entry block cap binds, fee order decides inclusion. Each token op is a pair, so it needs a pair-level priority rule (sum or minimum of entry fees) and atomic selection (risk 16).
- Pause scope: which ops `pause` blocks (recommended: `transfer`, `transfer_from`, `mint`, `burn`; `approve` still allowed).
- Recipient resolution for `to`: on-chain KEL inception required. Plain addresses are rejected.
- Numeric caps: transfers per entry, symbol length.
- Test plan: reorg rollback tests, fork-boundary tests (pre/post fork), KEL mempool chaining and slot-conflict tests, and a multi-node scenario in `tests/simulator/`.
- Security review gate before fork activation.

## 8. Open questions

1. Does "wrapping" mean bridging external assets (lock and mint), or wrapping YDA into a token?
2. Token KEL step shape (resolved): each token op is an unconfirmed KEL entry followed by a confirming KEL entry. Verify in M1 which entry the fee and the prerotated-key commitments attach to.
3. Fee policy: fees are optional. Under the block cap, fee order decides inclusion. The pair-level priority rule (sum or minimum of entry fees) is open (risk 16).
4. Legacy addresses (resolved): non-KEL addresses cannot receive or hold tokens of any kind. A recipient must have an inception on chain before tokens can be assigned to it.
5. Bridge trust model: federation (a), dynamic-node threshold (b), or light-client proofs (c)?
6. Should tokens be mintable (with a minter) by default, or fixed-supply by default?
7. Which source chains are in scope for the first wrapped asset?
8. `pause` scope, as listed in section 7a.
9. Owner-change op (`set_owner` / `set_minter`): in v1 or later?
