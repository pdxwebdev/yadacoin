"""Coverage-focused tests for branch-tree, revocation and inception helpers."""

import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core.keyeventlog import KeyEventLog


class _ToListCursor:
    def __init__(self, rows=None, error=None):
        self._rows = list(rows or [])
        self._error = error

    async def to_list(self, length=None):
        if self._error:
            raise self._error
        return list(self._rows)


class _AsyncCursor:
    def __init__(self, rows=None, fail_iter=False):
        self._rows = list(rows or [])
        self._it = None
        self._fail_iter = fail_iter

    def __aiter__(self):
        self._it = iter(self._rows)
        return self

    async def __anext__(self):
        if self._fail_iter:
            raise RuntimeError("cursor failed")
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class _FindCollection:
    """Collection whose find() returns preconfigured cursors by call index."""

    def __init__(self, cursors):
        self._cursors = list(cursors)
        self.calls = 0

    def find(self, query, projection=None):
        idx = self.calls
        self.calls += 1
        spec = self._cursors[idx] if idx < len(self._cursors) else []
        if isinstance(spec, Exception):
            raise spec
        if callable(spec):
            return spec(query, projection)
        return spec


def _fake_config(**db):
    return types.SimpleNamespace(
        mongo=types.SimpleNamespace(async_db=types.SimpleNamespace(**db))
    )


class TestBranchTreeCoverage(unittest.IsolatedAsyncioTestCase):
    async def test_empty_and_no_mongo(self):
        self.assertEqual(await KeyEventLog.get_branch_tree_docs(""), [])
        with patch(
            "yadacoin.core.keyeventlog.Config",
            return_value=types.SimpleNamespace(mongo=None),
        ):
            self.assertEqual(await KeyEventLog.get_branch_tree_docs("1Inc"), [])

    async def test_revoked_tree_filter_and_txn_parent_mapping(self):
        priv = PrivateKey()
        pub_hex = priv.public_key.format(compressed=True).hex()
        pub_addr = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(pub_hex)))
        rows = [
            "not-a-dict",  # ignored row
            {
                "inception_public_key_hash": "1Inc",
                "branch_inception_public_key_hash": "",
                "counter": 0,
                "public_key_hash": "1Orphan",
            },
            {
                "inception_public_key_hash": "1Inc",
                "branch_inception_public_key_hash": "1BrP",
                "counter": 0,
                "public_key_hash": pub_addr,
                "prerotated_key_hash": "1P1",
            },
            {
                "inception_public_key_hash": "1Inc",
                "branch_inception_public_key_hash": "1BrC",
                "counter": 0,
                "txn": {"public_key_hash": "1P1"},
            },
            {
                "inception_public_key_hash": "1Inc",
                "branch_inception_public_key_hash": "1BrD",
                "counter": 0,
                "txn": {"public_key": pub_hex},
            },
            {
                "inception_public_key_hash": "1Inc",
                "branch_inception_public_key_hash": "1BrE",
                "counter": 0,
                "txn": {"public_key": "zz"},
            },
        ]

        def _find(query, projection=None):
            return _ToListCursor(rows)

        collection = types.SimpleNamespace(find=_find)
        fake = _fake_config(key_event_log=collection)
        with patch(
            "yadacoin.core.keyeventlog.Config", return_value=fake
        ), patch.object(
            KeyEventLog,
            "get_revoked_branch_inceptions",
            new=AsyncMock(return_value={"1BrP"}),
        ):
            tree = await KeyEventLog.get_branch_tree_docs("1Inc")
        branch_ids = {d.get("branch_inception_public_key_hash") for d in tree}
        self.assertNotIn("1BrP", branch_ids)
        self.assertNotIn("1BrC", branch_ids)
        self.assertNotIn("1BrD", branch_ids)
        self.assertIn("1BrE", branch_ids)
        self.assertIn("", branch_ids)

    async def test_revoked_tree_keeps_unrevoked_root_and_descendant(self):
        rows = [
            {
                "inception_public_key_hash": "1Inc",
                "branch_inception_public_key_hash": "1BrKeep",
                "counter": 0,
                "public_key_hash": "1K0",
                "prerotated_key_hash": "1K1",
            },
            {
                "inception_public_key_hash": "1Inc",
                "branch_inception_public_key_hash": "1BrChild",
                "counter": 0,
                "txn": {"public_key_hash": "1K1"},
            },
        ]
        collection = types.SimpleNamespace(
            find=lambda query, projection=None: _ToListCursor(rows)
        )
        fake = _fake_config(key_event_log=collection)
        with patch(
            "yadacoin.core.keyeventlog.Config", return_value=fake
        ), patch.object(
            KeyEventLog,
            "get_revoked_branch_inceptions",
            new=AsyncMock(return_value={"1BrOther"}),
        ):
            tree = await KeyEventLog.get_branch_tree_docs("1Inc")
        branch_ids = {d.get("branch_inception_public_key_hash") for d in tree}
        self.assertIn("1BrKeep", branch_ids)
        self.assertIn("1BrChild", branch_ids)

    async def test_revoked_branch_inceptions_paths(self):
        with patch(
            "yadacoin.core.keyeventlog.Config",
            return_value=types.SimpleNamespace(mongo=None),
        ):
            self.assertEqual(
                await KeyEventLog.get_revoked_branch_inceptions("1Inc"), set()
            )

        blocks = _FindCollection(
            [
                _AsyncCursor(
                    [
                        {
                            "transactions": [
                                {"relationship": "not-a-dict"},
                                {
                                    "relationship": {
                                        "revocation": {
                                            "grant_transaction_id": "ref1"
                                        }
                                    }
                                },
                            ]
                        }
                    ]
                ),
                _AsyncCursor(
                    [
                        {
                            "transactions": [
                                {"id": "ref1", "relationship": "not-a-dict"},
                                {
                                    "id": "ref2",
                                    "relationship": {"branch": "not-a-dict"},
                                },
                                {
                                    "id": "ref3",
                                    "relationship": {
                                        "branch": {
                                            "prerotated_key_hash": "1BrA"
                                        }
                                    },
                                },
                            ]
                        }
                    ]
                ),
            ]
        )
        mempool = _FindCollection(
            [
                _AsyncCursor(
                    [
                        {"relationship": "not-a-dict"},
                        {
                            "relationship": {
                                "revocation": {
                                    "grant_transaction_id": "ref2"
                                }
                            }
                        },
                        {
                            "relationship": {
                                "revocation": {
                                    "grant_transaction_id": "ref3"
                                }
                            }
                        },
                    ]
                ),
                _AsyncCursor(
                    [
                        {
                            "id": "ref2",
                            "relationship": {"branch": "not-a-dict"},
                        }
                    ]
                ),
            ]
        )
        fake = _fake_config(blocks=blocks, miner_transactions=mempool)
        with patch("yadacoin.core.keyeventlog.Config", return_value=fake):
            revoked = await KeyEventLog.get_revoked_branch_inceptions("1Inc")
        self.assertEqual(revoked, {"1BrA"})

    async def test_revoked_branch_inceptions_lookup_errors(self):
        # blocks reference lookup raises, mempool reference lookup raises
        blocks = _FindCollection(
            [
                _AsyncCursor(
                    [
                        {
                            "transactions": [
                                {
                                    "relationship": {
                                        "revocation": {
                                            "grant_transaction_id": "ref1"
                                        }
                                    }
                                }
                            ]
                        }
                    ]
                ),
                RuntimeError("blocks find failed"),
            ]
        )
        mempool = _FindCollection(
            [
                _AsyncCursor([]),
                RuntimeError("mempool find failed"),
            ]
        )
        fake = _fake_config(blocks=blocks, miner_transactions=mempool)
        with patch("yadacoin.core.keyeventlog.Config", return_value=fake):
            revoked = await KeyEventLog.get_revoked_branch_inceptions("1Inc")
        self.assertEqual(revoked, set())

        # blocks reference cursor fails during iteration
        blocks = _FindCollection(
            [
                _AsyncCursor(
                    [
                        {
                            "transactions": [
                                {
                                    "relationship": {
                                        "revocation": {
                                            "grant_transaction_id": "ref1"
                                        }
                                    }
                                }
                            ]
                        }
                    ]
                ),
                _AsyncCursor([], fail_iter=True),
            ]
        )
        mempool = _FindCollection([_AsyncCursor([]), _AsyncCursor([])])
        fake = _fake_config(blocks=blocks, miner_transactions=mempool)
        with patch("yadacoin.core.keyeventlog.Config", return_value=fake):
            revoked = await KeyEventLog.get_revoked_branch_inceptions("1Inc")
        self.assertEqual(revoked, set())

    async def test_branch_addresses_and_tip_skip_non_dict_and_missing_branch(self):
        self.assertEqual(
            KeyEventLog.branch_tree_addresses_from_docs(["junk", {"public_key_hash": "1A"}]),
            frozenset({"1A"}),
        )
        with patch.object(
            KeyEventLog,
            "get_branch_tree_docs",
            new=AsyncMock(return_value=[{"counter": 0, "public_key_hash": "1A"}]),
        ):
            self.assertFalse(await KeyEventLog.is_identity_tree_tip("1A", "1Inc"))

    async def test_get_kel_addresses_branch_lookup_failure_is_ignored(self):
        entry = types.SimpleNamespace(
            public_key_hash="1A", inception_public_key_hash="Inc"
        )
        with patch.object(
            KeyEventLog, "get_log", new=AsyncMock(return_value=[entry])
        ), patch.object(
            KeyEventLog,
            "get_branch_tree_docs",
            new=AsyncMock(side_effect=RuntimeError("branch docs down")),
        ):
            addresses = await KeyEventLog.get_kel_addresses(address="1A")
        self.assertIn("1A", addresses)

    async def test_load_inception_by_tag_variants(self):
        with patch(
            "yadacoin.core.keyeventlog.Config",
            return_value=types.SimpleNamespace(mongo=None),
        ):
            self.assertIsNone(await KeyEventLog._load_inception_by_tag("Inc"))

        class _RaisingBlocks:
            async def find_one(self, *args, **kwargs):
                raise RuntimeError("blocks down")

        class _RaisingMempool:
            async def find_one(self, *args, **kwargs):
                raise RuntimeError("mempool down")

        fake = _fake_config(
            blocks=_RaisingBlocks(), miner_transactions=_RaisingMempool()
        )
        with patch("yadacoin.core.keyeventlog.Config", return_value=fake):
            self.assertIsNone(await KeyEventLog._load_inception_by_tag("Inc"))
            self.assertIsNone(
                await KeyEventLog._load_inception_by_tag("Inc", onchain_only=True)
            )
            with patch.object(
                KeyEventLog,
                "_load_inception_by_tag",
                wraps=KeyEventLog._load_inception_by_tag,
            ):
                # onchain_only skips mempool; non-onchain hits mempool raise
                self.assertIsNone(
                    await KeyEventLog._load_inception_by_tag(
                        "Inc", onchain_only=False
                    )
                )

        class _EmptyBlocks:
            async def find_one(self, *args, **kwargs):
                return None

        class _Mempool:
            async def find_one(self, *args, **kwargs):
                return {"id": "m1", "counter": 0}

        fake = _fake_config(
            blocks=_EmptyBlocks(), miner_transactions=_Mempool()
        )
        created = types.SimpleNamespace(
            mempool=False, inception_public_key_hash=None
        )
        with patch(
            "yadacoin.core.keyeventlog.Config", return_value=fake
        ), patch(
            "yadacoin.core.keyeventlog.Transaction.from_dict",
            return_value=created,
        ):
            got = await KeyEventLog._load_inception_by_tag("Inc")
        self.assertIs(got, created)
        self.assertTrue(got.mempool)
        self.assertEqual(got.inception_public_key_hash, "Inc")
        self.assertIsNone(await KeyEventLog._load_inception_by_tag(""))


if __name__ == "__main__":
    unittest.main()
