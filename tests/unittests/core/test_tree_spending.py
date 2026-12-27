"""Identity-tree balance and spending tests (cross-branch atomic swaps).

Wallet discovery includes local branches. Consensus credits only signers
whose membership every validator can establish from the ledger.
"""

import hashlib
import types
import unittest
from logging import getLogger
from unittest.mock import AsyncMock, MagicMock, patch

from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core.block import Block
from yadacoin.core.blockchain import Blockchain
from yadacoin.core.blockchainutils import BlockChainUtils
from yadacoin.core.branchannouncement import BranchAnnouncement
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.keyeventlog import (
    KELException,
    KELHashCollection,
    KeyEvent,
    KeyEventChainStatus,
    KeyEventLog,
    is_branch_link,
    resolve_kel_identity,
)
from yadacoin.core.keyrotation import NodeKeyRotationManager
from yadacoin.core.pqkeychain import pq_kel_key
from yadacoin.core.pqv8 import build_pq_multi_rotation_txn, build_pq_v8_transaction
from yadacoin.core.revocationannouncement import RevocationAnnouncement
from yadacoin.core.transaction import (
    Input,
    InvalidTransactionException,
    MissingInputTransactionException,
    Output,
    TotalValueMismatchException,
    Transaction,
    amount_units,
)

from ..test_setup import AsyncTestCase


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)
        self._it = None

    async def to_list(self, length=None):
        return list(self._rows)

    def __aiter__(self):
        self._it = iter(self._rows)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


def _paths(doc, key):
    values = [doc]
    for part in key.split("."):
        nxt = []
        for cur in values:
            if isinstance(cur, dict):
                if part in cur:
                    nxt.append(cur[part])
            elif isinstance(cur, list):
                for item in cur:
                    if isinstance(item, dict) and part in item:
                        nxt.append(item[part])
        values = nxt
    return values


class _FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    @staticmethod
    def _match(doc, query):
        for key, val in query.items():
            actuals = _paths(doc, key)
            if isinstance(val, dict):
                if "$in" in val:
                    if not any(a in val["$in"] for a in actuals):
                        return False
                elif "$ne" in val:
                    if actuals and all(a == val["$ne"] for a in actuals):
                        return False
                elif "$exists" in val:
                    if val["$exists"] and not actuals:
                        return False
                    if not val["$exists"] and actuals:
                        return False
                else:
                    if not any(a == val for a in actuals):
                        return False
            elif not any(a == val for a in actuals):
                return False
        return True

    def find(self, query, projection=None):
        return _FakeCursor([d for d in self.docs if self._match(d, query)])

    async def find_one(self, query):
        rows = [d for d in self.docs if self._match(d, query)]
        return rows[0] if rows else None


def _fake_config(**collections):
    db = types.SimpleNamespace(**collections)
    return types.SimpleNamespace(mongo=types.SimpleNamespace(async_db=db))


class TestBranchTreeDocHelpers(unittest.IsolatedAsyncioTestCase):
    def test_branch_tree_addresses_from_docs(self):
        docs = [
            {
                "public_key_hash": "1Kp0",
                "prerotated_key_hash": "1Kp1",
                "branch_commit": "1Kp0",
                "branch_commit_next": "1Kp1",
            },
            {
                "public_key_hash": "1Kp1",
                "prerotated_key_hash": "1Kp2",
                "branch_inception_public_key_hash": "1Kp0",
            },
        ]
        addresses = KeyEventLog.branch_tree_addresses_from_docs(docs)
        self.assertEqual(addresses, frozenset({"1Kp0", "1Kp1", "1Kp2"}))

    async def test_get_branch_tree_docs_walks_nested_branches(self):
        docs = [
            {
                "branch_inception_public_key_hash": "1BrA",
                "inception_public_key_hash": "1Inc",
                "counter": 0,
                "public_key_hash": "1A0",
                "prerotated_key_hash": "1A1",
                "branch_commit": "1A0",
                "branch_commit_next": "1A1",
                "id": "root-a",
            },
            {
                "branch_inception_public_key_hash": "1BrA",
                "inception_public_key_hash": "1Inc",
                "counter": 1,
                "public_key_hash": "1A1",
                "prerotated_key_hash": "1A2",
                "id": "entry-a1",
            },
            # nested child branch rooted at a commit of branch A
            {
                "branch_inception_public_key_hash": "1BrC",
                "inception_public_key_hash": "1BrA",
                "counter": 0,
                "public_key_hash": "1C0",
                "prerotated_key_hash": "1C1",
                "id": "root-c",
            },
            # superseded branch must be ignored
            {
                "branch_inception_public_key_hash": "1BrOld",
                "inception_public_key_hash": "1Inc",
                "counter": 0,
                "public_key_hash": "1Old",
                "prerotated_key_hash": "1OldNext",
                "superseded": True,
                "id": "old",
            },
        ]
        coll = _FakeCollection(docs)
        fake = _fake_config(key_event_log=coll)
        with patch("yadacoin.core.keyeventlog.Config", return_value=fake):
            tree = await KeyEventLog.get_branch_tree_docs("1Inc")
        found_addresses = KeyEventLog.branch_tree_addresses_from_docs(tree)
        self.assertIn("1A0", found_addresses)
        self.assertIn("1A2", found_addresses)
        self.assertIn("1C0", found_addresses)
        self.assertNotIn("1Old", found_addresses)

    async def test_get_branch_tree_docs_excludes_revoked_branch_and_descendants(self):
        docs = [
            {
                "branch_inception_public_key_hash": "1BrA",
                "inception_public_key_hash": "1Inc",
                "counter": 0,
                "public_key_hash": "1A0",
                "prerotated_key_hash": "1A1",
                "id": "root-a",
            },
            {
                "branch_inception_public_key_hash": "1BrA",
                "inception_public_key_hash": "1Inc",
                "counter": 1,
                "public_key_hash": "1A1",
                "prerotated_key_hash": "1A2",
                "id": "entry-a1",
            },
            {
                "branch_inception_public_key_hash": "1BrC",
                "inception_public_key_hash": "1BrA",
                "counter": 0,
                "public_key_hash": "1C0",
                "prerotated_key_hash": "1C1",
                "id": "root-c",
            },
            {
                "branch_inception_public_key_hash": "1BrB",
                "inception_public_key_hash": "1Inc",
                "counter": 0,
                "public_key_hash": "1B0",
                "prerotated_key_hash": "1B1",
                "id": "root-b",
            },
        ]
        blocks = _FakeCollection(
            [
                {
                    "index": 10,
                    "transactions": [
                        {
                            "id": "branchA",
                            "relationship": {
                                "branch": {
                                    "prerotated_key_hash": "1BrA",
                                    "twice_prerotated_key_hash": "1A1",
                                }
                            },
                        },
                        {
                            "id": "revA",
                            "relationship": {
                                "revocation": {
                                    "grant_transaction_id": "branchA",
                                    "reason": "key_compromise",
                                    "issued_at": 1,
                                }
                            },
                        },
                    ],
                }
            ]
        )
        fake = _fake_config(
            key_event_log=_FakeCollection(docs),
            blocks=blocks,
            miner_transactions=_FakeCollection([]),
        )
        with patch("yadacoin.core.keyeventlog.Config", return_value=fake):
            tree = await KeyEventLog.get_branch_tree_docs("1Inc")
        addresses = KeyEventLog.branch_tree_addresses_from_docs(tree)
        self.assertIn("1B0", addresses)
        self.assertNotIn("1A0", addresses)
        self.assertNotIn("1A2", addresses)
        self.assertNotIn("1C0", addresses)

    async def test_is_identity_tree_tip(self):
        docs = [
            {
                "branch_inception_public_key_hash": "1BrA",
                "counter": 0,
                "public_key_hash": "1A0",
                "prerotated_key_hash": "1A1",
            },
            {
                "branch_inception_public_key_hash": "1BrA",
                "counter": 1,
                "public_key_hash": "1A1",
                "prerotated_key_hash": "1A2",
            },
            {
                "branch_inception_public_key_hash": "1BrB",
                "counter": 0,
                "public_key_hash": "1B0",
                "prerotated_key_hash": "1B1",
            },
        ]
        with patch.object(
            KeyEventLog,
            "get_branch_tree_docs",
            new=AsyncMock(return_value=docs),
        ):
            self.assertTrue(
                await KeyEventLog.is_identity_tree_tip("1A1", "1Inc")
            )
            # precommitted next tip key is accepted (matches main-tip walk)
            self.assertTrue(
                await KeyEventLog.is_identity_tree_tip("1A2", "1Inc")
            )
            self.assertTrue(
                await KeyEventLog.is_identity_tree_tip("1B0", "1Inc")
            )
            # old tip on the same branch is no longer live
            self.assertFalse(
                await KeyEventLog.is_identity_tree_tip("1A0", "1Inc")
            )
            self.assertFalse(
                await KeyEventLog.is_identity_tree_tip("1Z", "1Inc")
            )
            self.assertFalse(
                await KeyEventLog.is_identity_tree_tip("", "1Inc")
            )


class TestKelAddressesTreeWalk(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        if not hasattr(Config(), "app_log"):
            Config().app_log = getLogger("tornado.application")

    async def test_get_kel_addresses_includes_branch_tree(self):
        log = [
            types.SimpleNamespace(
                inception_public_key_hash="1Inc",
                public_key_hash="1Main0",
                prerotated_key_hash="1Main1",
                twice_prerotated_key_hash="1Main2",
                prev_public_key_hash="",
            )
        ]
        branch_docs = [
            {
                "branch_inception_public_key_hash": "1BrA",
                "counter": 0,
                "public_key_hash": "1Kp0",
                "prerotated_key_hash": "1Kp1",
                "branch_commit": "1Kp0",
                "branch_commit_next": "1Kp1",
            },
            {
                "branch_inception_public_key_hash": "1BrA",
                "counter": 1,
                "public_key_hash": "1Kp1",
                "prerotated_key_hash": "1Kp2",
            },
        ]
        with patch.object(
            KeyEventLog, "get_log", new=AsyncMock(return_value=log)
        ), patch.object(
            KeyEventLog,
            "get_branch_tree_docs",
            new=AsyncMock(return_value=branch_docs),
        ):
            addresses = await KeyEventLog.get_kel_addresses(address="1Main0", onchain_only=False)
            confirmed = await KeyEventLog.get_kel_addresses(address="1Main0", onchain_only=True)
        self.assertNotIn("1Kp1", confirmed)
        self.assertIn("1Main0", confirmed)
        for addr in ("1Main0", "1Main1", "1Kp0", "1Kp1", "1Kp2"):
            self.assertIn(addr, addresses)


class TestInceptionBranchResolution(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        if not hasattr(Config(), "app_log"):
            Config().app_log = getLogger("tornado.application")

    async def test_get_inception_resolves_branch_address_to_main_identity(self):
        inception_txn = {
            "id": "incep_sig",
            "transaction_signature": "incep_sig",
            "public_key": Config().public_key,
            "public_key_hash": "1Inc",
            "inception_public_key_hash": "1Inc",
            "counter": 0,
        }
        branch_doc = {
            "branch_inception_public_key_hash": "1Kp0",
            "inception_public_key_hash": "1Inc",
            "public_key_hash": "1Kp1",
            "prerotated_key_hash": "1Kp2",
            "counter": 1,
        }
        blocks = MagicMock()
        blocks.find_one = AsyncMock(
            side_effect=[None, {"transactions": [inception_txn]}]
        )
        key_event_log = MagicMock()
        key_event_log.find_one = AsyncMock(return_value=branch_doc)
        miner_transactions = MagicMock()
        miner_transactions.find_one = AsyncMock(return_value=None)
        fake = _fake_config(
            blocks=blocks,
            key_event_log=key_event_log,
            miner_transactions=miner_transactions,
        )
        with patch("yadacoin.core.keyeventlog.Config", return_value=fake):
            result = await KeyEventLog.get_inception(address="1Kp1", onchain_only=False)
            key_event_log.find_one.reset_mock()
            blocks.find_one.side_effect = None
            blocks.find_one.return_value = None
            blocks.aggregate.return_value = _FakeCursor([])
            confirmed = await KeyEventLog.get_inception(address="1Kp1", onchain_only=True)
            key_event_log.find_one.assert_not_awaited()
            self.assertIsNone(confirmed)
        self.assertIsNotNone(result)
        self.assertEqual(result.inception_public_key_hash, "1Inc")


class TestCrossKeyAuthBranchTip(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        if not hasattr(Config(), "app_log"):
            Config().app_log = getLogger("tornado.application")
        self.config = Config()
        self.public_key = self.config.public_key

    def _spender(self):
        return Transaction(
            public_key=self.public_key,
            prerotated_key_hash="1BranchNext",
            twice_prerotated_key_hash="1BranchTwice",
            public_key_hash="1BranchTip",
            prev_public_key_hash="1BranchPrev",
            inception_public_key_hash="1Inc",
            transaction_signature="sig-branch-tip",
        )

    async def test_cache_only_tip_cannot_grant_cross_key_credit(self):
        spender = self._spender()
        mock_lb = MagicMock()
        mock_lb.block.index = CHAIN.KEL_CROSS_KEY_SPENDING_FORK + 10
        with patch.object(self.config, "LatestBlock", create=True, new=mock_lb):
            with patch(
                "yadacoin.core.keyeventlog.KeyEventLog._latest_from_inception_tag",
                new=AsyncMock(return_value=None),
            ), patch(
                "yadacoin.core.keyeventlog.KeyEventLog.is_identity_tree_tip",
                new=AsyncMock(return_value=True),
            ):
                ok = await spender.get_kel_cross_key_auth(
                    "1BranchTip", mempool=True
                )
        self.assertFalse(ok)

    async def test_non_tip_branch_address_not_authorized(self):
        spender = self._spender()
        mock_lb = MagicMock()
        mock_lb.block.index = CHAIN.KEL_CROSS_KEY_SPENDING_FORK + 10
        with patch.object(self.config, "LatestBlock", create=True, new=mock_lb):
            with patch(
                "yadacoin.core.keyeventlog.KeyEventLog._latest_from_inception_tag",
                new=AsyncMock(return_value=None),
            ), patch(
                "yadacoin.core.keyeventlog.KeyEventLog.is_identity_tree_tip",
                new=AsyncMock(return_value=False),
            ):
                ok = await spender.get_kel_cross_key_auth(
                    "1OldBranchKey", mempool=True
                )
        self.assertFalse(ok)

    async def test_branch_tip_rejected_before_cross_key_fork(self):
        spender = self._spender()
        mock_lb = MagicMock()
        mock_lb.block.index = CHAIN.KEL_CROSS_KEY_SPENDING_FORK - 2
        with patch.object(self.config, "LatestBlock", create=True, new=mock_lb):
            with patch(
                "yadacoin.core.keyeventlog.KeyEventLog.is_identity_tree_tip",
                new=AsyncMock(return_value=True),
            ):
                ok = await spender.get_kel_cross_key_auth(
                    "1BranchTip", mempool=True
                )
        self.assertFalse(ok)


class TestInputAccounting(AsyncTestCase):
    async def test_signed_rotations_not_tags_or_future_commitments(self):
        first = await build_pq_multi_rotation_txn(
            tip=None, seed_material="spend-test", second_factor="test", outputs=[]
        )
        second = await build_pq_multi_rotation_txn(
            tip=first.expand_multi_rotation_events()[-1], seed_material="spend-test",
            second_factor="test", start_index=2, outputs=[]
        )
        first.verify_rotation_signatures()
        second.verify_rotation_signatures()
        second.inception_public_key_hash = "unrelated"
        second.branch_public_key_hash_path = ["other"]
        first_block = types.SimpleNamespace(index=1, transactions=[first])
        keys = await KeyEventLog.spending_addresses(second, block_index=2, extra_blocks=[first_block])
        self.assertEqual(keys, {r.public_key_hash for t in (first, second) for r in t.rotations})
        self.assertNotIn(second.rotations[-1].prerotated_key_hash, keys)
        with self.assertRaises(KELException):
            await KeyEventLog.spending_addresses(second, block_index=1, extra_blocks=[first_block])
        other = await build_pq_multi_rotation_txn(
            tip=first.expand_multi_rotation_events()[-1], seed_material="other",
            second_factor="test", outputs=[]
        )
        with self.assertRaises(KELException):
            await KeyEventLog.spending_addresses(other, batch_txns=[first])

    def spend(self, key, identity, *parents):
        return Transaction(
            public_key=key,
            transaction_signature="spend-" + key,
            inception_public_key_hash=identity,
            inputs=[Input(uid) for uid in parents],
        )

    async def test_all_recipients_remembered_and_failed_candidate_is_atomic(self):
        used = {}
        a = self.spend("device-a", "alice", "shared")
        b = self.spend("device-b", "bob", "shared")
        await Block.record_input_spends(a, used)
        await Block.record_input_spends(b, used)
        for key in ("device-a", "other-alice-device"):
            with self.assertRaises(InvalidTransactionException):
                await Block.record_input_spends(
                    self.spend(key, "alice", "unused", "shared"), used
                )
        self.assertEqual(used, {"shared": [a, b]})

    async def test_duplicate_input_rejected_in_transaction_and_block(self):
        txn = self.spend("device-a", "alice", "one", "one")
        with self.assertRaisesRegex(InvalidTransactionException, "Duplicate input"):
            await txn.verify()
        with self.assertRaises(InvalidTransactionException):
            await Block.record_input_spends(txn, {})

    async def test_spent_check_distinguishes_tip_batch_and_pending(self):
        bu = BlockChainUtils()
        db = bu.mongo.async_db
        height = CHAIN.KEL_TREE_SPENDING_FORK
        earlier = self.spend("device-a", "alice", "shared")
        block = types.SimpleNamespace(index=height, transactions=[earlier])
        lookup = dict(input_ids=["shared"], public_key="other", spender_inception="alice")
        with patch.object(db, "blocks", MagicMock()) as blocks, patch.object(
            db, "miner_transactions", MagicMock()
        ) as pending:
            blocks.aggregate.return_value = _FakeCursor([])
            self.assertTrue(await bu.is_input_spent(**lookup, from_index=height + 1, extra_blocks=[block]))
            self.assertFalse(await bu.is_input_spent(**lookup, from_index=height, extra_blocks=[block]))
            self.assertTrue(await bu.is_input_spent(**lookup, batch_txns=[earlier], inc_mempool=True))
            pending.find.return_value = _FakeCursor([earlier.to_dict()])
            self.assertTrue(await bu.is_input_spent(**lookup, inc_mempool=True))
            self.assertFalse(await bu.is_input_spent(**lookup))
            blocks.aggregate.return_value = _FakeCursor([
                {"index": height, "transactions": earlier.to_dict()}
            ])
            self.assertTrue(await bu.is_input_spent(**lookup))
            replacement = types.SimpleNamespace(index=height, transactions=[])
            self.assertFalse(await bu.is_input_spent(**lookup, from_index=height + 1, extra_blocks=[replacement]))

    async def test_identity_lookup_failure_does_not_clear_spend(self):
        with patch("yadacoin.core.keyeventlog.public_key_address", side_effect=lambda key: key), patch.object(
            KeyEventLog, "get_inception", side_effect=RuntimeError("unavailable")
        ):
            with self.assertRaises(RuntimeError):
                await KeyEventLog.kel_spend_conflict("one", "two")

    async def test_signed_mixed_parent_and_pending_spends(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        height = CHAIN.KEL_TREE_SPENDING_FORK
        config.LatestBlock = types.SimpleNamespace(block=types.SimpleNamespace(index=height - 1))
        block = types.SimpleNamespace(index=height, public_key="")
        alice, bob, recipient = [pq_kel_key("mixed", "test", i) for i in range(3)]
        parent = Transaction(
            transaction_signature="mixed-parent",
            public_key=recipient[1].hex(),
            outputs=[Output(alice[2], 0.1), Output(alice[2], 0.2), Output(bob[2], 9)],
        )
        db = config.mongo.async_db
        row = {"id": "tree-funding", "index": height - 1, "transactions": [parent.to_dict()]}
        await db.blocks.insert_one(row)
        self.addAsyncCleanup(db.blocks.delete_one, {"_id": row["_id"]})

        async def transfer(key, value, fee=0):
            return await build_pq_v8_transaction(
                inputs=[parent.transaction_signature], outputs=[{"to": recipient[2], "value": value}],
                fee=fee, private_key=key[0], public_key=key[1], txn_time=1,
            )

        valid = await transfer(alice, 0.2, 0.1)
        valid.inception_public_key_hash = bob[2]
        await valid.verify(block=block)
        for amount in (0.30000001, 9.3):
            over = await transfer(alice, amount)
            over.inception_public_key_hash = bob[2]
            with self.assertRaises(TotalValueMismatchException):
                await over.verify(block=block)

        await db.miner_transactions.insert_one(valid.to_dict())
        self.addAsyncCleanup(db.miner_transactions.delete_one, {"id": valid.transaction_signature})
        await valid.verify(mempool=True)  # self revalidation
        other = await transfer(alice, 0.3)
        with self.assertRaisesRegex(InvalidTransactionException, "already spent"):
            await other.verify(mempool=True)
        await other.verify(block=block)  # pending transactions are not consensus
        independent = await transfer(bob, 9)
        await independent.verify(mempool=True)

        # Generate a real signed template. Both recipients are independent;
        # only one of Alice's two transfers may contribute a fee to the miner.
        miner = pq_kel_key("miner", "test", 0)
        config.kel_manager = types.SimpleNamespace(node_pq_keypair=lambda: miner[:2])
        config.log_level = "INFO"
        config.network = "regnet"
        conflict = await transfer(alice, 0.1, 0.2)
        previous = types.SimpleNamespace(index=height - 1, time=1, hash="00" * 32)
        with patch("yadacoin.core.block.NodesTester.successful_nodes", []), patch.object(
            Transaction, "handle_exception", new_callable=AsyncMock
        ):
            template = await Block.generate(
                [t.to_dict() for t in (valid, independent, conflict)],
                index=height, prev_hash=previous.hash, target=CHAIN.MAX_TARGET, force_time=2,
            )
        self.assertEqual(len(template.transactions), 3)
        coinbase = template.get_coinbase()
        self.assertEqual(amount_units(coinbase.outputs[0].value), amount_units(CHAIN.get_block_reward(height)) + amount_units(0.1))
        template.hash = "00" * 32
        template.sign_pq_block(*miner[:2])
        with patch.object(Block, "generate_hash_from_header", return_value=template.hash), patch.object(
            CHAIN, "get_target_10min", return_value=CHAIN.MAX_TARGET
        ):
            self.assertTrue(await Blockchain.test_block(template, simulate_last_block=previous))
            coinbase.outputs[0].value = round(coinbase.outputs[0].value + 0.00000001, 8)
            with self.assertRaises(TotalValueMismatchException):
                await template.verify()
        await db.blocks.delete_one({"_id": row["_id"]})
        with self.assertRaises(MissingInputTransactionException):
            await valid.verify(block=block)  # cached input is no longer in the chain
        await valid.verify(block=block, batch_txns=[parent, valid])
        with self.assertRaises(MissingInputTransactionException):
            await valid.verify(block=block, extra_blocks=[types.SimpleNamespace(index=height + 1, transactions=[parent])])

    async def test_signed_rotation_consumes_earlier_signers_once(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        db = config.mongo.async_db
        height = CHAIN.KEL_TREE_SPENDING_FORK
        config.LatestBlock = types.SimpleNamespace(block=types.SimpleNamespace(index=height))
        block = types.SimpleNamespace(index=height, public_key="")
        seed = dict(seed_material="tree-ledger", second_factor="test")
        first = await build_pq_multi_rotation_txn(tip=None, outputs=[], **seed)
        recipient = pq_kel_key("recipient", "test", 0)[2]
        parent = Transaction(
            transaction_signature="rotation-funding", public_key=first.public_key,
            outputs=[Output(first.public_key_hash, 2), Output(first.prerotated_key_hash, 3), Output(recipient, 8)],
        )
        row = {"id": "tree-history", "index": height - 1, "transactions": [first.to_dict(), parent.to_dict()]}
        await db.blocks.insert_one(row)
        self.addAsyncCleanup(db.blocks.delete_one, {"_id": row["_id"]})
        signed = await build_pq_multi_rotation_txn(
            tip=first.expand_multi_rotation_events()[-1], outputs=[{"to": recipient, "value": 4}],
            inputs=[Input(parent.transaction_signature, parent)], start_index=2,
            spending_addresses={first.public_key_hash}, fee=0.2, masternode_fee=0.3, **seed
        )
        self.assertEqual(signed.outputs[0].value, 0.5)
        await signed.verify(block=block)
        row = {"id": "tree-second", "index": height, "transactions": [signed.to_dict()]}
        await db.blocks.insert_one(row)
        self.addAsyncCleanup(db.blocks.delete_one, {"_id": row["_id"]})
        next_spend = await build_pq_multi_rotation_txn(
            tip=signed.expand_multi_rotation_events()[-1], outputs=[{"to": recipient, "value": 5}],
            inputs=[Input(parent.transaction_signature, parent)], start_index=4,
            spending_addresses={first.public_key_hash, first.prerotated_key_hash}, **seed
        )
        block.index += 1
        with self.assertRaisesRegex(InvalidTransactionException, "already spent"):
            await next_spend.verify(block=block)

    def test_ledger_amounts_are_nonnegative_finite_and_exact(self):
        self.assertEqual(amount_units(0.00000001), 1)
        for value in (-1, 0.000000001, float("nan"), float("inf")):
            with self.assertRaises(InvalidTransactionException):
                amount_units(value)

    @staticmethod
    def _secp_key(label):
        private_key = hashlib.sha256(label.encode()).digest()
        key = PrivateKey(private_key)
        public_key = key.public_key.format(compressed=True).hex()
        address = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key)))
        return private_key.hex(), public_key, address

    @staticmethod
    async def _v7(
        key,
        pre,
        twice,
        prev,
        *,
        outputs,
        inputs=None,
        relationship="",
        txn_time=1,
        fee=0.0,
        masternode_fee=0.0,
    ):
        relationship_hash = ""
        if relationship:
            raw = (
                relationship.to_string()
                if hasattr(relationship, "to_string")
                else relationship
            )
            relationship_hash = hashlib.sha256(raw.encode()).hexdigest()
        txn = Transaction(
            txn_time=txn_time,
            version=7,
            public_key=key[1],
            public_key_hash=key[2],
            prerotated_key_hash=pre[2],
            twice_prerotated_key_hash=twice[2],
            prev_public_key_hash=prev[2] if prev else "",
            inputs=[Input(uid) for uid in (inputs or [])],
            outputs=[Output(to, value) for to, value in outputs],
            fee=fee,
            masternode_fee=masternode_fee,
            relationship=relationship,
            relationship_hash=relationship_hash,
            rid="",
            dh_public_key="",
        )
        txn.hash = await txn.generate_hash()
        txn.transaction_signature = NodeKeyRotationManager._sign(key[0], txn.hash)
        return txn

    async def test_onchain_branch_siblings_spend_identity_funds(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        height = CHAIN.KEL_TREE_SPENDING_FORK + 20
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=height - 1)
        )
        db = config.mongo.async_db
        main = [self._secp_key(f"branch-main-{i}") for i in range(9)]
        alpha = [self._secp_key(f"branch-alpha-{i}") for i in range(4)]
        beta = [self._secp_key(f"branch-beta-{i}") for i in range(4)]
        outsider = self._secp_key("branch-outsider")
        recipient = self._secp_key("branch-recipient")
        recipient2 = self._secp_key("branch-recipient-2")

        # Main identity chain: inception, branch-alpha announcement pair,
        # branch-beta announcement pair.
        inception = await self._v7(
            main[0], main[1], main[2], None, outputs=[(main[1][2], 0.0)]
        )
        announce_alpha = await self._v7(
            main[1],
            main[2],
            main[3],
            main[0],
            outputs=[(main[2][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=alpha[0][2],
                twice_prerotated_key_hash=alpha[1][2],
                type="device",
            ),
        )
        confirm_alpha = await self._v7(
            main[2], main[3], main[4], main[1], outputs=[(main[3][2], 0.0)]
        )
        announce_beta = await self._v7(
            main[3],
            main[4],
            main[5],
            main[2],
            outputs=[(main[4][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=beta[0][2],
                twice_prerotated_key_hash=beta[1][2],
                type="device",
            ),
        )
        confirm_beta = await self._v7(
            main[4], main[5], main[6], main[3], outputs=[(main[5][2], 0.0)]
        )
        funding = Transaction(
            transaction_signature="branch-funding-parent",
            public_key=outsider[1],
            outputs=[
                Output(alpha[0][2], 2.0),
                Output(alpha[1][2], 3.0),
                Output(outsider[2], 1.0),
            ],
        )
        rows = [
            {
                "id": "branch-block-1",
                "index": height - 6,
                "hash": "b1",
                "transactions": [inception.to_dict()],
            },
            {
                "id": "branch-block-2",
                "index": height - 5,
                "hash": "b2",
                "transactions": [announce_alpha.to_dict(), confirm_alpha.to_dict()],
            },
            {
                "id": "branch-block-3",
                "index": height - 4,
                "hash": "b3",
                "transactions": [announce_beta.to_dict(), confirm_beta.to_dict()],
            },
            {
                "id": "branch-block-4",
                "index": height - 3,
                "hash": "b4",
                "transactions": [funding.to_dict()],
            },
        ]
        await db.blocks.insert_many(rows)
        self.addAsyncCleanup(
            db.blocks.delete_many, {"index": {"$in": [r["index"] for r in rows]}}
        )
        block = types.SimpleNamespace(index=height, public_key="")

        # Branch alpha root spend: predecessor is the signing announcement.
        alpha_spend = await self._v7(
            alpha[0],
            alpha[1],
            alpha[2],
            main[1],
            inputs=[funding.transaction_signature],
            outputs=[(recipient[2], 1.0), (alpha[1][2], 4.0)],
        )
        alpha_confirm = await self._v7(
            alpha[1], alpha[2], alpha[3], alpha[0], outputs=[(alpha[2][2], 0.0)]
        )
        self.assertTrue(is_branch_link(announce_alpha, alpha_spend))
        info = await resolve_kel_identity(alpha_spend)
        self.assertEqual(info["root"], main[0][2])
        self.assertEqual(
            [announcement.transaction_signature for announcement in info["announcements"]],
            [announce_alpha.transaction_signature],
        )
        self.assertTrue(info["branch"])
        await alpha_spend.verify(block=block, batch_txns=[alpha_spend, alpha_confirm])

        # Full KEL scenario validation (block-level init_async path).
        collection = KELHashCollection()
        for entry in (alpha_spend, alpha_confirm):
            collection.add(entry)
        key_event = KeyEvent(alpha_spend, status=KeyEventChainStatus.MEMPOOL)
        await key_event.verify(
            batch_txns=[alpha_spend, alpha_confirm], block_index=height
        )
        await KeyEventLog.init_async(
            key_event,
            collection,
            block_index=height,
            batch_txns=[alpha_spend, alpha_confirm],
            use_mempool=False,
        )

        # Put the branch spend on-chain.
        branch_row = {
            "id": "branch-block-5",
            "index": height - 2,
            "hash": "b5",
            "transactions": [alpha_spend.to_dict(), alpha_confirm.to_dict()],
        }
        await db.blocks.insert_one(branch_row)
        self.addAsyncCleanup(db.blocks.delete_one, {"_id": branch_row["_id"]})

        # Sibling branch beta spends alpha's change output (cross-key, same id).
        beta_spend = await self._v7(
            beta[0],
            beta[1],
            beta[2],
            main[3],
            inputs=[alpha_spend.transaction_signature],
            outputs=[(recipient2[2], 3.0), (beta[1][2], 1.0)],
        )
        await beta_spend.verify(block=block)

        # Main-chain tip can spend a branch-owned output.
        main_spend = await self._v7(
            main[5],
            main[6],
            main[7],
            main[4],
            inputs=[alpha_spend.transaction_signature],
            outputs=[(recipient2[2], 3.0), (main[6][2], 1.0)],
        )
        await main_spend.verify(block=block)

        # Mine the sibling spend + its confirming half through the real block
        # generation and inbound validation pipeline.
        beta_confirm = await self._v7(
            beta[1], beta[2], beta[3], beta[0], outputs=[(beta[2][2], 0.0)]
        )
        prev_row = {"id": "branch-block-6", "index": height - 1, "hash": "00" * 32, "transactions": []}
        await db.blocks.insert_one(prev_row)
        self.addAsyncCleanup(db.blocks.delete_many, {"id": "branch-block-6"})
        miner_key = pq_kel_key("branch-miner", "test", 0)
        config.kel_manager = types.SimpleNamespace(
            node_pq_keypair=lambda: miner_key[:2]
        )
        config.log_level = "INFO"
        config.network = "regnet"
        previous = types.SimpleNamespace(index=height - 1, time=1, hash="00" * 32)
        with patch("yadacoin.core.block.NodesTester.successful_nodes", []), patch.object(
            Transaction, "handle_exception", new_callable=AsyncMock
        ):
            template = await Block.generate(
                [beta_spend.to_dict(), beta_confirm.to_dict()],
                index=height,
                prev_hash=previous.hash,
                target=CHAIN.MAX_TARGET,
                force_time=2,
            )
        self.assertEqual(len(template.transactions), 3)
        template.hash = "00" * 32
        template.sign_pq_block(*miner_key[:2])
        with patch.object(
            Block, "generate_hash_from_header", return_value=template.hash
        ), patch.object(CHAIN, "get_target_10min", return_value=CHAIN.MAX_TARGET):
            self.assertTrue(
                await Blockchain.test_block(template, simulate_last_block=previous)
            )

        # Same identity cannot consume an already-spent parent from another branch.
        replay = await self._v7(
            beta[0],
            beta[1],
            beta[2],
            main[3],
            inputs=[funding.transaction_signature],
            outputs=[(recipient2[2], 5.0)],
        )
        with self.assertRaisesRegex(InvalidTransactionException, "already spent"):
            await replay.verify(block=block)

        # Outsider branch key can never spend identity outputs.
        forged = await self._v7(
            outsider,
            alpha[1],
            alpha[2],
            main[1],
            inputs=[alpha_spend.transaction_signature],
            outputs=[(recipient2[2], 4.0)],
        )
        with self.assertRaises((InvalidTransactionException, KELException)):
            await forged.verify(block=block)

        # Revoke branch beta's announcement on the main chain.
        revoke = await self._v7(
            main[5],
            main[6],
            main[7],
            main[4],
            outputs=[(main[6][2], 0.0)],
            relationship=RevocationAnnouncement(
                grant_transaction_id=announce_beta.transaction_signature,
                issued_at=2,
                reason="key_compromise",
            ),
        )
        revoke_confirm = await self._v7(
            main[6], main[7], main[8], main[5], outputs=[(main[7][2], 0.0)]
        )
        await db.blocks.update_one(
            {"id": "branch-block-6"},
            {"$set": {"transactions": [revoke.to_dict(), revoke_confirm.to_dict()]}},
        )
        with self.assertRaisesRegex(InvalidTransactionException, "revoked"):
            await beta_spend.verify(block=block)

    async def test_v8_fused_branch_roots_spend_and_validate_in_blocks(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        height = CHAIN.KEL_TREE_SPENDING_FORK + 50
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=height - 1)
        )
        db = config.mongo.async_db
        main = [self._secp_key(f"v8-branch-main-{i}") for i in range(8)]
        outsider = self._secp_key("v8-branch-outsider")
        recipient = self._secp_key("v8-branch-recipient")
        recipient2 = self._secp_key("v8-branch-recipient-2")
        alpha_seed = "v8-identity-branch-alpha"
        beta_seed = "v8-identity-branch-beta"
        alpha_keys = [pq_kel_key(alpha_seed, "test", i) for i in range(5)]
        beta_keys = [pq_kel_key(beta_seed, "test", i) for i in range(5)]

        inception = await self._v7(
            main[0], main[1], main[2], None, outputs=[(main[1][2], 0.0)]
        )
        announce_alpha = await self._v7(
            main[1],
            main[2],
            main[3],
            main[0],
            outputs=[(main[2][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=alpha_keys[0][2],
                twice_prerotated_key_hash=alpha_keys[1][2],
                type="device",
            ),
        )
        confirm_alpha = await self._v7(
            main[2], main[3], main[4], main[1], outputs=[(main[3][2], 0.0)]
        )
        announce_beta = await self._v7(
            main[3],
            main[4],
            main[5],
            main[2],
            outputs=[(main[4][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=beta_keys[0][2],
                twice_prerotated_key_hash=beta_keys[1][2],
                type="device",
            ),
        )
        confirm_beta = await self._v7(
            main[4], main[5], main[6], main[3], outputs=[(main[5][2], 0.0)]
        )
        funding = Transaction(
            transaction_signature="v8-branch-funding-parent",
            public_key=outsider[1],
            outputs=[
                Output(alpha_keys[0][2], 2.0),
                Output(alpha_keys[1][2], 3.0),
                Output(outsider[2], 1.0),
            ],
        )
        rows = [
            {"id": "v8-block-1", "index": height - 6, "hash": "v1", "transactions": [inception.to_dict()]},
            {"id": "v8-block-2", "index": height - 5, "hash": "v2", "transactions": [announce_alpha.to_dict(), confirm_alpha.to_dict()]},
            {"id": "v8-block-3", "index": height - 4, "hash": "v3", "transactions": [announce_beta.to_dict(), confirm_beta.to_dict()]},
            {"id": "v8-block-4", "index": height - 3, "hash": "v4", "transactions": [funding.to_dict()]},
        ]
        await db.blocks.insert_many(rows)
        self.addAsyncCleanup(
            db.blocks.delete_many, {"index": {"$in": [r["index"] for r in rows]}}
        )
        block = types.SimpleNamespace(index=height, public_key="")

        # PQ v8 branch-alpha root spend: fused rotations[0] is the branch
        # spend, rotations[1] is the confirming half signed by the committed
        # second branch key.
        alpha_txn = await build_pq_multi_rotation_txn(
            tip=None,
            prev_public_key_hash=announce_alpha.public_key_hash,
            inception_public_key_hash=main[0][2],
            seed_material=alpha_seed,
            second_factor="test",
            start_index=0,
            rotations=2,
            inputs=[Input(funding.transaction_signature, funding)],
            outputs=[{"to": recipient[2], "value": 1.0}],
            fee=0.1,
            spending_addresses={
                alpha_keys[0][2],
                alpha_keys[1][2],
                alpha_keys[2][2],
            },
            txn_time=2,
        )
        self.assertEqual(alpha_txn.version, CHAIN.MULTI_ROTATION_TXN_VERSION)
        self.assertEqual(alpha_txn.rotations[0].public_key_hash, alpha_keys[0][2])
        self.assertEqual(alpha_txn.rotations[1].public_key_hash, alpha_keys[1][2])
        self.assertTrue(is_branch_link(announce_alpha, alpha_txn.rotations[0]))
        info = await resolve_kel_identity(alpha_txn)
        self.assertEqual(info["root"], main[0][2])
        self.assertTrue(info["branch"])
        await alpha_txn.verify(block=block)
        # Change went to the first precommitted branch key.
        self.assertIn(
            (alpha_keys[1][2], 3.9),
            [(o.to, o.value) for o in alpha_txn.outputs],
        )

        alpha_row = {
            "id": "v8-block-5",
            "index": height - 2,
            "hash": "v5",
            "transactions": [alpha_txn.to_dict()],
        }
        await db.blocks.insert_one(alpha_row)
        self.addAsyncCleanup(db.blocks.delete_one, {"_id": alpha_row["_id"]})

        # Sibling PQ v8 branch spends alpha's branch-owned change output.
        beta_txn = await build_pq_multi_rotation_txn(
            tip=None,
            prev_public_key_hash=announce_beta.public_key_hash,
            inception_public_key_hash=main[0][2],
            seed_material=beta_seed,
            second_factor="test",
            start_index=0,
            rotations=2,
            inputs=[Input(alpha_txn.transaction_signature, alpha_txn)],
            outputs=[{"to": recipient2[2], "value": 3.0}],
            spending_addresses={key[2] for key in alpha_keys},
            txn_time=3,
        )
        await beta_txn.verify(block=block)

        # Same identity cannot spend the already-consumed parent from the
        # sibling PQ branch.
        replay = await build_pq_multi_rotation_txn(
            tip=None,
            prev_public_key_hash=announce_beta.public_key_hash,
            inception_public_key_hash=main[0][2],
            seed_material=beta_seed,
            second_factor="test",
            start_index=0,
            rotations=2,
            inputs=[Input(funding.transaction_signature, funding)],
            outputs=[{"to": recipient2[2], "value": 5.0}],
            spending_addresses={key[2] for key in alpha_keys},
            txn_time=4,
        )
        with self.assertRaisesRegex(InvalidTransactionException, "already spent"):
            await replay.verify(block=block)

        # Real block generation + inbound validation for the fused PQ branch.
        prev_row = {
            "id": "v8-block-6",
            "index": height - 1,
            "hash": "00" * 32,
            "transactions": [],
        }
        await db.blocks.insert_one(prev_row)
        self.addAsyncCleanup(db.blocks.delete_one, {"id": "v8-block-6"})
        miner_key = pq_kel_key("v8-branch-miner", "test", 0)
        config.kel_manager = types.SimpleNamespace(
            node_pq_keypair=lambda: miner_key[:2]
        )
        config.log_level = "INFO"
        config.network = "regnet"
        previous = types.SimpleNamespace(index=height - 1, time=1, hash="00" * 32)
        with patch("yadacoin.core.block.NodesTester.successful_nodes", []), patch.object(
            Transaction, "handle_exception", new_callable=AsyncMock
        ):
            template = await Block.generate(
                [beta_txn.to_dict()],
                index=height,
                prev_hash=previous.hash,
                target=CHAIN.MAX_TARGET,
                force_time=2,
            )
        self.assertEqual(len(template.transactions), 2)
        template.hash = "00" * 32
        template.sign_pq_block(*miner_key[:2])
        with patch.object(
            Block, "generate_hash_from_header", return_value=template.hash
        ), patch.object(CHAIN, "get_target_10min", return_value=CHAIN.MAX_TARGET):
            self.assertTrue(
                await Blockchain.test_block(template, simulate_last_block=previous)
            )

        # On-chain revocation of the PQ branch announcement rejects the v8
        # branch spend at the identity-resolution layer.
        revoke = await self._v7(
            main[5],
            main[6],
            main[7],
            main[4],
            outputs=[(main[6][2], 0.0)],
            relationship=RevocationAnnouncement(
                grant_transaction_id=announce_beta.transaction_signature,
                issued_at=2,
                reason="key_compromise",
            ),
        )
        await db.blocks.update_one(
            {"id": "v8-block-6"},
            {"$set": {"transactions": [revoke.to_dict()]}},
        )
        with self.assertRaisesRegex(InvalidTransactionException, "revoked"):
            await beta_txn.verify(block=block)

    async def _mine_and_check(self, config, txns, *, index, prev_row, miner_key):
        previous = types.SimpleNamespace(index=index - 1, time=1, hash=prev_row["hash"])
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=index - 1)
        )
        config.kel_manager = types.SimpleNamespace(
            node_pq_keypair=lambda: miner_key[:2]
        )
        config.log_level = "INFO"
        config.network = "regnet"
        with patch("yadacoin.core.block.NodesTester.successful_nodes", []), patch.object(
            Transaction, "handle_exception", new_callable=AsyncMock
        ):
            template = await Block.generate(
                [t.to_dict() for t in txns],
                index=index,
                prev_hash=previous.hash,
                target=CHAIN.MAX_TARGET,
                force_time=2,
            )
        template.hash = "00" * 32
        template.sign_pq_block(*miner_key[:2])
        with patch.object(
            Block, "generate_hash_from_header", return_value=template.hash
        ), patch.object(CHAIN, "get_target_10min", return_value=CHAIN.MAX_TARGET):
            await template.verify()
            self.assertTrue(
                await Blockchain.test_block(template, simulate_last_block=previous)
            )
        return template

    async def test_branch_root_requires_activation_height(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        fork = CHAIN.KEL_TREE_SPENDING_FORK
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=fork - 2)
        )
        db = config.mongo.async_db
        main = [self._secp_key(f"gate-main-{i}") for i in range(7)]
        alpha = [self._secp_key(f"gate-alpha-{i}") for i in range(4)]
        outsider = self._secp_key("gate-outsider")
        recipient = self._secp_key("gate-recipient")
        pq_seed = "gate-pq-branch"
        pq_keys = [pq_kel_key(pq_seed, "test", i) for i in range(4)]
        inception = await self._v7(
            main[0], main[1], main[2], None, outputs=[(main[1][2], 0.0)]
        )
        announce_alpha = await self._v7(
            main[1],
            main[2],
            main[3],
            main[0],
            outputs=[(main[2][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=alpha[0][2],
                twice_prerotated_key_hash=alpha[1][2],
                type="device",
            ),
        )
        confirm_alpha = await self._v7(
            main[2], main[3], main[4], main[1], outputs=[(main[3][2], 0.0)]
        )
        announce_pq = await self._v7(
            main[3],
            main[4],
            main[5],
            main[2],
            outputs=[(main[4][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=pq_keys[0][2],
                twice_prerotated_key_hash=pq_keys[1][2],
                type="device",
            ),
        )
        confirm_pq = await self._v7(
            main[4], main[5], main[6], main[3], outputs=[(main[5][2], 0.0)]
        )
        funding_v7 = Transaction(
            transaction_signature="gate-v7-funding",
            public_key=outsider[1],
            outputs=[Output(alpha[0][2], 2.0), Output(outsider[2], 1.0)],
        )
        funding_v8 = Transaction(
            transaction_signature="gate-v8-funding",
            public_key=outsider[1],
            outputs=[
                Output(pq_keys[0][2], 2.0),
                Output(pq_keys[1][2], 3.0),
                Output(outsider[2], 1.0),
            ],
        )
        rows = [
            {"id": "gate-b1", "index": fork - 6, "hash": "g1", "transactions": [inception.to_dict()]},
            {"id": "gate-b2", "index": fork - 5, "hash": "g2", "transactions": [announce_alpha.to_dict(), confirm_alpha.to_dict()]},
            {"id": "gate-b3", "index": fork - 4, "hash": "g3", "transactions": [announce_pq.to_dict(), confirm_pq.to_dict()]},
            {"id": "gate-b4", "index": fork - 3, "hash": "g4", "transactions": [funding_v7.to_dict()]},
            {"id": "gate-b5", "index": fork - 2, "hash": "g5", "transactions": [funding_v8.to_dict()]},
        ]
        await db.blocks.insert_many(rows)
        self.addAsyncCleanup(
            db.blocks.delete_many, {"index": {"$in": [r["index"] for r in rows]}}
        )
        v7_spend = await self._v7(
            alpha[0],
            alpha[1],
            alpha[2],
            main[1],
            inputs=[funding_v7.transaction_signature],
            outputs=[(recipient[2], 2.0)],
        )
        with self.assertRaisesRegex(InvalidTransactionException, "fork"):
            await v7_spend.verify(
                block=types.SimpleNamespace(index=fork - 1, public_key="")
            )
        await v7_spend.verify(block=types.SimpleNamespace(index=fork, public_key=""))
        v8_spend = await build_pq_multi_rotation_txn(
            tip=None,
            prev_public_key_hash=announce_pq.public_key_hash,
            inception_public_key_hash=main[0][2],
            seed_material=pq_seed,
            second_factor="test",
            start_index=0,
            rotations=2,
            inputs=[Input(funding_v8.transaction_signature, funding_v8)],
            outputs=[{"to": recipient[2], "value": 1.0}],
            spending_addresses={k[2] for k in pq_keys},
            txn_time=2,
        )
        with self.assertRaisesRegex(Exception, "fork"):
            await v8_spend.verify(
                block=types.SimpleNamespace(index=fork - 1, public_key="")
            )
        await v8_spend.verify(block=types.SimpleNamespace(index=fork, public_key=""))

    async def test_v8_pq_announcement_device_spend_and_revocation(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        height = CHAIN.KEL_TREE_SPENDING_FORK + 40
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=height - 1)
        )
        db = config.mongo.async_db
        main_secp = self._secp_key("v8-ann-main-secp")
        main_seed = "v8-ann-main-pq"
        main_pq = [pq_kel_key(main_seed, "test", i) for i in range(7)]
        device_seed = "v8-ann-device"
        device_pq = [pq_kel_key(device_seed, "test", i) for i in range(4)]
        outsider = self._secp_key("v8-ann-outsider")
        recipient = self._secp_key("v8-ann-recipient")
        miner_key = pq_kel_key("v8-ann-miner", "test", 0)

        inception = await self._v7(
            main_secp,
            main_pq[1],
            main_pq[2],
            None,
            outputs=[(main_pq[1][2], 0.0)],
        )
        inclusion_row = {
            "id": "v8-ann-b0",
            "index": height - 5,
            "hash": "00" * 32,
            "transactions": [inception.to_dict()],
        }
        await db.blocks.insert_one(inclusion_row)
        self.addAsyncCleanup(
            db.blocks.delete_many, {"id": {"$in": ["v8-ann-b0", "v8-ann-b1", "v8-ann-b2", "v8-ann-b3", "v8-ann-b4"]}}
        )

        announce = await build_pq_multi_rotation_txn(
            tip=types.SimpleNamespace(public_key_hash=main_secp[2], counter=0),
            seed_material=main_seed,
            second_factor="test",
            start_index=1,
            rotations=2,
            outputs=[{"to": main_pq[2][2], "value": 0.0}],
            relationship=BranchAnnouncement(
                prerotated_key_hash=device_pq[0][2],
                twice_prerotated_key_hash=device_pq[1][2],
                type="device",
            ),
            inception_public_key_hash=main_secp[2],
            txn_time=2,
        )
        self.assertEqual(
            announce.rotations[0].public_key_hash, main_pq[1][2]
        )
        self.assertEqual(announce.rotations[0].prev_public_key_hash, main_secp[2])
        await announce.verify(
            block=types.SimpleNamespace(index=height, public_key=""),
            check_branch_announcement=True,
        )
        template = await self._mine_and_check(
            config,
            [announce],
            index=height - 4,
            prev_row=inclusion_row,
            miner_key=miner_key,
        )
        self.assertEqual(len(template.transactions), 2)
        await db.blocks.insert_one(
            {
                "id": "v8-ann-b1",
                "index": height - 4,
                "hash": "00" * 32,
                "transactions": [announce.to_dict()],
            }
        )

        funding = Transaction(
            transaction_signature="v8-ann-funding",
            public_key=outsider[1],
            outputs=[
                Output(device_pq[0][2], 2.0),
                Output(device_pq[1][2], 3.0),
                Output(outsider[2], 1.0),
            ],
        )
        funding_row = {
            "id": "v8-ann-b2",
            "index": height - 3,
            "hash": "00" * 32,
            "transactions": [funding.to_dict()],
        }
        await db.blocks.insert_one(funding_row)
        device_spend = await build_pq_multi_rotation_txn(
            tip=None,
            prev_public_key_hash=announce.rotations[0].public_key_hash,
            inception_public_key_hash=main_secp[2],
            seed_material=device_seed,
            second_factor="test",
            start_index=0,
            rotations=2,
            inputs=[Input(funding.transaction_signature, funding)],
            outputs=[{"to": recipient[2], "value": 1.0}],
            spending_addresses={k[2] for k in device_pq},
            txn_time=3,
        )
        info = await resolve_kel_identity(device_spend)
        self.assertEqual(info["root"], main_secp[2])
        self.assertTrue(info["branch"])
        await device_spend.verify(
            block=types.SimpleNamespace(index=height, public_key="")
        )
        device_template = await self._mine_and_check(
            config,
            [device_spend],
            index=height - 2,
            prev_row=funding_row,
            miner_key=miner_key,
        )
        self.assertEqual(len(device_template.transactions), 2)

        revoke = await build_pq_multi_rotation_txn(
            tip=types.SimpleNamespace(public_key_hash=main_pq[2][2], counter=1),
            seed_material=main_seed,
            second_factor="test",
            start_index=3,
            rotations=2,
            outputs=[{"to": main_pq[4][2], "value": 0.0}],
            relationship=RevocationAnnouncement(
                grant_transaction_id=announce.transaction_signature,
                issued_at=3,
                reason="key_compromise",
            ),
            inception_public_key_hash=main_secp[2],
            txn_time=4,
        )
        await revoke.verify(block=types.SimpleNamespace(index=height, public_key=""))
        await db.blocks.insert_one(
            {
                "id": "v8-ann-b4",
                "index": height - 1,
                "hash": "rev",
                "transactions": [revoke.to_dict()],
            }
        )
        with self.assertRaisesRegex(InvalidTransactionException, "revoked"):
            await device_spend.verify(
                block=types.SimpleNamespace(index=height, public_key="")
            )

    async def test_nested_branch_spends_and_revocation(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        height = CHAIN.KEL_TREE_SPENDING_FORK + 70
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=height - 1)
        )
        db = config.mongo.async_db
        main = [self._secp_key(f"nest-main-{i}") for i in range(5)]
        alpha = [self._secp_key(f"nest-alpha-{i}") for i in range(6)]
        gamma = [self._secp_key(f"nest-gamma-{i}") for i in range(4)]
        outsider = self._secp_key("nest-outsider")
        recipient = self._secp_key("nest-recipient")
        recipient2 = self._secp_key("nest-recipient-2")
        inception = await self._v7(
            main[0], main[1], main[2], None, outputs=[(main[1][2], 0.0)]
        )
        announce = await self._v7(
            main[1],
            main[2],
            main[3],
            main[0],
            outputs=[(main[2][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=alpha[0][2],
                twice_prerotated_key_hash=alpha[1][2],
                type="device",
            ),
        )
        confirm = await self._v7(
            main[2], main[3], main[4], main[1], outputs=[(main[3][2], 0.0)]
        )
        funding = Transaction(
            transaction_signature="nest-funding",
            public_key=outsider[1],
            outputs=[Output(alpha[0][2], 2.0), Output(alpha[1][2], 3.0), Output(outsider[2], 1.0)],
        )
        rows = [
            {"id": "nest-b1", "index": height - 6, "hash": "n1", "transactions": [inception.to_dict()]},
            {"id": "nest-b2", "index": height - 5, "hash": "n2", "transactions": [announce.to_dict(), confirm.to_dict()]},
            {"id": "nest-b3", "index": height - 4, "hash": "n3", "transactions": [funding.to_dict()]},
        ]
        await db.blocks.insert_many(rows)
        await db.blocks.insert_one({"id": "nest-b4", "index": height - 3, "hash": "n4", "transactions": []})
        self.addAsyncCleanup(
            db.blocks.delete_many, {"id": {"$in": ["nest-b1", "nest-b2", "nest-b3", "nest-b4", "nest-b5", "nest-b6"]}}
        )
        alpha_spend = await self._v7(
            alpha[0],
            alpha[1],
            alpha[2],
            main[1],
            inputs=[funding.transaction_signature],
            outputs=[(recipient[2], 1.0), (alpha[1][2], 4.0)],
        )
        alpha_confirm = await self._v7(
            alpha[1], alpha[2], alpha[3], alpha[0], outputs=[(alpha[2][2], 0.0)]
        )
        await alpha_spend.verify(block=types.SimpleNamespace(index=height, public_key=""))
        await db.blocks.insert_one(
            {"id": "nest-b5", "index": height - 2, "hash": "n5", "transactions": [alpha_spend.to_dict(), alpha_confirm.to_dict()]}
        )
        nested_announce = await self._v7(
            alpha[2],
            alpha[3],
            alpha[4],
            alpha[1],
            outputs=[(alpha[3][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=gamma[0][2],
                twice_prerotated_key_hash=gamma[1][2],
                type="device",
            ),
        )
        nested_confirm = await self._v7(
            alpha[3], alpha[4], alpha[5], alpha[2], outputs=[(alpha[4][2], 0.0)]
        )
        funding2 = Transaction(
            transaction_signature="nest-funding-2",
            public_key=outsider[1],
            outputs=[Output(gamma[0][2], 2.0), Output(outsider[2], 1.0)],
        )
        nested_row = {
            "id": "nest-b6",
            "index": height - 1,
            "hash": "n6",
            "transactions": [nested_announce.to_dict(), nested_confirm.to_dict(), funding2.to_dict()],
        }
        await db.blocks.insert_one(nested_row)
        gamma_spend = await self._v7(
            gamma[0],
            gamma[1],
            gamma[2],
            alpha[2],
            inputs=[funding2.transaction_signature],
            outputs=[(recipient2[2], 2.0)],
        )
        info = await resolve_kel_identity(gamma_spend)
        self.assertEqual(info["root"], main[0][2])
        self.assertTrue(info["branch"])
        await gamma_spend.verify(block=types.SimpleNamespace(index=height, public_key=""))
        revoke = await self._v7(
            main[3],
            main[4],
            main[4],
            main[2],
            outputs=[(main[4][2], 0.0)],
            relationship=RevocationAnnouncement(
                grant_transaction_id=nested_announce.transaction_signature,
                issued_at=2,
                reason="key_compromise",
            ),
        )
        await db.blocks.update_one(
            {"id": "nest-b6"},
            {"$set": {"transactions": [nested_announce.to_dict(), nested_confirm.to_dict(), funding2.to_dict(), revoke.to_dict()]}},
        )
        with self.assertRaisesRegex(InvalidTransactionException, "revoked"):
            await gamma_spend.verify(block=types.SimpleNamespace(index=height, public_key=""))

    async def test_identity_tree_reorg_view_replaces_stale_blocks(self):
        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = getLogger("tree-tests")
        height = CHAIN.KEL_TREE_SPENDING_FORK + 90
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=height - 1)
        )
        db = config.mongo.async_db
        main = [self._secp_key(f"reorg-main-{i}") for i in range(4)]
        alpha = [self._secp_key(f"reorg-alpha-{i}") for i in range(4)]
        outsider = self._secp_key("reorg-outsider")
        recipient = self._secp_key("reorg-recipient")
        inception = await self._v7(
            main[0], main[1], main[2], None, outputs=[(main[1][2], 0.0)]
        )
        announce = await self._v7(
            main[1],
            main[2],
            main[3],
            main[0],
            outputs=[(main[2][2], 0.0)],
            relationship=BranchAnnouncement(
                prerotated_key_hash=alpha[0][2],
                twice_prerotated_key_hash=alpha[1][2],
                type="device",
            ),
        )
        rows = [
            {"id": "reorg-b1", "index": height - 4, "hash": "r1", "transactions": [inception.to_dict()]},
            {"id": "reorg-b2", "index": height - 3, "hash": "r2", "transactions": [announce.to_dict()]},
        ]
        stale_funding = Transaction(
            transaction_signature="stale-funding",
            public_key=outsider[1],
            outputs=[Output(alpha[0][2], 2.0), Output(outsider[2], 1.0)],
        )
        rows.append(
            {"id": "reorg-b3", "index": height - 2, "hash": "stale", "transactions": [stale_funding.to_dict()]}
        )
        await db.blocks.insert_many(rows)
        self.addAsyncCleanup(
            db.blocks.delete_many, {"id": {"$in": ["reorg-b1", "reorg-b2", "reorg-b3"]}}
        )
        fork_funding = Transaction(
            transaction_signature="fork-funding",
            public_key=outsider[1],
            outputs=[Output(alpha[0][2], 7.0), Output(outsider[2], 1.0)],
        )
        fork_block = types.SimpleNamespace(
            index=height - 2,
            transactions=[fork_funding],
        )
        block = types.SimpleNamespace(index=height, public_key="")
        spend = await self._v7(
            alpha[0],
            alpha[1],
            alpha[2],
            main[1],
            inputs=[fork_funding.transaction_signature],
            outputs=[(recipient[2], 7.0)],
        )
        await spend.verify(block=block, extra_blocks=[fork_block])
        empty_fork = types.SimpleNamespace(index=height - 2, transactions=[])
        stale_spend = await self._v7(
            alpha[0],
            alpha[1],
            alpha[2],
            main[1],
            inputs=[stale_funding.transaction_signature],
            outputs=[(recipient[2], 2.0)],
        )
        with self.assertRaises(Exception):
            await stale_spend.verify(block=block, extra_blocks=[empty_fork])


if __name__ == "__main__":
    unittest.main()
