"""Identity-tree balance and spending tests (cross-branch atomic swaps).

The rule: one identity = main KEL + all branches (any depth).  Any live key
in the tree can spend any output owned by any key in the tree, and balance /
UTXO selection walk the whole tree.
"""

import types
import unittest
from logging import getLogger
from unittest.mock import AsyncMock, MagicMock, patch

from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.keyeventlog import KeyEventLog
from yadacoin.core.transaction import Transaction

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
            addresses = await KeyEventLog.get_kel_addresses(address="1Main0")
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
            result = await KeyEventLog.get_inception(
                address="1Kp1", onchain_only=True
            )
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

    async def test_branch_tip_authorized_when_main_walk_empty(self):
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
        self.assertTrue(ok)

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


if __name__ == "__main__":
    unittest.main()
