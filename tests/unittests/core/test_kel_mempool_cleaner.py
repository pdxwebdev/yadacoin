import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from yadacoin.core.transactionutils import TU as TransactionUtils

INC = "1INCEPTION"
OLD = time.time() - 7200
NEW = time.time()


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    def __aiter__(self):
        async def gen():
            for d in self._docs:
                yield d

        return gen()


class _Agg:
    def __init__(self, rows):
        self._rows = rows

    async def to_list(self, length=None):
        return self._rows


def _entry(sig, pkh, prev, counter, seen=OLD, rel=""):
    return {
        "id": sig,
        "public_key_hash": pkh,
        "prev_public_key_hash": prev,
        "counter": counter,
        "inception_public_key_hash": INC,
        "first_seen": seen,
        "time": seen,
        "relationship": rel,
    }


def _config(entries, tip_pkh):
    db = MagicMock()
    store = list(entries)

    async def distinct(field, query):
        return [INC] if any(d.get("counter") is not None for d in store) else []

    def find(query):
        return _Cursor([d for d in store if d.get("inception_public_key_hash") == INC])

    async def delete_many(query):
        store[:] = [d for d in store if d["id"] != query["id"]]

    db.miner_transactions.distinct = distinct
    db.miner_transactions.find = find
    db.miner_transactions.delete_many = delete_many
    db.failed_transactions.insert_one = AsyncMock()
    db.blocks.aggregate = MagicMock(
        return_value=_Agg([{"pkh": tip_pkh}] if tip_pkh else [])
    )
    cfg = MagicMock()
    cfg.mongo.async_db = db
    cfg.app_log = MagicMock()
    return cfg, store


class TestCleanUnreachableKelMempool(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_chain_rooted_at_onchain_tip(self):
        entries = [
            _entry("a", "P1", "TIP", 123),
            _entry("b", "P2", "P1", 124),
        ]
        cfg, store = _config(entries, tip_pkh="TIP")
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 0)
        self.assertEqual({d["id"] for d in store}, {"a", "b"})

    async def test_removes_orphan_branch_past_grace(self):
        entries = [
            _entry("a", "P1", "TIP", 123),
            _entry("o1", "X1", "GONE", 1097),
            _entry("o2", "X2", "X1", 1098),
        ]
        cfg, store = _config(entries, tip_pkh="TIP")
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 2)
        self.assertEqual({d["id"] for d in store}, {"a"})
        reasons = [
            c.args[0]["reason"]
            for c in cfg.mongo.async_db.failed_transactions.insert_one.await_args_list
        ]
        self.assertEqual(reasons, ["MempoolCleaner: unreachable KEL entry"] * 2)

    async def test_grace_period_protects_fresh_out_of_order_entries(self):
        entries = [_entry("o1", "X1", "GONE", 1097, seen=NEW)]
        cfg, store = _config(entries, tip_pkh="TIP")
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 0)
        self.assertEqual(len(store), 1)

    async def test_recovery_inception_is_a_root(self):
        entries = [
            _entry("r", "R1", "DELEGATOR", 5, rel={"recovers": {"R": "x"}}),
        ]
        cfg, store = _config(entries, tip_pkh="TIP")
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 0)

    async def test_no_onchain_tip_only_inception_roots_survive(self):
        entries = [
            _entry("inc", "P1", "", 0),
            _entry("next", "P2", "P1", 1),
            _entry("stray", "Q", "NOPE", 9),
        ]
        cfg, store = _config(entries, tip_pkh=None)
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 1)
        self.assertEqual({d["id"] for d in store}, {"inc", "next"})

    async def test_old_time_resend_removed_despite_new_first_seen(self):
        entries = [
            _entry("o1", "X1", "GONE", 1097, seen=OLD),
        ]
        entries[0]["first_seen"] = NEW
        cfg, store = _config(entries, tip_pkh="TIP")
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 1)
        archived = cfg.mongo.async_db.failed_transactions.insert_one.await_args[0][0]
        self.assertEqual(archived["first_seen"], NEW)

    async def test_ignores_non_kel_mempool_entries(self):
        cfg, store = _config([], tip_pkh="TIP")
        cfg.mongo.async_db.miner_transactions.distinct = AsyncMock(return_value=[])
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 0)
        cfg.mongo.async_db.failed_transactions.insert_one.assert_not_awaited()

    async def test_skips_inception_when_entries_disappear_before_scan(self):
        cfg, store = _config([], tip_pkh="TIP")
        cfg.mongo.async_db.miner_transactions.distinct = AsyncMock(return_value=[INC])
        removed = await TransactionUtils.clean_unreachable_kel_mempool(cfg)
        self.assertEqual(removed, 0)


if __name__ == "__main__":
    unittest.main()
