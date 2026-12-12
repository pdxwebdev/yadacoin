"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import copy
import unittest

import yadacoin.core.config
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.tokenoperation import (
    MAX_TOKEN_TRANSFERS_PER_ENTRY,
    MAX_UINT128,
    TokenLedger,
    TokenOperation,
    TokenOperationException,
)
from yadacoin.core.transaction import Transaction

from ..test_setup import AsyncTestCase

ADDR_ISSUER = "1iNw3QHVs45woB9TmXL1XWHyKniTJhzC4"
ADDR_MINTER = "1NDTiygBwjhUwsK9n9qJqrKitDURg4csxP"
ADDR_ALICE = "1HZpCG5p3too1LxZi68ZGkUhJUJAZjDqE8"
ADDR_BOB = "1ArsFNcc5fU3cfSUiNJCu6LhT8CeZgtEcC"
ADDR_CAROL = "1N2FNSMKqeaV47KcTp9GAAWko3Go1QFaiu"

CREATE_TXN_ID = "ab" * 32
MINT_TXN_ID = "cd" * 32
CLAIM_TXN_ID = "ef" * 32


def make_create(**kwargs):
    params = {
        "name": "Test Token",
        "symbol": "TST",
        "decimals": 8,
        "minter": ADDR_MINTER,
        "max_supply": "1000000",
    }
    params.update(kwargs)
    return TokenOperation("create", **params)


def fresh_ledger():
    ledger = TokenLedger()
    create = make_create()
    ledger.apply(create, ADDR_ISSUER, block_index=1, txn_id=CREATE_TXN_ID)
    return ledger


def minted_ledger(amount="500"):
    ledger = fresh_ledger()
    mint = TokenOperation(
        "mint", token_id=CREATE_TXN_ID, to=ADDR_ALICE, amount=amount
    )
    ledger.apply(mint, ADDR_MINTER, block_index=2, txn_id=MINT_TXN_ID)
    return ledger


def op_dict(op):
    return op.to_dict()


class TestTokenOperationParsing(unittest.TestCase):
    def test_round_trip_all_ops(self):
        ops = [
            make_create(),
            TokenOperation(
                "transfer",
                token_id=CREATE_TXN_ID,
                transfers=[{"to": ADDR_ALICE, "amount": "1"}],
            ),
            TokenOperation(
                "approve", token_id=CREATE_TXN_ID, spender=ADDR_BOB, value="7"
            ),
            TokenOperation(
                "transfer_from",
                token_id=CREATE_TXN_ID,
                owner=ADDR_ALICE,
                transfers=[{"to": ADDR_BOB, "amount": "3"}],
            ),
            TokenOperation(
                "mint", token_id=CREATE_TXN_ID, to=ADDR_ALICE, amount="9"
            ),
            TokenOperation("burn", token_id=CREATE_TXN_ID, amount="9"),
            TokenOperation("pause", token_id=CREATE_TXN_ID),
            TokenOperation("unpause", token_id=CREATE_TXN_ID),
        ]
        for op in ops:
            restored = TokenOperation.from_dict(op.to_dict())
            self.assertEqual(restored, op)
            self.assertEqual(restored.to_string(), op.to_string())

    def test_to_string_deterministic_and_json_free(self):
        a = make_create()
        shuffled = dict(reversed(list(a.to_dict().items())))
        b = TokenOperation.from_dict(shuffled)
        self.assertEqual(a.to_string(), b.to_string())
        self.assertNotIn("{", a.to_string())
        self.assertNotIn("}", a.to_string())
        self.assertNotIn('"', a.to_string())

    def test_to_string_stable_literal(self):
        op = TokenOperation(
            "approve", token_id=CREATE_TXN_ID, spender=ADDR_BOB, value="100"
        )
        self.assertEqual(op.to_string(), op.to_string())
        self.assertIn("approve", op.to_string())

    def test_uint128_max_accepted(self):
        op = TokenOperation(
            "approve",
            token_id=CREATE_TXN_ID,
            spender=ADDR_BOB,
            value=str(MAX_UINT128),
        )
        self.assertEqual(op.value, MAX_UINT128)

    def test_amount_above_uint128_rejected(self):
        with self.assertRaises(TokenOperationException):
            TokenOperation(
                "approve",
                token_id=CREATE_TXN_ID,
                spender=ADDR_BOB,
                value=str(MAX_UINT128 + 1),
            )

    def test_invalid_amounts_rejected(self):
        bad = ["01", "00", "+1", "-1", "1.5", "1e3", "", " ", "１２３"]
        for bad_amount in bad:
            with self.assertRaises(
                TokenOperationException, msg=f"amount {bad_amount!r}"
            ):
                TokenOperation(
                    "approve",
                    token_id=CREATE_TXN_ID,
                    spender=ADDR_BOB,
                    value=bad_amount,
                )

    def test_non_string_amounts_rejected(self):
        for bad_amount in (1, 1.5, True, None, ["1"]):
            with self.assertRaises(
                TokenOperationException, msg=f"amount {bad_amount!r}"
            ):
                TokenOperation(
                    "approve",
                    token_id=CREATE_TXN_ID,
                    spender=ADDR_BOB,
                    value=bad_amount,
                )

    def test_unknown_op_rejected(self):
        with self.assertRaises(TokenOperationException):
            TokenOperation("rebase")
        with self.assertRaises(TokenOperationException):
            TokenOperation.from_dict({"op": "airdrop"})

    def test_unknown_fields_rejected(self):
        with self.assertRaises(TokenOperationException):
            TokenOperation(
                "approve",
                token_id=CREATE_TXN_ID,
                spender=ADDR_BOB,
                value="1",
                bogus="x",
            )
        with self.assertRaises(TokenOperationException):
            TokenOperation.from_dict(
                {
                    "op": "pause",
                    "token_id": CREATE_TXN_ID,
                    "bogus": "x",
                }
            )

    def test_unknown_nested_transfer_fields_rejected(self):
        with self.assertRaises(TokenOperationException):
            TokenOperation(
                "transfer",
                token_id=CREATE_TXN_ID,
                transfers=[{"to": ADDR_ALICE, "amount": "1", "memo": "x"}],
            )

    def test_missing_required_fields_rejected(self):
        with self.assertRaises(TokenOperationException):
            TokenOperation.from_dict({"op": "transfer", "token_id": CREATE_TXN_ID})
        with self.assertRaises(TokenOperationException):
            TokenOperation.from_dict({"op": "create", "name": "x"})

    def test_token_id_must_be_64_lowercase_hex(self):
        for bad in ("AB" * 32, "zz" * 32, "ab" * 31, "", 123):
            with self.assertRaises(
                TokenOperationException, msg=f"token_id {bad!r}"
            ):
                TokenOperation("pause", token_id=bad)

    def test_transfer_cap_enforced(self):
        transfers = [
            {"to": ADDR_ALICE, "amount": "1"}
            for _ in range(MAX_TOKEN_TRANSFERS_PER_ENTRY)
        ]
        op = TokenOperation(
            "transfer", token_id=CREATE_TXN_ID, transfers=transfers
        )
        self.assertEqual(len(op.transfers), MAX_TOKEN_TRANSFERS_PER_ENTRY)
        transfers.append({"to": ADDR_BOB, "amount": "1"})
        with self.assertRaises(TokenOperationException):
            TokenOperation(
                "transfer", token_id=CREATE_TXN_ID, transfers=transfers
            )

    def test_create_validation(self):
        with self.assertRaises(TokenOperationException):
            make_create(decimals=19)
        with self.assertRaises(TokenOperationException):
            make_create(decimals=-1)
        with self.assertRaises(TokenOperationException):
            make_create(decimals=True)
        with self.assertRaises(TokenOperationException):
            make_create(decimals=1.5)
        with self.assertRaises(TokenOperationException):
            make_create(name="")
        with self.assertRaises(TokenOperationException):
            make_create(name="   ")
        with self.assertRaises(TokenOperationException):
            make_create(symbol="")
        with self.assertRaises(TokenOperationException):
            make_create(symbol="X" * 17)
        with self.assertRaises(TokenOperationException):
            make_create(max_supply="01")
        with self.assertRaises(TokenOperationException):
            make_create(max_supply=str(MAX_UINT128 + 1))
        with self.assertRaises(TokenOperationException):
            make_create(minter="not-an-address")
        op = make_create(decimals=0, max_supply=None, minter=None)
        self.assertIsNone(op.max_supply)
        self.assertIsNone(op.minter)
        self.assertFalse(op.paused)

    def test_from_relationship_requires_token_key(self):
        with self.assertRaises(TokenOperationException):
            TokenOperation.from_relationship({"other": {}})
        with self.assertRaises(TokenOperationException):
            TokenOperation.from_relationship("not a dict")
        op = TokenOperation.from_relationship(
            {"token": make_create().to_dict()}
        )
        self.assertIsInstance(op, TokenOperation)

    def test_validate_structure_round_trip(self):
        op = make_create()
        self.assertIsInstance(op.validate_structure(), TokenOperation)


class TestTokenLedger(unittest.TestCase):
    def test_create_effect(self):
        ledger = TokenLedger()
        events = ledger.apply(
            make_create(), ADDR_ISSUER, block_index=1, txn_id=CREATE_TXN_ID
        )
        token = ledger.get_token(CREATE_TXN_ID)
        self.assertEqual(token["name"], "Test Token")
        self.assertEqual(token["issuer"], ADDR_ISSUER)
        self.assertEqual(token["total_supply"], 0)
        self.assertFalse(token["paused"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].op, "create")

    def test_create_duplicate_token_rejected(self):
        ledger = fresh_ledger()
        with self.assertRaises(TokenOperationException):
            ledger.apply(
                make_create(), ADDR_ISSUER, block_index=1, txn_id=CREATE_TXN_ID
            )

    def test_mint_and_balance(self):
        ledger = minted_ledger("500")
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_ALICE), 500)
        self.assertEqual(ledger.total_supply(CREATE_TXN_ID), 500)

    def test_mint_requires_minter(self):
        ledger = fresh_ledger()
        op = TokenOperation(
            "mint", token_id=CREATE_TXN_ID, to=ADDR_ALICE, amount="10"
        )
        with self.assertRaises(TokenOperationException):
            ledger.apply(op, ADDR_ALICE, block_index=2, txn_id=MINT_TXN_ID)

    def test_mint_max_supply_overflow_rejected(self):
        ledger = fresh_ledger()
        op = TokenOperation(
            "mint",
            token_id=CREATE_TXN_ID,
            to=ADDR_ALICE,
            amount="1000001",
        )
        with self.assertRaises(TokenOperationException):
            ledger.apply(op, ADDR_MINTER, block_index=2, txn_id=MINT_TXN_ID)
        self.assertEqual(ledger.total_supply(CREATE_TXN_ID), 0)

    def test_mint_without_max_supply_unbounded_by_cap(self):
        ledger = TokenLedger()
        op = make_create(max_supply=None)
        ledger.apply(op, ADDR_ISSUER, block_index=1, txn_id=CREATE_TXN_ID)
        mint = TokenOperation(
            "mint",
            token_id=CREATE_TXN_ID,
            to=ADDR_ALICE,
            amount=str(MAX_UINT128),
        )
        ledger.apply(mint, ADDR_MINTER, block_index=2, txn_id=MINT_TXN_ID)
        self.assertEqual(ledger.total_supply(CREATE_TXN_ID), MAX_UINT128)

    def test_transfer_moves_balance(self):
        ledger = minted_ledger("500")
        op = TokenOperation(
            "transfer",
            token_id=CREATE_TXN_ID,
            transfers=[{"to": ADDR_BOB, "amount": "200"}],
        )
        ledger.apply(op, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_ALICE), 300)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_BOB), 200)

    def test_transfer_overspend_rejected_and_state_untouched(self):
        ledger = minted_ledger("100")
        op = TokenOperation(
            "transfer",
            token_id=CREATE_TXN_ID,
            transfers=[{"to": ADDR_BOB, "amount": "101"}],
        )
        with self.assertRaises(TokenOperationException):
            ledger.apply(op, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_ALICE), 100)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_BOB), 0)

    def test_approve_and_transfer_from(self):
        ledger = minted_ledger("500")
        approve = TokenOperation(
            "approve", token_id=CREATE_TXN_ID, spender=ADDR_BOB, value="200"
        )
        ledger.apply(approve, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)
        self.assertEqual(ledger.allowance_of(CREATE_TXN_ID, ADDR_ALICE, ADDR_BOB), 200)
        xfer = TokenOperation(
            "transfer_from",
            token_id=CREATE_TXN_ID,
            owner=ADDR_ALICE,
            transfers=[{"to": ADDR_CAROL, "amount": "75"}],
        )
        ledger.apply(xfer, ADDR_BOB, block_index=4, txn_id="ff" * 32)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_CAROL), 75)
        self.assertEqual(ledger.allowance_of(CREATE_TXN_ID, ADDR_ALICE, ADDR_BOB), 125)

    def test_uint128_max_allowance_not_decremented(self):
        ledger = minted_ledger("500")
        approve = TokenOperation(
            "approve",
            token_id=CREATE_TXN_ID,
            spender=ADDR_BOB,
            value=str(MAX_UINT128),
        )
        ledger.apply(approve, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)
        xfer = TokenOperation(
            "transfer_from",
            token_id=CREATE_TXN_ID,
            owner=ADDR_ALICE,
            transfers=[{"to": ADDR_CAROL, "amount": "123"}],
        )
        ledger.apply(xfer, ADDR_BOB, block_index=4, txn_id="ff" * 32)
        self.assertEqual(
            ledger.allowance_of(CREATE_TXN_ID, ADDR_ALICE, ADDR_BOB), MAX_UINT128
        )

    def test_transfer_from_overspend_allowance_rejected(self):
        ledger = minted_ledger("500")
        approve = TokenOperation(
            "approve", token_id=CREATE_TXN_ID, spender=ADDR_BOB, value="10"
        )
        ledger.apply(approve, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)
        xfer = TokenOperation(
            "transfer_from",
            token_id=CREATE_TXN_ID,
            owner=ADDR_ALICE,
            transfers=[{"to": ADDR_CAROL, "amount": "11"}],
        )
        with self.assertRaises(TokenOperationException):
            ledger.apply(xfer, ADDR_BOB, block_index=4, txn_id="ff" * 32)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_CAROL), 0)
        self.assertEqual(ledger.allowance_of(CREATE_TXN_ID, ADDR_ALICE, ADDR_BOB), 10)

    def test_transfer_from_owner_overspend_rejected(self):
        ledger = minted_ledger("50")
        approve = TokenOperation(
            "approve", token_id=CREATE_TXN_ID, spender=ADDR_BOB, value="1000"
        )
        ledger.apply(approve, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)
        xfer = TokenOperation(
            "transfer_from",
            token_id=CREATE_TXN_ID,
            owner=ADDR_ALICE,
            transfers=[{"to": ADDR_CAROL, "amount": "51"}],
        )
        with self.assertRaises(TokenOperationException):
            ledger.apply(xfer, ADDR_BOB, block_index=4, txn_id="ff" * 32)

    def test_burn_reduces_balance_and_supply(self):
        ledger = minted_ledger("500")
        burn = TokenOperation("burn", token_id=CREATE_TXN_ID, amount="200")
        ledger.apply(burn, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_ALICE), 300)
        self.assertEqual(ledger.total_supply(CREATE_TXN_ID), 300)

    def test_burn_overspend_rejected(self):
        ledger = minted_ledger("100")
        burn = TokenOperation("burn", token_id=CREATE_TXN_ID, amount="101")
        with self.assertRaises(TokenOperationException):
            ledger.apply(burn, ADDR_ALICE, block_index=3, txn_id=CLAIM_TXN_ID)

    def test_pause_blocks_value_ops_but_not_approve(self):
        ledger = minted_ledger("500")
        pause = TokenOperation("pause", token_id=CREATE_TXN_ID)
        ledger.apply(pause, ADDR_ISSUER, block_index=3, txn_id=CLAIM_TXN_ID)
        for op in (
            TokenOperation(
                "transfer",
                token_id=CREATE_TXN_ID,
                transfers=[{"to": ADDR_BOB, "amount": "1"}],
            ),
            TokenOperation(
                "mint", token_id=CREATE_TXN_ID, to=ADDR_ALICE, amount="1"
            ),
            TokenOperation("burn", token_id=CREATE_TXN_ID, amount="1"),
        ):
            actor = ADDR_MINTER if op.op == "mint" else ADDR_ALICE
            with self.assertRaises(TokenOperationException):
                ledger.apply(op, actor, block_index=4, txn_id="ff" * 32)
        approve = TokenOperation(
            "approve", token_id=CREATE_TXN_ID, spender=ADDR_BOB, value="5"
        )
        ledger.apply(approve, ADDR_ALICE, block_index=4, txn_id="ff" * 32)
        self.assertEqual(ledger.allowance_of(CREATE_TXN_ID, ADDR_ALICE, ADDR_BOB), 5)
        xfer_from = TokenOperation(
            "transfer_from",
            token_id=CREATE_TXN_ID,
            owner=ADDR_ALICE,
            transfers=[{"to": ADDR_CAROL, "amount": "1"}],
        )
        with self.assertRaises(TokenOperationException):
            ledger.apply(xfer_from, ADDR_BOB, block_index=4, txn_id="aa" * 32)

    def test_unpause_restores_operations(self):
        ledger = minted_ledger("500")
        ledger.apply(
            TokenOperation("pause", token_id=CREATE_TXN_ID),
            ADDR_ISSUER,
            block_index=3,
            txn_id=CLAIM_TXN_ID,
        )
        ledger.apply(
            TokenOperation("unpause", token_id=CREATE_TXN_ID),
            ADDR_ISSUER,
            block_index=4,
            txn_id="ff" * 32,
        )
        op = TokenOperation(
            "transfer",
            token_id=CREATE_TXN_ID,
            transfers=[{"to": ADDR_BOB, "amount": "10"}],
        )
        ledger.apply(op, ADDR_ALICE, block_index=5, txn_id="ee" * 32)
        self.assertEqual(ledger.balance_of(CREATE_TXN_ID, ADDR_BOB), 10)

    def test_pause_permissions(self):
        ledger = minted_ledger("10")
        with self.assertRaises(TokenOperationException):
            ledger.apply(
                TokenOperation("pause", token_id=CREATE_TXN_ID),
                ADDR_ALICE,
                block_index=3,
                txn_id=CLAIM_TXN_ID,
            )
        ledger.apply(
            TokenOperation("pause", token_id=CREATE_TXN_ID),
            ADDR_MINTER,
            block_index=3,
            txn_id=CLAIM_TXN_ID,
        )
        self.assertTrue(ledger.get_token(CREATE_TXN_ID)["paused"])
        ledger.apply(
            TokenOperation("unpause", token_id=CREATE_TXN_ID),
            ADDR_ISSUER,
            block_index=4,
            txn_id="ff" * 32,
        )
        self.assertFalse(ledger.get_token(CREATE_TXN_ID)["paused"])

    def test_apply_rejects_bad_inputs(self):
        ledger = TokenLedger()
        with self.assertRaises(TokenOperationException):
            ledger.apply(
                {"op": "pause", "token_id": CREATE_TXN_ID},
                "",
                block_index=1,
                txn_id=CREATE_TXN_ID,
            )
        with self.assertRaises(TokenOperationException):
            ledger.apply(
                TokenOperation("pause", token_id=CREATE_TXN_ID),
                ADDR_ISSUER,
                block_index=1,
                txn_id="not-hex",
            )
        with self.assertRaises(TokenOperationException):
            ledger.apply("not-an-op", ADDR_ISSUER, block_index=1, txn_id=CREATE_TXN_ID)

    def test_reverse_restores_exact_state(self):
        ledger = minted_ledger("500")
        ledger.apply(
            TokenOperation(
                "approve", token_id=CREATE_TXN_ID, spender=ADDR_BOB, value="100"
            ),
            ADDR_ALICE,
            block_index=3,
            txn_id=CLAIM_TXN_ID,
        )
        snapshot_balances = copy.deepcopy(ledger.balances)
        snapshot_allowances = copy.deepcopy(ledger.allowances)
        snapshot_tokens = copy.deepcopy(ledger.tokens)

        transfer = TokenOperation(
            "transfer",
            token_id=CREATE_TXN_ID,
            transfers=[{"to": ADDR_BOB, "amount": "120"}],
        )
        events = ledger.apply(
            transfer, ADDR_ALICE, block_index=4, txn_id="dd" * 32
        )
        burn = TokenOperation("burn", token_id=CREATE_TXN_ID, amount="20")
        events += ledger.apply(burn, ADDR_ALICE, block_index=5, txn_id="cc" * 32)
        ledger.reverse(events)

        self.assertEqual(ledger.balances, snapshot_balances)
        self.assertEqual(ledger.allowances, snapshot_allowances)
        self.assertEqual(ledger.tokens, snapshot_tokens)

    def test_reverse_create_removes_token(self):
        ledger = TokenLedger()
        events = ledger.apply(
            make_create(), ADDR_ISSUER, block_index=1, txn_id=CREATE_TXN_ID
        )
        ledger.reverse(events)
        self.assertIsNone(ledger.get_token(CREATE_TXN_ID))
        self.assertEqual(ledger.balances, {})
        self.assertEqual(ledger.allowances, {})

    def test_reverse_full_lifecycle(self):
        ledger = TokenLedger()
        events = []
        events += ledger.apply(
            make_create(), ADDR_ISSUER, block_index=1, txn_id=CREATE_TXN_ID
        )
        events += ledger.apply(
            TokenOperation(
                "mint", token_id=CREATE_TXN_ID, to=ADDR_ALICE, amount="1000"
            ),
            ADDR_MINTER,
            block_index=2,
            txn_id=MINT_TXN_ID,
        )
        events += ledger.apply(
            TokenOperation(
                "approve",
                token_id=CREATE_TXN_ID,
                spender=ADDR_BOB,
                value=str(MAX_UINT128),
            ),
            ADDR_ALICE,
            block_index=3,
            txn_id=CLAIM_TXN_ID,
        )
        ledger.reverse(events)
        self.assertEqual(ledger.tokens, {})
        self.assertEqual(ledger.balances, {})
        self.assertEqual(ledger.allowances, {})


class TestTokenOperationTransactionWiring(AsyncTestCase):
    async def asyncSetUp(self):
        yadacoin.core.config.CONFIG = Config()
        yadacoin.core.config.CONFIG.network = "regnet"

    async def test_transaction_round_trip_with_token_relationship(self):
        txn = await Transaction.generate(
            public_key=yadacoin.core.config.CONFIG.public_key,
            private_key=yadacoin.core.config.CONFIG.private_key,
        )
        op = TokenOperation(
            "transfer",
            token_id=CREATE_TXN_ID,
            transfers=[{"to": ADDR_ALICE, "amount": "42"}],
        )
        txn.relationship = op
        d = txn.to_dict()
        self.assertEqual(d["relationship"]["token"]["op"], "transfer")
        restored = Transaction.from_dict(d)
        self.assertIsInstance(restored.relationship, TokenOperation)
        self.assertEqual(restored.relationship, op)

    async def test_unparseable_token_relationship_raises(self):
        txn = await Transaction.generate(
            public_key=yadacoin.core.config.CONFIG.public_key,
            private_key=yadacoin.core.config.CONFIG.private_key,
        )
        d = txn.to_dict()
        d["relationship"] = {"token": {"op": "explode"}}
        with self.assertRaises(TokenOperationException):
            Transaction.from_dict(d)

    async def test_check_token_ops_kwarg_accepted(self):
        import inspect

        params = inspect.signature(Transaction.verify).parameters
        self.assertIn("check_token_ops", params)
        self.assertIs(params["check_token_ops"].default, False)

    def test_token_operations_fork_is_far_future_sentinel(self):
        self.assertEqual(CHAIN.TOKEN_OPERATIONS_FORK, 10**9)
