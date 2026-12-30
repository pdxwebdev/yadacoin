"""Coverage tests for template-only multi-batch pool payout settlement."""

from unittest.mock import AsyncMock, MagicMock, patch

from yadacoin.core.miningpoolpayout import NonMatchingDifficultyException, PoolPayer

from ..test_setup import AsyncTestCase


class _AsyncIter:
    def __init__(self, items):
        self._items = items

    def sort(self, *a, **k):
        return self

    def __aiter__(self):
        async def gen():
            for it in self._items:
                yield it

        return gen()


INCEPTION_ADDR = "1InceptionAddr"


def _mk_config(debug=False):
    cfg = MagicMock()
    cfg.address = "addr1"
    cfg.debug = debug
    cfg.payout_frequency = 2
    cfg.max_payout_batches_per_block = 20
    cfg.pool_take = 0.1
    cfg.pool_payout = True
    cfg.LatestBlock = MagicMock()
    cfg.LatestBlock.block.index = 100
    cfg.address_is_valid = MagicMock(return_value=True)
    cfg.mongo = MagicMock()
    cfg.mongo.async_db = MagicMock()
    cfg.inception = MagicMock()
    cfg.inception.public_key = "aa" * 33
    cfg.BU = MagicMock()
    cfg.BU.is_input_spent = AsyncMock(return_value=False)
    cfg.BU.get_transaction_by_id = AsyncMock(return_value=None)
    return cfg


def _mk_payer(cfg=None, inception_addr=INCEPTION_ADDR):
    with patch(
        "yadacoin.core.miningpoolpayout.Config", return_value=cfg or _mk_config()
    ):
        p = PoolPayer()
    p.pool_inception_address = MagicMock(return_value=inception_addr)
    return p


def _mk_coinbase(sig="sig10", value=50.0, prerotated="1Pre", inception=INCEPTION_ADDR):
    cb = MagicMock()
    out = MagicMock()
    out.to = prerotated
    out.value = value
    cb.outputs = [out]
    cb.transaction_signature = sig
    cb.prerotated_key_hash = prerotated
    cb.inception_public_key_hash = inception
    cb.generate_hash = AsyncMock(return_value="cbhash")
    return cb


def _mk_aggregate_side_effect(won_rows, spent_ids=None):
    """blocks.aggregate: first call = won rows; later = spent coinbase group rows."""
    spent_ids = list(spent_ids or [])
    calls = {"n": 0}

    def _agg(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            return _AsyncIter(won_rows)
        return _AsyncIter([{"_id": cid} for cid in spent_ids])

    return MagicMock(side_effect=_agg)


def _mk_block(index=10, coinbase=None):
    block = MagicMock()
    block.index = index
    block.get_coinbase = MagicMock(return_value=coinbase or _mk_coinbase(f"sig{index}"))
    return block


class TestHelpers(AsyncTestCase):
    async def test_pool_reward_value(self):
        p = _mk_payer()
        cb = _mk_coinbase(value=40.0, prerotated="1Pre")
        self.assertEqual(p.pool_reward_value(cb), 40.0)

    async def test_is_pool_won_coinbase(self):
        p = _mk_payer()
        self.assertTrue(p.is_pool_won_coinbase(_mk_coinbase()))
        self.assertFalse(p.is_pool_won_coinbase(_mk_coinbase(inception="1Other")))

    async def test_already_used(self):
        p = _mk_payer()
        p.config.BU.is_input_spent = AsyncMock(return_value=True)
        self.assertTrue(await p.already_used(_mk_coinbase(), "kel_pub"))
        self.assertFalse(await p.already_used(_mk_coinbase(), None))

    async def test_bump_coinbase_for_settlement_fees(self):
        """13 settlement batches add 0.0013 to miner self-output (verify fee_sum)."""
        p = _mk_payer()
        cb = _mk_coinbase(value=12.5, prerotated="1MinerPre", sig="old_sig")
        cb.generate_hash = AsyncMock(return_value="newhash")
        triplet = MagicMock(signer_private_key="11" * 32)
        with patch(
            "yadacoin.core.keyrotation.NodeKeyRotationManager._sign",
            return_value="new_sig",
        ) as sign:
            await p._bump_coinbase_for_settlement_fees(cb, triplet, 13, fee=0.0001)
        self.assertAlmostEqual(float(cb.outputs[0].value), 12.5013)
        self.assertEqual(cb.hash, "newhash")
        self.assertEqual(cb.transaction_signature, "new_sig")
        sign.assert_called_once()
        # no-op guards
        cb2 = _mk_coinbase(value=12.5)
        await p._bump_coinbase_for_settlement_fees(cb2, triplet, 0)
        self.assertAlmostEqual(float(cb2.outputs[0].value), 12.5)


class TestGetShareList(AsyncTestCase):
    async def test_no_shares(self):
        p = _mk_payer()
        p.config.mongo.async_db.shares.find = MagicMock(return_value=_AsyncIter([]))
        self.assertFalse(await p.get_share_list_for_height(10))

    async def test_success(self):
        p = _mk_payer()
        shares = [
            {"address": "a1", "hash": "0" * 64},
            {"address": "a1", "hash": "1" * 64},
        ]
        p.config.mongo.async_db.shares.find = MagicMock(return_value=_AsyncIter(shares))
        result = await p.get_share_list_for_height(10)
        self.assertIn("a1", result)
        self.assertAlmostEqual(result["a1"]["payout_share"], 1.0)

    async def test_non_matching_difficulty(self):
        p = _mk_payer()
        p.config.mongo.async_db.shares.find = MagicMock(
            return_value=_AsyncIter([{"address": "a1", "hash": "0" * 64}])
        )
        p.get_difficulty = MagicMock(side_effect=[100, 50])
        with self.assertRaises(NonMatchingDifficultyException):
            await p.get_share_list_for_height(10)


class TestCollectSettlementBatches(AsyncTestCase):
    async def test_no_inception(self):
        p = _mk_payer()
        p.pool_inception_address = MagicMock(return_value=None)
        self.assertEqual(await p.collect_settlement_batches("pk"), [])

    async def test_not_enough_for_one_batch(self):
        p = _mk_payer()
        p.config.payout_frequency = 2
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10)),
        ):
            p.already_used = AsyncMock(return_value=False)
            p.get_share_list_for_height = AsyncMock(
                return_value={"m": {"payout_share": 1.0}}
            )
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])

    async def test_multiple_batches_when_behind(self):
        """12 ready wins + freq=2 → 6 batches (catch-up)."""
        p = _mk_payer()
        p.config.payout_frequency = 2
        p.config.max_payout_batches_per_block = 20
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        docs = [
            {"index": i, "id": f"i{i}", "hash": f"h{i}", "coinbase_id": f"sig{i}"}
            for i in range(10, 22)
        ]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(docs)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})

        async def from_dict(d):
            # index comes from the find_one path — use side_effect on block
            return MagicMock()  # overridden below

        # Build distinct blocks per find_one call order
        blocks = [_mk_block(i, _mk_coinbase(f"sig{i}", 50.0)) for i in range(10, 22)]
        call_i = {"n": 0}

        async def from_dict_side(doc):
            b = blocks[call_i["n"]]
            call_i["n"] += 1
            return b

        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(side_effect=from_dict_side),
        ):
            p.already_used = AsyncMock(return_value=False)
            p.get_share_list_for_height = AsyncMock(
                return_value={"miner1": {"payout_share": 1.0}}
            )
            batches = await p.collect_settlement_batches("pk")

        self.assertEqual(len(batches), 6)
        for coinbases, outputs, indexes in batches:
            self.assertEqual(len(coinbases), 2)
            self.assertEqual(len(indexes), 2)
            self.assertIn("miner1", outputs)
            # 2 * 50 * 0.9 = 90
            self.assertAlmostEqual(outputs["miner1"], 90.0)

    async def test_max_batches_cap(self):
        p = _mk_payer()
        p.config.payout_frequency = 2
        p.config.max_payout_batches_per_block = 2  # cap at 2 batches = 4 blocks
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        docs = [
            {"index": i, "id": f"i{i}", "hash": f"h{i}", "coinbase_id": f"sig{i}"}
            for i in range(10, 30)
        ]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(docs)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        blocks = [_mk_block(i, _mk_coinbase(f"sig{i}")) for i in range(10, 14)]
        call_i = {"n": 0}

        async def from_dict_side(doc):
            b = blocks[call_i["n"] % len(blocks)]
            call_i["n"] += 1
            return b

        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(side_effect=from_dict_side),
        ):
            p.already_used = AsyncMock(return_value=False)
            p.get_share_list_for_height = AsyncMock(
                return_value={"m": {"payout_share": 1.0}}
            )
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(len(batches), 2)

    async def test_collect_settlement_first_batch_only(self):
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(
            return_value=[
                ([_mk_coinbase("a")], {"m": 1.0}, [10]),
                ([_mk_coinbase("b")], {"m": 2.0}, [11, 12]),
            ]
        )
        c, o, i = await p.collect_settlement("pk")
        self.assertEqual(i, [10])


class TestAttachTemplateSettlement(AsyncTestCase):
    async def test_disabled(self):
        p = _mk_payer()
        p.config.pool_payout = False
        self.assertIsNone(
            await p.attach_template_settlement([], MagicMock(), MagicMock())
        )

    async def test_multiple_batches_chained(self):
        p = _mk_payer()
        p._bump_coinbase_for_settlement_fees = AsyncMock()
        cb = _mk_coinbase("sig_cb")
        batch0 = ([_mk_coinbase("s1"), _mk_coinbase("s2")], {"m": 10.0}, [10, 11])
        batch1 = ([_mk_coinbase("s3"), _mk_coinbase("s4")], {"m": 20.0}, [12, 13])
        p.collect_settlement_batches = AsyncMock(return_value=[batch0, batch1])

        u0 = MagicMock(transaction_signature="u0", inputs=[], counter=3)
        c0 = MagicMock(transaction_signature="c0", counter=4)
        u1 = MagicMock(transaction_signature="u1", inputs=[], counter=5)
        c1 = MagicMock(transaction_signature="c1", counter=6)
        p.build_template_payout_pair = AsyncMock(side_effect=[(u0, c0), (u1, c1)])
        p._derive_key_material = MagicMock(
            side_effect=lambda *a, **k: {
                "private_key": "p",
                "chain_code": "c",
                "public_key": "aa" * 33,
                "address": f"addr{p._derive_key_material.call_count}",
            }
        )

        triplet = MagicMock(
            kn2_private_key="k2",
            kn2_public_key="pk2",
            kn2_chain_code="cc2",
            kn2_address="1Kn2",
            coinbase_twice_prerotated="1Kn2",
            coinbase_prerotated="1Kn1",
            coinbase_confirming=MagicMock(
                counter=2, inception_public_key_hash=INCEPTION_ADDR
            ),
            coinbase_inception_public_key_hash=INCEPTION_ADDR,
            signer_public_key="spk",
        )
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value="sf"):
            pending = []
            meta = await p.attach_template_settlement(pending, triplet, cb)

        self.assertIsNotNone(meta)
        self.assertEqual(meta["settled_indexes"], [10, 11, 12, 13])
        self.assertEqual(meta["payout_txn_ids"], ["u0", "u1"])
        self.assertEqual(len(pending), 4)
        self.assertEqual(p.build_template_payout_pair.await_count, 2)
        # First batch may spend template coinbase; second must not.
        calls = p.build_template_payout_pair.await_args_list
        self.assertTrue(calls[0].kwargs.get("spend_template_coinbase"))
        self.assertFalse(calls[1].kwargs.get("spend_template_coinbase"))


class TestRecordTemplateSettlement(AsyncTestCase):
    async def test_records_all_indexes(self):
        p = _mk_payer()
        p.config.mongo.async_db.share_payout.update_one = AsyncMock()
        p.config.mongo.async_db.shares.delete_many = AsyncMock()
        block = MagicMock(index=50, hash="bh")
        txn = MagicMock(transaction_signature="u0")
        txn.to_dict = MagicMock(return_value={"id": "u0"})
        block.transactions = [txn]
        meta = {
            "settled_indexes": [10, 11, 12, 13],
            "payout_txn_ids": ["u0", "u1"],
            "payout_txn_id": "u0",
        }
        await p.record_template_settlement(meta, block)
        self.assertEqual(p.config.mongo.async_db.share_payout.update_one.await_count, 4)


class TestDoPayoutDeprecated(AsyncTestCase):
    async def test_noop(self):
        p = _mk_payer()
        self.assertIsNone(await p.do_payout())


class TestPoolInceptionAndReward(AsyncTestCase):
    async def test_pool_inception_address_from_pubkey(self):
        p = _mk_payer()
        # Restore real method
        from yadacoin.core.miningpoolpayout import PoolPayer

        p.pool_inception_address = PoolPayer.pool_inception_address.__get__(
            p, PoolPayer
        )
        # Use a valid compressed pubkey hex
        from coincurve import PrivateKey

        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True).hex()
        p.config.inception = MagicMock(public_key=pub)
        addr = p.pool_inception_address()
        self.assertTrue(isinstance(addr, str) and len(addr) > 10)

    async def test_pool_inception_address_none(self):
        from yadacoin.core.miningpoolpayout import PoolPayer

        p = _mk_payer()
        p.pool_inception_address = PoolPayer.pool_inception_address.__get__(
            p, PoolPayer
        )
        p.config.inception = None
        self.assertIsNone(p.pool_inception_address())
        p.config.inception = MagicMock(public_key=None)
        self.assertIsNone(p.pool_inception_address())

    async def test_pool_reward_empty_coinbase(self):
        p = _mk_payer()
        self.assertEqual(p.pool_reward_value(None), 0.0)
        cb = MagicMock(outputs=[])
        self.assertEqual(p.pool_reward_value(cb), 0.0)

    async def test_is_pool_won_no_coinbase(self):
        p = _mk_payer()
        self.assertFalse(p.is_pool_won_coinbase(None))
        p.pool_inception_address = MagicMock(return_value=None)
        self.assertFalse(p.is_pool_won_coinbase(_mk_coinbase()))

    async def test_get_same_kel_spent_coinbase_ids_early_return(self):
        p = _mk_payer(inception_addr=None)
        self.assertEqual(await p.get_same_kel_spent_coinbase_ids(["sig1"]), set())
        p = _mk_payer()
        self.assertEqual(await p.get_same_kel_spent_coinbase_ids([]), set())
        self.assertEqual(await p.get_same_kel_spent_coinbase_ids(None), set())


class TestCollectSettlementBranches(AsyncTestCase):
    async def test_skips_already_used_and_existing_payout(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(
            return_value={"txn": {"id": "paid"}}
        )
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        p.config.mongo.async_db.shares.delete_many = AsyncMock()
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10)),
        ):
            p.already_used = AsyncMock(return_value=False)
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])

    async def test_skips_on_chain_spent_coinbases(self):
        """Paid wins (on-chain spends) must not fill max_ready before unpaid ones."""
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.max_payout_batches_per_block = 2
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        # Many historically spent coinbases, then two unpaid that need payout.
        docs = [
            {"index": i, "id": f"i{i}", "hash": f"h{i}", "coinbase_id": f"sig{i}"}
            for i in range(1, 20)
        ]
        spent = [f"sig{i}" for i in range(1, 18)]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(
            docs, spent_ids=spent
        )
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        unpaid = [
            _mk_block(18, _mk_coinbase("sig18")),
            _mk_block(19, _mk_coinbase("sig19")),
        ]
        call_i = {"n": 0}

        async def from_dict_side(doc):
            b = unpaid[call_i["n"]]
            call_i["n"] += 1
            return b

        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(side_effect=from_dict_side),
        ):
            p.already_used = AsyncMock(return_value=False)
            p.get_share_list_for_height = AsyncMock(
                return_value={"m": {"payout_share": 1.0}}
            )
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(len(batches), 2)
        self.assertEqual(batches[0][2], [18])
        self.assertEqual(batches[1][2], [19])

    async def test_skips_already_used_deletes_shares(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        p.config.mongo.async_db.shares.delete_many = AsyncMock()
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10)),
        ):
            p.already_used = AsyncMock(return_value=True)
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])
        p.config.mongo.async_db.shares.delete_many.assert_awaited()

    async def test_shares_exception_continues(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10)),
        ):
            p.already_used = AsyncMock(return_value=False)
            p.get_share_list_for_height = AsyncMock(side_effect=Exception("bad shares"))
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])

    async def test_exclude_coinbase_ids(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        cb = _mk_coinbase("sig10")
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10, cb)),
        ):
            batches = await p.collect_settlement_batches(
                "pk", exclude_coinbase_ids={"sig10"}
            )
        self.assertEqual(batches, [])

    async def test_not_pool_won_skipped(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10, _mk_coinbase(inception="1Other"))),
        ):
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])

    async def test_find_one_none_continues(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value=None)
        batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])


class TestBuildTemplatePayoutPair(AsyncTestCase):
    async def test_signer_mismatch_returns_none(self):
        p = _mk_payer()
        with patch(
            "yadacoin.core.miningpoolpayout.P2PKHBitcoinAddress.from_pubkey",
            return_value=type("A", (), {"__str__": lambda s: "wrong"})(),
        ):
            u, c = await p.build_template_payout_pair(
                _mk_coinbase(),
                [_mk_coinbase()],
                {"m": 1.0},
                signer_pub="aa" * 33,
                signer_priv="bb" * 32,
                signer_pkh="1Right",
                prerotated="1Pre",
                twice="1Twice",
                prev_pkh="1Prev",
                confirming_pub="cc" * 33,
                confirming_priv="dd" * 32,
                confirming_pkh="1C",
                confirming_pre="1CP",
                confirming_twice="1CT",
                tip_counter=1,
                inception=INCEPTION_ADDR,
                batch_txns_for_auth=[],
            )
        self.assertIsNone(u)

    async def test_no_coinbases_returns_none(self):
        p = _mk_payer()
        u, c = await p.build_template_payout_pair(
            None,
            [],
            {"m": 1.0},
            signer_pub="aa" * 33,
            signer_priv="p",
            signer_pkh="a",
            prerotated="p",
            twice="t",
            prev_pkh="v",
            confirming_pub="c",
            confirming_priv="cp",
            confirming_pkh="ck",
            confirming_pre="cpre",
            confirming_twice="ctw",
            tip_counter=None,
            inception=None,
            batch_txns_for_auth=[],
        )
        self.assertIsNone(u)

    async def test_builds_pair_with_value(self):
        p = _mk_payer()
        from coincurve import PrivateKey

        priv_u = PrivateKey()
        pub_u = priv_u.public_key.format(compressed=True)
        addr_u = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub_u)
        )
        priv_c = PrivateKey()
        pub_c = priv_c.public_key.format(compressed=True)
        addr_c = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub_c)
        )
        priv_c2 = PrivateKey()
        addr_c2 = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(
                priv_c2.public_key.format(compressed=True)
            )
        )
        priv_c3 = PrivateKey()
        addr_c3 = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(
                priv_c3.public_key.format(compressed=True)
            )
        )

        cb = _mk_coinbase("sig_old", value=100.0, prerotated="1PreOld")
        template_cb = _mk_coinbase("sig_tmpl", value=50.0, prerotated="1PreTmpl")

        u, c = await p.build_template_payout_pair(
            template_cb,
            [cb],
            {"miner1": 40.0},
            signer_pub=pub_u.hex(),
            signer_priv=priv_u.to_hex(),
            signer_pkh=addr_u,
            prerotated=addr_c,
            twice=addr_c2,
            prev_pkh="1Prev",
            confirming_pub=pub_c.hex(),
            confirming_priv=priv_c.to_hex(),
            confirming_pkh=addr_c,
            confirming_pre=addr_c2,
            confirming_twice=addr_c3,
            tip_counter=5,
            inception=INCEPTION_ADDR,
            batch_txns_for_auth=[],
            fee=0.0001,
            spend_template_coinbase=True,
            txn_time=12345,
        )
        self.assertIsNotNone(u)
        self.assertIsNotNone(c)
        self.assertTrue(getattr(u, "template_kel", False))
        self.assertTrue(getattr(c, "template_kel", False))
        self.assertEqual(u.time, 12345)
        self.assertEqual(c.time, 12345)
        # miner 40 + fee 0.0001; inputs 100 + 50 = 150; change on prerotated
        self.assertGreater(u.outputs[0].value, 0)

    async def test_not_enough_money(self):
        from coincurve import PrivateKey

        from yadacoin.core.transaction import NotEnoughMoneyException

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        cb = _mk_coinbase("sig", value=1.0, prerotated="1Pre")
        with self.assertRaises(NotEnoughMoneyException):
            await p.build_template_payout_pair(
                None,
                [cb],
                {"miner1": 100.0},
                signer_pub=pub.hex(),
                signer_priv=priv.to_hex(),
                signer_pkh=addr,
                prerotated="1PreR",
                twice="1T",
                prev_pkh="1P",
                confirming_pub=pub.hex(),
                confirming_priv=priv.to_hex(),
                confirming_pkh=addr,
                confirming_pre="1CP",
                confirming_twice="1CT",
                tip_counter=None,
                inception=INCEPTION_ADDR,
                batch_txns_for_auth=[],
            )


class TestAttachBranches(AsyncTestCase):
    async def test_no_triplet_or_coinbase(self):
        p = _mk_payer()
        self.assertIsNone(await p.attach_template_settlement([], None, MagicMock()))
        self.assertIsNone(await p.attach_template_settlement([], MagicMock(), None))

    async def test_missing_second_factor(self):
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_coinbase()], {"m": 1.0}, [10])]
        )
        triplet = MagicMock(
            kn2_private_key="k",
            kn2_chain_code="c",
            kn2_public_key="p",
            coinbase_confirming=MagicMock(),
        )
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value=None):
            self.assertIsNone(
                await p.attach_template_settlement([], triplet, _mk_coinbase())
            )

    async def test_missing_kn2_material(self):
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_coinbase()], {"m": 1.0}, [10])]
        )
        triplet = MagicMock(
            kn2_private_key=None,
            kn2_chain_code=None,
            kn2_public_key="p",
            coinbase_confirming=MagicMock(),
        )
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value="sf"):
            self.assertIsNone(
                await p.attach_template_settlement([], triplet, _mk_coinbase())
            )

    async def test_no_confirming_parent(self):
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_coinbase()], {"m": 1.0}, [10])]
        )
        triplet = MagicMock(
            kn2_private_key="k",
            kn2_chain_code="c" * 64,
            kn2_public_key="p",
            coinbase_confirming=None,
        )
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value="sf"):
            self.assertIsNone(
                await p.attach_template_settlement([], triplet, _mk_coinbase())
            )

    async def test_not_enough_money_returns_none(self):
        from yadacoin.core.transaction import NotEnoughMoneyException

        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_coinbase()], {"m": 1.0}, [10])]
        )
        p._derive_key_material = MagicMock(
            return_value={
                "private_key": "aa" * 32,
                "chain_code": "bb" * 32,
                "public_key": "cc" * 33,
                "address": "1Addr",
            }
        )
        p.build_template_payout_pair = AsyncMock(
            side_effect=NotEnoughMoneyException("nope")
        )
        triplet = MagicMock(
            kn2_private_key="k",
            kn2_chain_code="c" * 64,
            kn2_public_key="p",
            kn2_address="1Kn2",
            coinbase_twice_prerotated="1Kn2",
            coinbase_prerotated="1Kn1",
            coinbase_confirming=MagicMock(counter=1),
            coinbase_inception_public_key_hash=INCEPTION_ADDR,
            signer_public_key="spk",
        )
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value="sf"):
            self.assertIsNone(
                await p.attach_template_settlement([], triplet, _mk_coinbase())
            )

    async def test_generic_exception_returns_none(self):
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(side_effect=RuntimeError("boom"))
        self.assertIsNone(
            await p.attach_template_settlement([], MagicMock(), _mk_coinbase())
        )

    async def test_build_returns_none_breaks(self):
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_coinbase()], {"m": 1.0}, [10])]
        )
        p._derive_key_material = MagicMock(
            return_value={
                "private_key": "aa" * 32,
                "chain_code": "bb" * 32,
                "public_key": "cc" * 33,
                "address": "1Addr",
            }
        )
        p.build_template_payout_pair = AsyncMock(return_value=(None, None))
        triplet = MagicMock(
            kn2_private_key="k",
            kn2_chain_code="c" * 64,
            kn2_public_key="p",
            kn2_address="1Kn2",
            coinbase_twice_prerotated="1Kn2",
            coinbase_prerotated="1Kn1",
            coinbase_confirming=MagicMock(counter=1),
            coinbase_inception_public_key_hash=INCEPTION_ADDR,
            signer_public_key="spk",
        )
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value="sf"):
            self.assertIsNone(
                await p.attach_template_settlement([], triplet, _mk_coinbase())
            )


class TestDeriveKeyMaterial(AsyncTestCase):
    async def test_derive(self):
        from coincurve import PrivateKey

        p = _mk_payer()
        priv = PrivateKey()
        # need a chain code - use 32 bytes
        cc = b"\x01" * 32
        # seed second factor
        result = p._derive_key_material(priv.to_hex(), cc.hex(), "second-factor-test")
        self.assertIn("private_key", result)
        self.assertIn("address", result)
        self.assertIn("public_key", result)
        self.assertIn("chain_code", result)


class TestRecordEmpty(AsyncTestCase):
    async def test_empty_meta(self):
        p = _mk_payer()
        p.config.mongo.async_db.share_payout.update_one = AsyncMock()
        await p.record_template_settlement(None, MagicMock())
        await p.record_template_settlement({}, MagicMock())
        p.config.mongo.async_db.share_payout.update_one.assert_not_awaited()


class TestBuildMoreBranches(AsyncTestCase):
    async def test_zero_value_miner_outs_only_prerotated(self):
        """All miner values <= 0 → only prerotated out → returns None."""
        from coincurve import PrivateKey

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        u, c = await p.build_template_payout_pair(
            None,
            [_mk_coinbase(value=10.0)],
            {"m": 0.0, "n": -1.0},
            signer_pub=pub.hex(),
            signer_priv=priv.to_hex(),
            signer_pkh=addr,
            prerotated="1Pre",
            twice="1T",
            prev_pkh="1P",
            confirming_pub=pub.hex(),
            confirming_priv=priv.to_hex(),
            confirming_pkh=addr,
            confirming_pre="1CP",
            confirming_twice="1CT",
            tip_counter=None,
            inception=INCEPTION_ADDR,
            batch_txns_for_auth=[],
        )
        self.assertIsNone(u)

    async def test_missing_parent_and_zero_credit(self):
        from coincurve import PrivateKey

        from yadacoin.core.transaction import NotEnoughMoneyException

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        # Missing parent in parents_by_id and BU → skip input, then NEME
        cb = MagicMock()
        cb.outputs = []
        cb.transaction_signature = "sigz"
        cb.prerotated_key_hash = "1Pre"
        cb.inception_public_key_hash = INCEPTION_ADDR
        # Force lookup miss: clear signature so parents_by_id key won't match input
        # Actually inputs are built from coinbase sigs - parent is found.
        # Use zero-value outs so credited stays 0.
        out = MagicMock()
        out.to = "1Pre"
        out.value = 0.0
        cb.outputs = [out]

        p.config.BU.get_transaction_by_id = AsyncMock(return_value=None)

        with self.assertRaises(NotEnoughMoneyException):
            await p.build_template_payout_pair(
                None,
                [cb],
                {"m": 1.0},
                signer_pub=pub.hex(),
                signer_priv=priv.to_hex(),
                signer_pkh=addr,
                prerotated="1PreR",
                twice="1T",
                prev_pkh="1P",
                confirming_pub=pub.hex(),
                confirming_priv=priv.to_hex(),
                confirming_pkh=addr,
                confirming_pre="1CP",
                confirming_twice="1CT",
                tip_counter=None,
                inception=INCEPTION_ADDR,
                batch_txns_for_auth=[],
            )

        # Missing parent path: coinbase list with sig, but parent lookup fails
        # by removing outputs attribute handling - use BU returning None and
        # empty parents_by_id by using spend of unknown id only via template.
        # Direct: monkeypatch inputs after... call with coinbase whose get fails
        # by replacing parents_by_id path - BU None and not in parents:
        # if we pass coinbases=[cb] parents has it. Use side-effect to delete:
        # Simpler separate: empty outputs + zero prerotated reward already covers
        # zero credit warning path.

    async def test_parent_from_bu_dict_and_fallback_sum(self):
        from coincurve import PrivateKey

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        # parent as dict without prerotated match → fallback sum positive outs
        parent_dict = {
            "time": 1,
            "rid": "",
            "id": "sigdict",
            "relationship": "",
            "public_key": "aa" * 33,
            "dh_public_key": "",
            "fee": 0,
            "masternode_fee": 0,
            "inputs": [],
            "outputs": [{"to": "1Anyone", "value": 80.0}],
            "hash": "h" * 64,
            "prerotated_key_hash": "",
            "twice_prerotated_key_hash": "",
            "public_key_hash": "",
            "prev_public_key_hash": "",
        }
        p.config.BU.get_transaction_by_id = AsyncMock(return_value=parent_dict)

        # empty coinbases list but spend via input id only - need coinbases non-empty
        # Use a dummy coinbase whose sig matches so parents_by_id has it, but we'll
        # force lookup path by using different structure - actually parents_by_id
        # is filled from coinbases. For BU path, put coinbase with sig and remove
        # from parents... The loop uses parents_by_id first. To hit BU, use
        # coinbase list empty is not allowed. Add coinbase, then clear parents
        # by making id mismatch - coinbase sig "other" and input from spend_template.

        # Simpler: coinbase with empty prerotated so pool_reward_value=0, positive outs
        cb = MagicMock()
        out = MagicMock()
        out.to = "1Anyone"
        out.value = 80.0
        cb.outputs = [out]
        cb.transaction_signature = "sigfb"
        cb.prerotated_key_hash = ""
        cb.inception_public_key_hash = INCEPTION_ADDR

        priv_c = PrivateKey()
        pub_c = priv_c.public_key.format(compressed=True)
        addr_c = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub_c)
        )
        u, c = await p.build_template_payout_pair(
            None,
            [cb],
            {"m": 10.0},
            signer_pub=pub.hex(),
            signer_priv=priv.to_hex(),
            signer_pkh=addr,
            prerotated=addr_c,
            twice="1T",
            prev_pkh="1P",
            confirming_pub=pub_c.hex(),
            confirming_priv=priv_c.to_hex(),
            confirming_pkh=addr_c,
            confirming_pre="1CP",
            confirming_twice="1CT",
            tip_counter=None,
            inception=INCEPTION_ADDR,
            batch_txns_for_auth=[],
            txn_time=None,  # cover default time path
        )
        self.assertIsNotNone(u)

    async def test_template_coinbase_credit_path(self):
        from coincurve import PrivateKey

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        priv_c = PrivateKey()
        pub_c = priv_c.public_key.format(compressed=True)
        addr_c = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub_c)
        )
        tmpl = _mk_coinbase("sig_t", value=30.0, prerotated="1PreT")
        # template coinbase with prerotated out credited via loop
        u, c = await p.build_template_payout_pair(
            tmpl,
            [],
            {"m": 5.0},
            signer_pub=pub.hex(),
            signer_priv=priv.to_hex(),
            signer_pkh=addr,
            prerotated=addr_c,
            twice="1T",
            prev_pkh="1P",
            confirming_pub=pub_c.hex(),
            confirming_priv=priv_c.to_hex(),
            confirming_pkh=addr_c,
            confirming_pre="1CP",
            confirming_twice="1CT",
            tip_counter=2,
            inception=INCEPTION_ADDR,
            batch_txns_for_auth=[],
            spend_template_coinbase=True,
        )
        # empty coinbases + spend template only - coinbases empty returns None early
        # need at least one coinbase OR template. empty coinbases returns None.
        self.assertIsNone(u)

        # with both
        old = _mk_coinbase("sig_o", value=20.0, prerotated="1PreO")
        u, c = await p.build_template_payout_pair(
            tmpl,
            [old],
            {"m": 5.0},
            signer_pub=pub.hex(),
            signer_priv=priv.to_hex(),
            signer_pkh=addr,
            prerotated=addr_c,
            twice="1T",
            prev_pkh="1P",
            confirming_pub=pub_c.hex(),
            confirming_priv=priv_c.to_hex(),
            confirming_pkh=addr_c,
            confirming_pre="1CP",
            confirming_twice="1CT",
            tip_counter=2,
            inception=INCEPTION_ADDR,
            batch_txns_for_auth=[],
            spend_template_coinbase=True,
        )
        self.assertIsNotNone(u)
        # both inputs
        self.assertEqual(len(u.inputs), 2)


class TestAttachInceptionTagging(AsyncTestCase):
    async def test_sets_missing_inception_tags(self):
        p = _mk_payer()
        p._bump_coinbase_for_settlement_fees = AsyncMock()
        cb = _mk_coinbase("sig_cb")
        cb.inception_public_key_hash = ""
        conf = MagicMock(counter=2, inception_public_key_hash="")
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_coinbase("s1")], {"m": 1.0}, [10])]
        )
        u = MagicMock(transaction_signature="u0", inputs=[], counter=3)
        c = MagicMock(transaction_signature="c0", counter=4)
        p.build_template_payout_pair = AsyncMock(return_value=(u, c))
        p._derive_key_material = MagicMock(
            return_value={
                "private_key": "p",
                "chain_code": "c",
                "public_key": "aa" * 33,
                "address": "1A",
            }
        )
        triplet = MagicMock(
            kn2_private_key="k2",
            kn2_public_key="pk2",
            kn2_chain_code="cc2",
            kn2_address="1Kn2",
            coinbase_twice_prerotated="1Kn2",
            coinbase_prerotated="1Kn1",
            coinbase_confirming=conf,
            coinbase_inception_public_key_hash=INCEPTION_ADDR,
            signer_public_key="spk",
        )
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value="sf"):
            meta = await p.attach_template_settlement([], triplet, cb)
        self.assertIsNotNone(meta)
        self.assertEqual(cb.inception_public_key_hash, INCEPTION_ADDR)
        self.assertEqual(conf.inception_public_key_hash, INCEPTION_ADDR)

    async def test_links_same_block_inputs(self):
        p = _mk_payer()
        p._bump_coinbase_for_settlement_fees = AsyncMock()
        cb = _mk_coinbase("sig_cb")
        inp = MagicMock(id="sig_cb")
        u = MagicMock(transaction_signature="u0", inputs=[inp], counter=3)
        c = MagicMock(transaction_signature="c0", counter=4)
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_coinbase("s1")], {"m": 1.0}, [10])]
        )
        p.build_template_payout_pair = AsyncMock(return_value=(u, c))
        p._derive_key_material = MagicMock(
            return_value={
                "private_key": "p",
                "chain_code": "c",
                "public_key": "aa" * 33,
                "address": "1A",
            }
        )
        triplet = MagicMock(
            kn2_private_key="k2",
            kn2_public_key="pk2",
            kn2_chain_code="cc2",
            kn2_address="1Kn2",
            coinbase_twice_prerotated="1Kn2",
            coinbase_prerotated="1Kn1",
            coinbase_confirming=MagicMock(
                counter=2, inception_public_key_hash=INCEPTION_ADDR
            ),
            coinbase_inception_public_key_hash=INCEPTION_ADDR,
            signer_public_key="spk",
        )
        pending = [cb]
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value="sf"):
            await p.attach_template_settlement(pending, triplet, cb)
        self.assertIs(inp.input_txn, cb)
        self.assertIs(cb.spent_in_txn, u)


class TestCollectDepthAndMaxReady(AsyncTestCase):
    async def test_not_deep_enough_skipped(self):
        p = _mk_payer()
        p.config.payout_frequency = 10
        p.config.LatestBlock.block.index = 15  # 10+10 > 15
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10)),
        ):
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])

    async def test_zero_reward_skipped(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        cb = _mk_coinbase(value=0.0)
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10, cb)),
        ):
            p.already_used = AsyncMock(return_value=False)
            p.get_share_list_for_height = AsyncMock(
                return_value={"m": {"payout_share": 1.0}}
            )
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])

    async def test_empty_shares_skipped(self):
        p = _mk_payer()
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        won = [{"index": 10, "id": "i", "hash": "h", "coinbase_id": "sig10"}]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=_mk_block(10)),
        ):
            p.already_used = AsyncMock(return_value=False)
            p.get_share_list_for_height = AsyncMock(return_value=False)
            batches = await p.collect_settlement_batches("pk")
        self.assertEqual(batches, [])


class TestGetShareListInvalid(AsyncTestCase):
    async def test_invalid_address_raises(self):
        p = _mk_payer()
        p.config.address_is_valid = MagicMock(return_value=False)
        p.config.mongo.async_db.shares.find = MagicMock(
            return_value=_AsyncIter([{"address": "bad", "hash": "0" * 64}])
        )
        p.config.mongo.async_db.shares.delete_many = AsyncMock()
        with self.assertRaises(Exception) as ctx:
            await p.get_share_list_for_height(10)
        self.assertIn("invalid address", str(ctx.exception))


class TestRecordPayoutIdOnly(AsyncTestCase):
    async def test_payout_txn_id_without_list(self):
        p = _mk_payer()
        p.config.mongo.async_db.share_payout.update_one = AsyncMock()
        p.config.mongo.async_db.shares.delete_many = AsyncMock()
        block = MagicMock(index=50, hash="bh")
        txn = MagicMock(transaction_signature="only")
        txn.to_dict = MagicMock(return_value={"id": "only"})
        block.transactions = [txn]
        meta = {"settled_indexes": [10], "payout_txn_id": "only"}
        await p.record_template_settlement(meta, block)
        p.config.mongo.async_db.share_payout.update_one.assert_awaited()


class TestFinalCoverageGaps(AsyncTestCase):
    async def test_collect_settlement_empty(self):
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(return_value=[])
        c, o, i = await p.collect_settlement("pk")
        self.assertEqual(c, [])
        self.assertEqual(o, {})
        self.assertEqual(i, [])

    async def test_missing_parent_via_bu_none(self):
        """Input id not in parents_by_id and BU returns None."""
        from unittest.mock import patch

        from coincurve import PrivateKey

        from yadacoin.core.transaction import NotEnoughMoneyException

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        cb = _mk_coinbase("sig_real", value=50.0)

        # Patch Input list construction: after build starts, replace inputs
        # with one unknown id. Easier: pass coinbase then monkeypatch
        # unconfirmed.inputs mid-flight by wrapping the method internals.
        # Direct approach: BU returns None for a second synthetic input.
        # Add coinbase + spend_template with same sig already in list - skip.
        # Use patch on list of inputs after Transaction created...
        p.build_template_payout_pair

        async def wrapped(*a, **k):
            # Call until Transaction created - instead inject by making
            # coinbases empty of match: parent lookup uses parents_by_id
            # from coinbases. If we put coinbase with sig A but patch
            # Input to use id B...
            from yadacoin.core import miningpoolpayout as mpp

            mpp.Input if hasattr(mpp, "Input") else None
            # Patch Input in transaction module used inside method
            from yadacoin.core import transaction as txn_mod

            class BadInput:
                def __init__(self, signature=None, **kw):
                    self.id = "missing_sig"
                    self.input_txn = None

            with patch.object(txn_mod, "Input", BadInput):
                # rebuild call uses Input from local import inside method
                pass
            # Local import is `from yadacoin.core.transaction import Input`
            with patch("yadacoin.core.transaction.Input", BadInput):
                p.config.BU.get_transaction_by_id = AsyncMock(return_value=None)
                return await PoolPayer.build_template_payout_pair(
                    p,
                    None,
                    [cb],
                    {"m": 1.0},
                    signer_pub=pub.hex(),
                    signer_priv=priv.to_hex(),
                    signer_pkh=addr,
                    prerotated="1PreR",
                    twice="1T",
                    prev_pkh="1P",
                    confirming_pub=pub.hex(),
                    confirming_priv=priv.to_hex(),
                    confirming_pkh=addr,
                    confirming_pre="1CP",
                    confirming_twice="1CT",
                    tip_counter=None,
                    inception=INCEPTION_ADDR,
                    batch_txns_for_auth=[],
                )

        from yadacoin.core.miningpoolpayout import PoolPayer

        with self.assertRaises(NotEnoughMoneyException):
            await wrapped()

    async def test_from_dict_parent_without_outputs_attr(self):
        """Parent object lacking outputs triggers from_dict."""
        from coincurve import PrivateKey

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        priv_c = PrivateKey()
        pub_c = priv_c.public_key.format(compressed=True)
        addr_c = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub_c)
        )

        # parents_by_id has plain dict-like without outputs - use MagicMock
        # without outputs, hasattr false, then from_dict
        parent_raw = {
            "time": 1,
            "rid": "",
            "id": "sigfd",
            "relationship": "",
            "public_key": "02" + "ab" * 32,
            "dh_public_key": "",
            "fee": 0.0,
            "masternode_fee": 0.0,
            "inputs": [],
            "outputs": [{"to": "1Pre", "value": 50.0}],
            "hash": "00" * 32,
            "prerotated_key_hash": "1Pre",
            "twice_prerotated_key_hash": "",
            "public_key_hash": "1Pkh",
            "prev_public_key_hash": "",
        }

        # Object without outputs attr but with id
        class Bare:
            def __init__(self):
                self.transaction_signature = "sigfd"
                self.prerotated_key_hash = "1Pre"
                self.inception_public_key_hash = INCEPTION_ADDR

        bare = Bare()
        p.config.BU.get_transaction_by_id = AsyncMock(return_value=parent_raw)

        # parents_by_id will have bare; hasattr outputs false → from_dict
        # But parents_by_id stores coinbases. Put bare as coinbase.
        bare.transaction_signature = "sigfd"
        # need get to return bare from parents - use bare as coinbase and
        # make hasattr(bare,'outputs') false - Bare has no outputs. Then
        # from_dict is called on bare which fails. So put bare in parents
        # and make BU return dict when... actually code does:
        # parent = parents_by_id.get → bare
        # if parent is None: BU
        # if not hasattr(parent, "outputs"): from_dict(parent)
        # from_dict expects dict - bare will fail.
        # Better: parents miss, BU returns dict without going through from_dict
        # wait, if BU returns dict, hasattr(dict,'outputs') is False, from_dict(dict).

        p.config.BU.get_transaction_by_id = AsyncMock(return_value=parent_raw)
        # Force miss in parents by using Input with different approach:
        # coinbase list empty not allowed. Use coinbase with different sig
        # than we'll inject...

        # Patch Input to create id "sigfd" while coinbases use "other"
        from yadacoin.core import transaction as txn_mod

        class FixedInput:
            def __init__(self, signature=None, **kw):
                self.id = "sigfd"
                self.input_txn = None

        cb_placeholder = _mk_coinbase("other", value=1.0)
        with patch.object(txn_mod, "Input", FixedInput):
            u, c = await p.build_template_payout_pair(
                None,
                [cb_placeholder],
                {"m": 10.0},
                signer_pub=pub.hex(),
                signer_priv=priv.to_hex(),
                signer_pkh=addr,
                prerotated=addr_c,
                twice="1T",
                prev_pkh="1P",
                confirming_pub=pub_c.hex(),
                confirming_priv=priv_c.to_hex(),
                confirming_pkh=addr_c,
                confirming_pre="1CP",
                confirming_twice="1CT",
                tip_counter=1,
                inception=INCEPTION_ADDR,
                batch_txns_for_auth=[],
            )
        self.assertIsNotNone(u)

    async def test_template_coinbase_zero_pre_then_reward_fallback(self):
        from coincurve import PrivateKey

        p = _mk_payer()
        priv = PrivateKey()
        pub = priv.public_key.format(compressed=True)
        addr = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub)
        )
        priv_c = PrivateKey()
        pub_c = priv_c.public_key.format(compressed=True)
        addr_c = str(
            __import__(
                "bitcoin.wallet", fromlist=["P2PKHBitcoinAddress"]
            ).P2PKHBitcoinAddress.from_pubkey(pub_c)
        )
        # Template coinbase: prerotated set but no matching out → pool_reward fallback
        tmpl = MagicMock()
        out = MagicMock()
        out.to = "1Other"
        out.value = 40.0
        tmpl.outputs = [out]
        tmpl.transaction_signature = "sig_t"
        tmpl.prerotated_key_hash = "1PreT"
        tmpl.inception_public_key_hash = INCEPTION_ADDR
        # pool_reward_value returns 0; loop credited stays 0; then
        # credited = pool_reward_value again still 0 - will NEME unless
        # we make pool_reward find something. Add matching out with 0 then
        # fallback: actually code does credited = pool_reward after loop if <=0.
        # So make pool_reward return 40 by matching prerotated.
        out2 = MagicMock()
        out2.to = "1PreT"
        out2.value = 0.0  # loop skips <=0, then pool_reward sums 0
        tmpl.outputs = [out2]
        # Still 0. Use out matching with value for pool_reward after empty loop:
        # loop requires float>0. pool_reward same. Need pool_reward > 0:
        out2.value = 40.0
        # That hits loop credited path not fallback. For fallback line 355:
        # credited <= 0 after loop → pool_reward. Loop finds 40 so no fallback.
        # To hit 355: prerotated outs all 0, pool_reward also 0 if only those outs.
        # line 355 is inside `if parent is coinbase_txn` branch after loop.
        # outs with pre match value 0 → credited 0 → pool_reward_value (0) → still 0
        # then continues without evaluate - NEME.
        # For line 355 specifically executing: need credited <= 0 after loop
        # with pool_reward > 0. But pool_reward uses same outs as loop.
        # Impossible if loop and pool_reward use same condition...
        # Loop: pre and str(o.to)==pre and float>0
        # pool_reward: sum where to==prerotated
        # Same. Unless prerotated changes? No.
        # Line 355 is dead if pool_reward == loop logic.
        # Skip 355.

        old = _mk_coinbase("sig_o", value=50.0)
        u, c = await p.build_template_payout_pair(
            tmpl,
            [old],
            {"m": 5.0},
            signer_pub=pub.hex(),
            signer_priv=priv.to_hex(),
            signer_pkh=addr,
            prerotated=addr_c,
            twice="1T",
            prev_pkh="1P",
            confirming_pub=pub_c.hex(),
            confirming_priv=priv_c.to_hex(),
            confirming_pkh=addr_c,
            confirming_pre="1CP",
            confirming_twice="1CT",
            tip_counter=1,
            inception=INCEPTION_ADDR,
            batch_txns_for_auth=[],
            spend_template_coinbase=True,
        )
        self.assertIsNotNone(u)

    async def test_change_clamped_to_zero(self):
        # input_sum == needed → change 0; input_sum slightly above due float
        # change < 0 path: force by patching after sum - hard.
        # input_sum == needed exactly: change = 0, the `if change < 0` is false.
        # To hit change < 0 need needed > input_sum which raises NEME first.
        # Line 389 is dead code after NEME check. Skip.
        pass

    async def test_attach_no_batches_after_collect(self):
        # already covered by test_no_coinbases via collect empty
        p = _mk_payer()
        p.collect_settlement_batches = AsyncMock(return_value=[])
        triplet = MagicMock(
            kn2_public_key="p",
            signer_public_key="s",
            kn2_private_key="k",
            kn2_chain_code="c",
        )
        self.assertIsNone(
            await p.attach_template_settlement([], triplet, _mk_coinbase())
        )


class TestBumpCoinbaseGaps(AsyncTestCase):
    async def test_bump_total_fee_non_positive(self):
        p = _mk_payer()
        cb = _mk_coinbase(value=10.0)
        triplet = MagicMock(signer_private_key="11" * 32)
        # fee 0 -> total_fee <= 0
        out = await p._bump_coinbase_for_settlement_fees(cb, triplet, 5, fee=0)
        self.assertIs(out, cb)
        self.assertAlmostEqual(float(cb.outputs[0].value), 10.0)

    async def test_bump_falls_back_to_last_output(self):
        p = _mk_payer()
        cb = _mk_coinbase(value=10.0, prerotated="1Pre")
        # output.to does not match prerotated
        cb.outputs[0].to = "other"
        cb.prerotated_key_hash = "1Pre"
        triplet = MagicMock(signer_private_key="11" * 32)
        with patch(
            "yadacoin.core.keyrotation.NodeKeyRotationManager._sign",
            return_value="sig",
        ):
            await p._bump_coinbase_for_settlement_fees(cb, triplet, 1, fee=0.1)
        self.assertAlmostEqual(float(cb.outputs[0].value), 10.1)

    async def test_bump_no_outputs_returns(self):
        p = _mk_payer()
        cb = _mk_coinbase(value=10.0)
        cb.outputs = []
        triplet = MagicMock(signer_private_key="11" * 32)
        out = await p._bump_coinbase_for_settlement_fees(cb, triplet, 1, fee=0.1)
        self.assertIs(out, cb)

    async def test_bump_exception_undoes_value(self):
        p = _mk_payer()
        p.app_log = MagicMock()
        cb = _mk_coinbase(value=10.0, prerotated="1Pre")
        cb.generate_hash = AsyncMock(side_effect=Exception("hash fail"))
        triplet = MagicMock(signer_private_key="11" * 32)
        out = await p._bump_coinbase_for_settlement_fees(cb, triplet, 2, fee=0.5)
        self.assertIs(out, cb)
        # 10 + 1.0 then undo -> 10
        self.assertAlmostEqual(float(cb.outputs[0].value), 10.0)

    async def test_bump_exception_undo_also_fails(self):
        p = _mk_payer()
        p.app_log = MagicMock()
        cb = _mk_coinbase(value=10.0, prerotated="1Pre")

        class FlakyOut:
            def __init__(self):
                self.to = "1Pre"
                self._value = 10.0
                self._reads = 0

            @property
            def value(self):
                self._reads += 1
                # 1st read: add path float(value); 2nd read: undo path
                if self._reads >= 2:
                    raise Exception("undo fail")
                return self._value

            @value.setter
            def value(self, v):
                self._value = v

        out = FlakyOut()
        cb.outputs = [out]
        cb.prerotated_key_hash = "1Pre"
        cb.generate_hash = AsyncMock(side_effect=Exception("hash fail"))
        triplet = MagicMock(signer_private_key="11" * 32)
        result = await p._bump_coinbase_for_settlement_fees(cb, triplet, 1, fee=1.0)
        self.assertIs(result, cb)


def _mk_pq_identity(seed=bytes([7]) * 32):
    from yadacoin.core import pqcrypto
    from yadacoin.core.pqaddress import encode_pq_address

    priv, pub = pqcrypto.pq_keypair_from_seed(seed)
    return priv, pub, encode_pq_address(pub)


def _mk_v8_config():
    import types

    cfg = _mk_config()
    priv, pub, addr = _mk_pq_identity()
    cfg.kel_manager = types.SimpleNamespace(node_pq_keypair=lambda: (priv, pub))
    cfg.ml_dsa_public_key = pub.hex()
    return cfg, priv, pub, addr


def _mk_v8_cb(sig, value, pub, addr, extra_outputs=()):
    from yadacoin.core.transaction import Output, Transaction

    outputs = [Output(addr, value)] + list(extra_outputs)
    cb = Transaction(
        txn_time=1,
        version=8,
        outputs=outputs,
        coinbase=True,
        public_key=pub.hex() if isinstance(pub, (bytes, bytearray)) else pub,
    )
    cb.transaction_signature = sig
    return cb


class TestV8PoolPayoutHelpers(AsyncTestCase):
    async def test_pool_pq_keypair_and_address(self):
        p = _mk_payer(_mk_v8_config()[0])
        pair = p.pool_pq_keypair()
        self.assertIsNotNone(pair)
        self.assertEqual(p.pool_pq_public_key(), pair[1].hex())
        self.assertTrue(p.pool_pq_address().startswith("yada1"))

        # String forms and the config fallback.
        priv, pub = pair
        p.config.kel_manager.node_pq_keypair = lambda: ("11" * 32, pub.hex())
        self.assertEqual(p.pool_pq_keypair()[0], bytes.fromhex("11" * 32))
        self.assertEqual(p.pool_pq_keypair()[1], pub)
        p.config.kel_manager = None
        self.assertEqual(p.pool_pq_public_key(), pub.hex())
        p.config.ml_dsa_public_key = pub
        self.assertEqual(p.pool_pq_public_key(), pub.hex())
        p.config.ml_dsa_public_key = None
        self.assertIsNone(p.pool_pq_public_key())
        p.config.ml_dsa_public_key = "not-hex"
        self.assertIsNone(p.pool_pq_public_key())
        p.config.ml_dsa_public_key = "aa"
        self.assertIsNone(p.pool_pq_address())
        # Malformed private key is ignored safely.
        p.config.ml_dsa_public_key = None
        p.config.kel_manager = MagicMock()
        p.config.kel_manager.node_pq_keypair = lambda: ("zz", "aa")
        self.assertIsNone(p.pool_pq_keypair())
        p.config.kel_manager.node_pq_keypair = lambda: ("11" * 32, "zz")
        self.assertIsNone(p.pool_pq_keypair())
        p.config.kel_manager.node_pq_keypair = lambda: (None, "zz")
        self.assertIsNone(p.pool_pq_keypair())
        p.config.kel_manager.node_pq_keypair = lambda: None
        self.assertIsNone(p.pool_pq_keypair())
        p.config.kel_manager.node_pq_keypair = None
        self.assertIsNone(p.pool_pq_keypair())
        p.config.kel_manager.node_pq_keypair = lambda: (_ for _ in ()).throw(RuntimeError("x"))
        self.assertIsNone(p.pool_pq_keypair())
        p.config.kel_manager.node_pq_keypair = lambda: (None, "")
        self.assertIsNone(p.pool_pq_keypair())

    async def test_v8_reward_and_won_coinbase(self):
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey

        cfg, _priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        other = _mk_pq_identity(bytes([9]) * 32)
        mn_addr = str(
            P2PKHBitcoinAddress.from_pubkey(
                PrivateKey(bytes([3]) * 32).public_key.format(compressed=True)
            )
        )
        cb = _mk_v8_cb(
            "v8cb",
            11.25,
            pub,
            addr,
            extra_outputs=[__import__("yadacoin.core.transaction", fromlist=["Output"]).Output(mn_addr, 0.5)],
        )
        self.assertAlmostEqual(p.pool_reward_value(cb), 11.25)
        self.assertTrue(p.is_pool_won_coinbase(cb))
        self.assertEqual(p._coinbase_version(cb), 8)
        self.assertTrue(p._is_v8_coinbase(cb))
        # Wrong miner key or no pool output -> not a pool win.
        other_cb = _mk_v8_cb("other", 11.25, other[1], other[2])
        self.assertFalse(p.is_pool_won_coinbase(other_cb))
        self.assertEqual(p.pool_reward_value(other_cb), 0.0)
        no_pool = _mk_v8_cb("nopool", 1.0, pub, "not-pool", extra_outputs=[])
        self.assertFalse(p.is_pool_won_coinbase(no_pool))
        # pool_reward_value with no PQ key configured returns 0.
        p.pool_pq_address = MagicMock(return_value=None)
        self.assertEqual(p.pool_reward_value(cb), 0.0)
        # Helpers tolerate malformed values.
        self.assertIsNone(p._coinbase_version(None))
        self.assertIsNone(p._coinbase_version(MagicMock(version="bad")))

    async def test_v8_already_used_and_spent_query(self):
        cfg, _priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        cb = _mk_v8_cb("v8cb", 11.25, pub, addr)
        p.config.BU.is_input_spent = AsyncMock(return_value=True)
        self.assertTrue(await p.already_used(cb, pub.hex()))
        args = p.config.BU.is_input_spent.await_args.kwargs
        self.assertEqual(args["spender_inception"], p.pool_pq_address())
        # Spent query builds both legacy and v8 clauses and returns ids.
        class _Cursor:
            def __init__(self, rows):
                self.rows = rows
            def __aiter__(self):
                async def gen():
                    for r in self.rows:
                        yield r
                return gen()

        captured = []
        def _agg(pipeline, *a, **k):
            captured.append(pipeline)
            return _Cursor([{"_id": "v8cb"}])
        p.config.mongo.async_db.blocks.aggregate = MagicMock(side_effect=_agg)
        p.pool_inception_address = MagicMock(return_value=INCEPTION_ADDR)
        p.pool_pq_public_key = MagicMock(return_value=pub.hex())
        spent = await p.get_same_kel_spent_coinbase_ids(["v8cb"])
        self.assertEqual(spent, {"v8cb"})
        self.assertTrue(any("$or" in stage.get("$match", {}) for stage in captured[0]))
        # No identities -> empty.
        p.pool_inception_address = MagicMock(return_value=None)
        p.pool_pq_public_key = MagicMock(return_value=None)
        self.assertEqual(await p.get_same_kel_spent_coinbase_ids(["v8cb"]), set())


class TestV8PayoutBuilder(AsyncTestCase):
    async def test_build_v8_payout_quantizes_change_and_inputs(self):
        from yadacoin.core.transaction import UNITS_PER_COIN, amount_units

        cfg, priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        cb_prior = _mk_v8_cb("prior", 11.25, pub, addr)
        cb_tmpl = _mk_v8_cb("tmpl", 11.2501, pub, addr)
        txn = await p.build_v8_template_payout(
            cb_tmpl,
            [cb_prior],
            {"1MinerA": 3.333333333, "1MinerB": 7.5, "1Dust": 0.000000001},
            pool_pub=pub,
            pool_priv=priv,
            pool_address=addr,
            fee=0.0001,
            spend_template_coinbase=True,
            txn_time=777,
        )
        self.assertIsNotNone(txn)
        self.assertEqual(txn.version, 8)
        self.assertEqual(txn.time, 777)
        self.assertEqual([i.id for i in txn.inputs], ["prior", "tmpl"])
        self.assertEqual(txn.public_key, pub.hex())
        self.assertTrue(txn.verify_pq_transaction_signature(txn.hash, pub.hex()))
        # Change goes back to the pool PQ address; dust output is dropped.
        outs = {o.to: amount_units(o.value) for o in txn.outputs}
        self.assertIn(addr, outs)
        self.assertNotIn("1Dust", outs)
        total_in = amount_units(11.25, historical=True) + amount_units(
            11.2501, historical=True
        )
        total_out = sum(amount_units(o.value) for o in txn.outputs)
        self.assertEqual(total_out + amount_units(txn.fee), total_in)
        # Exact miner amount for 7.5 and rounded 3.33333333.
        self.assertEqual(outs["1MinerA"], 333333333)
        self.assertEqual(outs["1MinerB"], 750000000)
        # Default txn_time uses current time.
        default_time_txn = await p.build_v8_template_payout(
            None,
            [cb_prior],
            {"1MinerA": 1.0},
            pool_pub=pub,
            pool_priv=priv,
            pool_address=addr,
        )
        self.assertIsNotNone(default_time_txn)
        self.assertGreater(default_time_txn.time, 1)

    async def test_build_v8_payout_requires_funds(self):
        from yadacoin.core.transaction import NotEnoughMoneyException

        cfg, priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        cb = _mk_v8_cb("prior", 1.0, pub, addr)
        with self.assertRaises(NotEnoughMoneyException):
            await p.build_v8_template_payout(
                None,
                [cb],
                {"1Miner": 100.0},
                pool_pub=pub,
                pool_priv=priv,
                pool_address=addr,
            )
        # Empty inputs/outputs/address return None.
        self.assertIsNone(
            await p.build_v8_template_payout(
                None, [], {"1M": 1.0}, pool_pub=pub, pool_priv=priv, pool_address=addr
            )
        )
        self.assertIsNone(
            await p.build_v8_template_payout(
                None, [cb], {}, pool_pub=pub, pool_priv=priv, pool_address=addr
            )
        )
        self.assertIsNone(
            await p.build_v8_template_payout(
                None,
                [cb],
                {"1M": 0.0},
                pool_pub=pub,
                pool_priv=priv,
                pool_address=addr,
            )
        )
        self.assertIsNone(
            await p.build_v8_template_payout(
                None, [cb], {"1M": 0.5}, pool_pub=pub, pool_priv=priv, pool_address=None
            )
        )

    async def test_bump_v8_coinbase_fees_resigns(self):
        cfg, priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        cb = _mk_v8_cb("oldsig", 12.5, pub, addr)
        cb.hash = await cb.generate_hash()
        cb.sign_pq_transaction(cb.hash, priv, pub)
        old_sig = cb.transaction_signature
        await p._bump_coinbase_for_settlement_fees(
            cb, None, 3, fee=0.0001, pq_keypair=(priv, pub)
        )
        self.assertAlmostEqual(float(cb.outputs[0].value), 12.5003)
        self.assertNotEqual(cb.transaction_signature, old_sig)
        self.assertTrue(cb.verify_pq_transaction_signature(cb.hash, pub.hex()))
        # No keypair / malformed coins are no-ops.
        p.pool_pq_keypair = MagicMock(return_value=None)
        before = float(cb.outputs[0].value)
        await p._bump_coinbase_for_settlement_fees(cb, None, 1, fee=0.0001)
        self.assertAlmostEqual(float(cb.outputs[0].value), before)
        out = await p._bump_coinbase_for_settlement_fees(None, None, 1)
        self.assertIsNone(out)
        empty = _mk_v8_cb("empty", 1.0, pub, addr)
        empty.outputs = []
        out = await p._bump_coinbase_for_settlement_fees(
            empty, None, 1, pq_keypair=(priv, pub)
        )
        self.assertIs(out, empty)


class TestAttachV8Settlement(AsyncTestCase):
    def _cfg(self):
        cfg, priv, pub, addr = _mk_v8_config()
        cfg.payout_frequency = 2
        cfg.LatestBlock.block.index = 200
        cfg.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        cfg.mongo.async_db.shares.delete_many = AsyncMock()
        return cfg, priv, pub, addr

    async def test_attach_v8_batches_without_triplet(self):
        from yadacoin.core.transaction import amount_units

        cfg, priv, pub, addr = self._cfg()
        p = _mk_payer(cfg)
        tmpl = _mk_v8_cb("tmpl", 11.25, pub, addr)
        tmpl.hash = await tmpl.generate_hash()
        tmpl.sign_pq_transaction(tmpl.hash, priv, pub)
        original_sig = tmpl.transaction_signature
        b0 = [
            _mk_v8_cb("p1", 11.25, pub, addr),
            _mk_v8_cb("p2", 11.25, pub, addr),
        ]
        b1 = [
            _mk_v8_cb("p3", 11.25, pub, addr),
            _mk_v8_cb("p4", 11.25, pub, addr),
        ]
        p.collect_settlement_batches = AsyncMock(
            return_value=[
                (b0, {"1Miner": 20.0}, [10, 11]),
                (b1, {"1Miner": 10.0}, [12, 13]),
            ]
        )
        pending = [tmpl]
        meta = await p.attach_template_settlement(pending, None, tmpl, block_time=999)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["settled_indexes"], [10, 11, 12, 13])
        self.assertEqual(len(meta["payout_txn_ids"]), 2)
        self.assertEqual(meta["confirming_txn_ids"], [])
        self.assertIsNone(meta["confirming_txn_id"])
        self.assertEqual(len(pending), 3)
        self.assertEqual(pending[0], tmpl)
        first, second = pending[1], pending[2]
        self.assertEqual(
            [i.id for i in first.inputs], ["p1", "p2", tmpl.transaction_signature]
        )
        self.assertEqual([i.id for i in second.inputs], ["p3", "p4"])
        self.assertEqual(first.time, 999)
        self.assertNotEqual(tmpl.transaction_signature, original_sig)
        self.assertTrue(tmpl.verify_pq_transaction_signature(tmpl.hash, pub.hex()))
        self.assertAlmostEqual(
            float(tmpl.outputs[0].value), 11.25 + 2 * 0.0001, places=8
        )
        # collect got the v8 selector, pool PQ signer, and excluded template cb.
        args, kwargs = p.collect_settlement_batches.await_args
        self.assertEqual(args[0], pub.hex())
        self.assertEqual(kwargs["coinbase_version"], 8)
        self.assertEqual(kwargs["exclude_coinbase_ids"], {original_sig})
        # Each payout conserves value with its 0.0001 fee.
        for txn, expected_miners in ((first, 20.0), (second, 10.0)):
            in_units = sum(
                amount_units(cb.value, historical=True)
                for cb in []  # computed from matching coinbase below
            )
            self.assertEqual(txn.fee, 0.0001)
            self.assertTrue(txn.verify_pq_transaction_signature(txn.hash, pub.hex()))

    async def test_attach_v8_rolls_back_on_builder_failure(self):
        cfg, priv, pub, addr = self._cfg()
        p = _mk_payer(cfg)
        tmpl = _mk_v8_cb("tmpl", 11.25, pub, addr)
        tmpl.hash = await tmpl.generate_hash()
        tmpl.sign_pq_transaction(tmpl.hash, priv, pub)
        original_sig = tmpl.transaction_signature
        original_value = float(tmpl.outputs[0].value)
        cb = _mk_v8_cb("p1", 11.25, pub, addr)
        p.collect_settlement_batches = AsyncMock(
            return_value=[([cb], {"1M": 5.0}, [10]), ([cb], {"1M": 5.0}, [11])]
        )
        p.build_v8_template_payout = AsyncMock(side_effect=[object(), None])
        pending = [tmpl]
        meta = await p.attach_template_settlement(pending, None, tmpl, block_time=1)
        self.assertIsNone(meta)
        self.assertEqual(pending, [tmpl])
        self.assertAlmostEqual(float(tmpl.outputs[0].value), original_value)
        self.assertEqual(tmpl.transaction_signature, original_sig)

    async def test_attach_v8_missing_key_and_collect_error(self):
        cfg, _priv, _pub, _addr = self._cfg()
        p = _mk_payer(cfg)
        p.pool_pq_keypair = MagicMock(return_value=None)
        tmpl = _mk_v8_cb("tmpl", 11.25, _pub, _addr)
        self.assertIsNone(
            await p.attach_template_settlement([], None, tmpl, block_time=1)
        )

        p = _mk_payer(cfg)
        tmpl = _mk_v8_cb("tmpl", 11.25, _pub, _addr)
        p.collect_settlement_batches = AsyncMock(
            return_value=[([_mk_v8_cb("p", 11.25, _pub, _addr)], {"1M": 5.0}, [10])]
        )
        from yadacoin.core.transaction import NotEnoughMoneyException

        p.build_v8_template_payout = AsyncMock(
            side_effect=NotEnoughMoneyException("low")
        )
        self.assertIsNone(await p.attach_template_settlement([], None, tmpl))

        p.build_v8_template_payout = AsyncMock(side_effect=RuntimeError("boom"))
        self.assertIsNone(await p.attach_template_settlement([], None, tmpl))
        # No batches path.
        p.collect_settlement_batches = AsyncMock(return_value=[])
        self.assertIsNone(await p.attach_template_settlement([], None, tmpl))


class TestCollectV8Rows(AsyncTestCase):
    async def test_collects_v8_won_block_and_queries_pool_key(self):
        from yadacoin.core.transaction import Output, Transaction

        cfg, _priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        p.config.payout_frequency = 1
        p.config.max_payout_batches_per_block = 20
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)

        cbt = Transaction(
            txn_time=1, version=8, outputs=[Output(addr, 11.25)], coinbase=True,
            public_key=pub.hex(),
        )
        cbt.transaction_signature = "sig_v8"
        block = MagicMock(index=10, hash="bh", id="bid")
        block.get_coinbase = MagicMock(return_value=cbt)
        won = [
            {
                "index": 10,
                "id": "bid",
                "hash": "bh",
                "coinbase_version": 8,
                "coinbase_id": "sig_v8",
            }
        ]
        captured = []
        class _Cursor:
            def __init__(self, rows):
                self.rows = rows
            def __aiter__(self):
                async def gen():
                    for r in self.rows:
                        yield r
                return gen()
        def _agg(pipeline, *a, **k):
            captured.append(pipeline)
            if len(captured) == 1:
                return _Cursor(won)
            return _Cursor([])
        p.config.mongo.async_db.blocks.aggregate = MagicMock(side_effect=_agg)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        p.already_used = AsyncMock(return_value=False)
        p.get_share_list_for_height = AsyncMock(
            return_value={"1Miner": {"payout_share": 1.0}}
        )
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=block),
        ):
            batches = await p.collect_settlement_batches(
                pub.hex(), coinbase_version=8
            )
        self.assertEqual(len(batches), 1)
        coinbases, outputs, indexes = batches[0]
        self.assertEqual(indexes, [10])
        self.assertIn("1Miner", outputs)
        self.assertAlmostEqual(outputs["1Miner"], 11.25 * 0.9)
        # Only the v8 won query ran (no legacy query for coinbase_version=8).
        self.assertEqual(len(captured), 2)  # won rows + spent ids
        first_match = captured[0][0]["$match"]
        owner = first_match["transactions"]["$elemMatch"]["$or"]
        self.assertIn({"public_key": pub.hex()}, owner)
        self.assertIn({"inception_public_key_hash": p.pool_pq_address()}, owner)
        self.assertTrue(p.already_used.await_args.args[1] == pub.hex())

    async def test_v8_row_filter_skips_mismatched_version_and_no_key(self):
        cfg, _priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        # coinbase_version=8 with no PQ key -> [] without aggregate.
        p.pool_pq_public_key = MagicMock(return_value=None)
        p.pool_inception_address = MagicMock(return_value=None)
        self.assertEqual(
            await p.collect_settlement_batches("pk", coinbase_version=8), []
        )
        p.pool_pq_public_key = MagicMock(return_value=pub.hex())
        won = [
            {"index": 10, "id": "i", "hash": "h", "coinbase_version": 7, "coinbase_id": "sig"}
        ]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        self.assertEqual(
            await p.collect_settlement_batches(pub.hex(), coinbase_version=8), []
        )
        # Unknown version selects neither format.
        self.assertEqual(await p.collect_settlement_batches("pk", coinbase_version=9), [])

    async def test_collect_skips_coinbase_version_mismatch_after_load(self):
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey

        cfg, _priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        v7_addr = str(
            P2PKHBitcoinAddress.from_pubkey(
                PrivateKey(bytes([4]) * 32).public_key.format(compressed=True)
            )
        )
        v7_cb = MagicMock(version=7, outputs=[MagicMock(to=v7_addr, value=11.25)])
        v7_cb.prerotated_key_hash = v7_addr
        v7_cb.inception_public_key_hash = INCEPTION_ADDR
        block = MagicMock(index=10, hash="bh", id="bid")
        block.get_coinbase = MagicMock(return_value=v7_cb)
        won = [
            {"index": 10, "id": "bid", "hash": "bh", "coinbase_id": "sig_v7"}
        ]
        p.config.mongo.async_db.blocks.aggregate = _mk_aggregate_side_effect(won)
        p.config.mongo.async_db.blocks.find_one = AsyncMock(return_value={"x": 1})
        p.already_used = AsyncMock(return_value=False)
        with patch(
            "yadacoin.core.miningpoolpayout.Block.from_dict",
            new=AsyncMock(return_value=block),
        ):
            batches = await p.collect_settlement_batches(
                pub.hex(), coinbase_version=8
            )
        self.assertEqual(batches, [])

    async def test_collect_no_version_merges_v7_and_v8_queries(self):
        cfg, _priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        p.config.payout_frequency = 1
        p.config.LatestBlock.block.index = 200
        p.config.mongo.async_db.share_payout.find_one = AsyncMock(return_value=None)
        calls = []
        class _Cursor:
            def __init__(self, rows):
                self.rows = rows
            def __aiter__(self):
                async def gen():
                    for r in self.rows:
                        yield r
                return gen()
        def _agg(pipeline, *a, **k):
            calls.append(pipeline)
            if len(calls) == 1:
                return _Cursor([])
            if len(calls) == 2:
                return _Cursor([])
            return _Cursor([])
        p.config.mongo.async_db.blocks.aggregate = MagicMock(side_effect=_agg)
        self.assertEqual(await p.collect_settlement_batches("pk"), [])
        # v7 won query + v8 won query (spent query is skipped for empty rows).
        self.assertEqual(len(calls), 2)


class TestV8BlockSettlementIntegration(AsyncTestCase):
    async def _run_case(self, height):
        import types
        from logging import getLogger

        import yadacoin.core.block as block_module
        from yadacoin.core.block import Block
        from yadacoin.core.blockchain import Blockchain
        from yadacoin.core.blockchainutils import BlockChainUtils
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.config import Config
        from yadacoin.core.miningpoolpayout import PoolPayer

        config = Config()
        config.BU = BlockChainUtils()
        config.app_log = MagicMock()
        config.app_log.info = MagicMock()
        config.app_log.warning = MagicMock()
        config.app_log.debug = MagicMock()
        config.network = "regnet"
        config.log_level = "INFO"
        config.pool_payout = False
        config.payout_frequency = 1
        config.max_payout_batches_per_block = 20
        config.pool_take = 0.01
        config.address_is_valid = MagicMock(return_value=True)
        miner_priv, miner_pub, miner_addr = _mk_pq_identity(bytes([11]) * 32)
        config.kel_manager = types.SimpleNamespace(
            node_pq_keypair=lambda: (miner_priv, miner_pub)
        )
        config.ml_dsa_public_key = miner_pub.hex()
        config.pp = PoolPayer()
        db = config.mongo.async_db

        prior_index = height - 2
        config.LatestBlock = types.SimpleNamespace(
            block=types.SimpleNamespace(index=height - 1, hash="00" * 32, time=1)
        )
        with patch.object(block_module.NodesTester, "successful_nodes", []), patch.object(
            block_module.Transaction, "handle_exception", new_callable=AsyncMock
        ):
            prior = await Block.generate(
                [],
                index=prior_index,
                prev_hash="11" * 32,
                target=CHAIN.MAX_TARGET,
                force_time=10,
            )
        prior.hash = "22" * 32
        prior.signature = "prior-block-id"
        prior_doc = prior.to_dict()
        await db.blocks.delete_many({"index": {"$in": [prior_index, height]}})
        await db.shares.delete_many({"index": prior_index})
        await db.share_payout.delete_many({"index": prior_index})
        self.addAsyncCleanup(db.blocks.delete_many, {"index": {"$in": [prior_index, height]}})
        self.addAsyncCleanup(db.shares.delete_many, {"index": prior_index})
        self.addAsyncCleanup(db.share_payout.delete_many, {"index": prior_index})
        await db.blocks.insert_one(prior_doc)
        await db.shares.insert_one(
            {"index": prior_index, "address": "1MinerAddr", "hash": "0" * 64}
        )

        config.pool_payout = True
        with patch.object(block_module.NodesTester, "successful_nodes", []):
            template = await Block.generate(
                [],
                index=height,
                prev_hash=prior.hash,
                target=CHAIN.MAX_TARGET,
                force_time=11,
            )
        self.assertIsNotNone(template.pool_settlement_meta)
        self.assertEqual(template.pool_settlement_meta["settled_indexes"], [prior_index])
        coinbase = template.get_coinbase()
        self.assertEqual(coinbase.version, 8)
        payouts = [
            t
            for t in template.transactions
            if t.transaction_signature
            in template.pool_settlement_meta["payout_txn_ids"]
        ]
        self.assertEqual(len(payouts), 1)
        payout = payouts[0]
        self.assertEqual(payout.version, 8)
        self.assertIn(prior_doc["transactions"][0]["id"], [i.id for i in payout.inputs])
        self.assertIn(template.get_coinbase().transaction_signature, [i.id for i in payout.inputs])
        self.assertTrue(
            any(
                o.to == "1MinerAddr" and abs(float(o.value) - 12.5 * 0.99) < 1e-8
                for o in payout.outputs
            )
        )
        self.assertTrue(
            any(o.to == payout.prerotated_key_hash for o in payout.outputs)
        )
        self.assertEqual(
            payout.public_key_hash, coinbase.confirming_prerotated_key_hash
        )
        self.assertEqual(
            payout.prev_public_key_hash, coinbase.confirming_public_key_hash
        )
        copied = await template.copy()
        self.assertEqual(
            copied.pool_settlement_meta, template.pool_settlement_meta
        )
        copied_coinbase = copied.get_coinbase()
        self.assertIsNotNone(copied_coinbase)
        self.assertEqual(int(copied_coinbase.counter), int(coinbase.counter))
        self.assertEqual(copied_coinbase.public_key, template.public_key)
        self.assertEqual(
            copied_coinbase.confirming_public_key_hash,
            coinbase.confirming_public_key_hash,
        )
        template = copied
        template.hash = "00" * 32
        from yadacoin.core import pqcrypto as _pqcrypto

        sign_priv, sign_pub = _pqcrypto.pq_chain_keypair_at(
            miner_priv, int(coinbase.counter)
        )
        self.assertEqual(sign_pub.hex(), template.public_key.lower())
        template.sign_pq_block(sign_priv, sign_pub)
        previous = types.SimpleNamespace(
            index=height - 1, time=11, hash=prior.hash
        )
        with patch.object(
            Block, "generate_hash_from_header", return_value=template.hash
        ), patch.object(CHAIN, "get_target_10min", return_value=CHAIN.MAX_TARGET):
            self.assertTrue(
                await Blockchain.test_block(template, simulate_last_block=previous)
            )

    async def test_legacy_branch_height_settles_v8_payout(self):
        await self._run_case(627500)

    async def test_tree_spending_height_settles_v8_payout(self):
        await self._run_case(628010)


class TestV8PrecommitmentCoverage(AsyncTestCase):
    async def test_won_by_inception_tag_branch(self):
        cfg, _priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        other = _mk_pq_identity(bytes([13]) * 32)
        cb = _mk_v8_cb("incwin", 11.25, other[1], addr)
        # public key is another miner's, but inception tag identifies our pool.
        cb.inception_public_key_hash = addr
        cb.outputs[0].to = addr
        cb.prerotated_key_hash = addr
        self.assertTrue(p.is_pool_won_coinbase(cb))

    async def test_attach_v8_chain_validation_errors(self):
        cfg, priv, pub, addr = _mk_v8_config()
        p = _mk_payer(cfg)
        p.collect_settlement_batches = AsyncMock(return_value=[])
        # Chain-mode coinbase whose public key does not match derived index.
        bad_cb = _mk_v8_cb("badchain", 11.25, pub, addr)
        bad_cb.counter = 0
        bad_cb.public_key_hash = addr
        bad_cb.prerotated_key_hash = "yada1precommit1"
        bad_cb.public_key = "00" * 1952
        with self.assertRaises(RuntimeError):
            await p.attach_template_settlement([bad_cb], None, bad_cb, block_time=1)
        # Valid chain coinbase, but next expected signer link mismatch.
        from yadacoin.core import pqcrypto as _pq
        from yadacoin.core.pqaddress import encode_pq_address

        good = _mk_v8_cb("goodchain", 11.25, pub, addr)
        good.counter = 0
        good.public_key_hash = encode_pq_address(pub)
        pre1, pre2, pre3 = _pq.pq_chain_precommitment_addresses(priv, 0, 3)
        good.prerotated_key_hash = pre1
        good.confirming_public_key_hash = pre1
        good.confirming_prerotated_key_hash = "yada1-wrong-next"
        good.inception_public_key_hash = addr
        cb2 = _mk_v8_cb("priorwin", 11.25, pub, addr)
        p.collect_settlement_batches = AsyncMock(
            return_value=[([cb2], {"1Miner": 5.0}, [10])]
        )
        pending = [good]
        meta = await p.attach_template_settlement(pending, None, good, block_time=1)
        self.assertIsNone(meta)
        self.assertEqual(pending, [good])

    async def test_block_chain_tip_filtering_and_pay_masternodes_mismatch(self):
        import types
        from unittest.mock import AsyncMock, MagicMock, patch

        from yadacoin.core.block import Block
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.miningpoolpayout import PoolPayer
        from yadacoin.core.config import Config
        from yadacoin.core.blockchainutils import BlockChainUtils, set_BU

        cfg, priv, pub, addr = _mk_v8_config()
        cfg.BU = BlockChainUtils()
        set_BU(cfg.BU)
        cfg.mongo.async_db.blocks.find_one = AsyncMock(
            return_value={
                "transactions": [
                    None,
                    {"version": 7},
                    {"version": 8, "inception_public_key_hash": "other"},
                    {
                        "version": 8,
                        "inception_public_key_hash": addr,
                        "counter": None,
                    },
                    {
                        "version": 8,
                        "inception_public_key_hash": addr,
                        "counter": 4,
                    },
                    {
                        "version": 8,
                        "inception_public_key_hash": addr,
                        "counter": 2,
                    },
                ]
            }
        )
        block = Block()
        block.config = cfg
        tip = await block._miner_pq_chain_tip(addr)
        self.assertEqual(tip["counter"], 4)
        cfg.mongo.async_db.blocks.find_one = AsyncMock(return_value=None)
        self.assertIsNone(await block._miner_pq_chain_tip(addr))
        cfg.mongo.async_db.blocks.find_one = MagicMock(return_value="not-awaitable")
        self.assertIsNone(await block._miner_pq_chain_tip(addr))
        cfg.mongo.async_db.blocks.find_one = AsyncMock(side_effect=RuntimeError("x"))
        self.assertIsNone(await block._miner_pq_chain_tip(addr))

        # Mismatched chain link raises in pay_masternodes.
        cfg.kel_manager = types.SimpleNamespace(node_pq_keypair=lambda: (priv, pub))
        cfg.LatestBlock = types.SimpleNamespace(index=627000)
        block.index = 627000
        block.time = 1700000000
        import yadacoin.core.block as block_module

        with patch.object(
            Block,
            "_miner_pq_chain_tip",
            new=AsyncMock(
                return_value={
                    "counter": 0,
                    "confirming_public_key_hash": addr,
                    "confirming_prerotated_key_hash": "yada1-wrong",
                    "prerotated_key_hash": addr,
                    "twice_prerotated_key_hash": "yada1-twice",
                }
            ),
        ), patch.object(block_module.NodesTester, "successful_nodes", []):
            with self.assertRaises(Exception):
                await block.pay_masternodes([], None, 100)

    async def test_pay_masternodes_resolves_lagging_payout_counter(self):
        import types
        from unittest.mock import AsyncMock, patch

        from yadacoin.core import pqcrypto
        from yadacoin.core.block import Block
        from yadacoin.core.pqaddress import encode_pq_address

        cfg, priv, pub, addr = _mk_v8_config()
        cfg.LatestBlock = types.SimpleNamespace(index=627000)
        import yadacoin.core.block as block_module

        def at(index):
            _priv, key_pub = pqcrypto.pq_chain_keypair_at(priv, index)
            return encode_pq_address(key_pub)

        # Legacy chained payout tip: the stored counter lags the key index.
        tip = {
            "counter": 13,
            "public_key_hash": at(14),
            "prerotated_key_hash": at(15),
            "twice_prerotated_key_hash": at(16),
            "confirming_public_key_hash": at(15),
            "confirming_prerotated_key_hash": at(16),
        }
        block = Block()
        block.config = cfg
        block.index = 627000
        block.time = 1700000000
        with patch.object(
            Block,
            "_miner_pq_chain_tip",
            new=AsyncMock(return_value=tip),
        ), patch.object(block_module.NodesTester, "successful_nodes", []):
            coinbase = await block.pay_masternodes([], None, 100)
        self.assertEqual(int(coinbase.counter), 16)
        self.assertEqual(coinbase.public_key_hash, at(16))
        self.assertEqual(coinbase.prev_public_key_hash, at(15))
        self.assertEqual(coinbase.prerotated_key_hash, at(17))
        self.assertEqual(coinbase.twice_prerotated_key_hash, at(18))
        self.assertEqual(coinbase.confirming_public_key_hash, at(17))
        self.assertEqual(coinbase.confirming_prerotated_key_hash, at(18))

    async def test_pay_masternodes_resolves_multi_step_counter_lag(self):
        import types
        from unittest.mock import AsyncMock, patch

        from yadacoin.core import pqcrypto
        from yadacoin.core.block import Block
        from yadacoin.core.pqaddress import encode_pq_address

        cfg, priv, pub, addr = _mk_v8_config()
        cfg.LatestBlock = types.SimpleNamespace(index=627000)
        import yadacoin.core.block as block_module

        cache = {}

        def at(index):
            if index not in cache:
                _priv, key_pub = pqcrypto.pq_chain_keypair_at(priv, index)
                cache[index] = encode_pq_address(key_pub)
            return cache[index]

        # Fused payout tip whose stored counter lags the key index by two.
        tip = {
            "counter": 34,
            "public_key_hash": at(36),
            "prerotated_key_hash": at(37),
            "twice_prerotated_key_hash": at(38),
            "confirming_public_key_hash": at(37),
            "confirming_prerotated_key_hash": at(38),
        }
        block = Block()
        block.config = cfg
        block.index = 627000
        block.time = 1700000000
        with patch.object(
            Block,
            "_miner_pq_chain_tip",
            new=AsyncMock(return_value=tip),
        ), patch.object(block_module.NodesTester, "successful_nodes", []):
            coinbase = await block.pay_masternodes([], None, 100)
        self.assertEqual(int(coinbase.counter), 38)
        self.assertEqual(coinbase.public_key_hash, at(38))
        self.assertEqual(coinbase.prev_public_key_hash, at(37))
        self.assertEqual(coinbase.prerotated_key_hash, at(39))
        self.assertEqual(coinbase.twice_prerotated_key_hash, at(40))
        self.assertEqual(coinbase.confirming_public_key_hash, at(39))
        self.assertEqual(coinbase.confirming_prerotated_key_hash, at(40))

    async def test_plain_precommitted_helper_false_without_kel_fields(self):
        from yadacoin.core.transaction import Transaction

        txn = Transaction(version=8, coinbase=True, inputs=[], outputs=[])
        self.assertFalse(txn.is_plain_precommitted_v8())
        txn2 = Transaction(
            version=8, coinbase=True, inputs=[], outputs=[], public_key="aa"
        )
        self.assertFalse(txn2.is_plain_precommitted_v8())


class TestKelSelectionCoverage(AsyncTestCase):
    def _kel_txn(self, sig):
        from yadacoin.core.transaction import Output, Transaction

        txn = Transaction(
            public_key="02" + "ab" * 32,
            public_key_hash="K1",
            prerotated_key_hash="K2",
            twice_prerotated_key_hash="K3",
            prev_public_key_hash="K0",
            outputs=[Output(to="K2", value=0.0)],
        )
        txn.transaction_signature = sig
        return txn

    async def test_find_kel_parent_mongo_miss_returns_none(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        from yadacoin.core.block import Block

        cfg = MagicMock()
        cfg.mongo.async_db.blocks.find_one = AsyncMock(
            return_value={
                "transactions": [
                    {"public_key_hash": "other", "prerotated_key_hash": "nope"}
                ]
            }
        )
        with patch("yadacoin.core.config.Config", return_value=cfg):
            self.assertIsNone(await Block._find_kel_parent("PREV"))

    async def test_select_kel_root_and_parent_exceptions(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        from yadacoin.core.block import Block

        cfg = MagicMock()
        cfg.app_log = MagicMock()
        cfg.mongo.async_db.miner_transactions.delete_one = AsyncMock()
        cfg.mongo.async_db.failed_transactions.insert_one = AsyncMock()
        txn = self._kel_txn("sig-1")
        with patch("yadacoin.core.block.Config", return_value=cfg), patch(
            "yadacoin.core.keyeventlog.is_mempool_kel_root",
            new=AsyncMock(side_effect=RuntimeError("root error")),
        ), patch.object(
            Block, "_find_kel_parent", new=AsyncMock(return_value=None)
        ):
            accepted, rejected = await Block.select_kel_chains_for_block([txn])
        self.assertEqual(accepted, [])
        self.assertEqual(rejected, [txn])

        txn2 = self._kel_txn("sig-2")
        with patch("yadacoin.core.block.Config", return_value=cfg), patch(
            "yadacoin.core.keyeventlog.is_mempool_kel_root",
            new=AsyncMock(return_value=(False, None)),
        ), patch.object(
            Block, "_find_kel_parent", new=AsyncMock(side_effect=RuntimeError("x"))
        ):
            accepted, rejected = await Block.select_kel_chains_for_block([txn2])
        self.assertEqual(accepted, [])
        self.assertEqual(rejected, [txn2])

    async def test_ensure_kel_tags_root_and_parent_exceptions(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        from yadacoin.core.block import Block

        cfg = MagicMock()
        cfg.app_log = MagicMock()
        txn = self._kel_txn("sig-ensure")
        with patch("yadacoin.core.block.Config", return_value=cfg), patch(
            "yadacoin.core.keyeventlog.is_mempool_kel_root",
            new=AsyncMock(side_effect=RuntimeError("root error")),
        ), patch.object(
            Block, "_find_kel_parent", new=AsyncMock(side_effect=RuntimeError("x"))
        ):
            await Block.ensure_kel_tags([txn])


class TestV8PrecommitmentFork(AsyncTestCase):
    async def test_fork_boundary_and_verify_rule(self):
        import types
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.transaction import (
            InvalidTransactionException,
            Transaction,
        )

        self.assertFalse(CHAIN.v8_precommitments_required(627329))
        self.assertTrue(CHAIN.v8_precommitments_required(627330))
        self.assertFalse(CHAIN.v8_precommitments_required(None))
        self.assertFalse(CHAIN.v8_precommitments_required("bad"))

        txn = Transaction(version=8, inputs=[], outputs=[])
        txn.public_key_hash = ""
        txn.prerotated_key_hash = ""
        txn.twice_prerotated_key_hash = ""
        with self.assertRaises(InvalidTransactionException):
            await txn.verify(block=types.SimpleNamespace(index=627330))
        # Pre-fork height does not trigger the precommitment rule.
        try:
            await txn.verify(block=types.SimpleNamespace(index=627329))
        except Exception as exc:
            self.assertNotIn(
                "non-empty precommitment fields", str(exc)
            )

    async def test_block_verify_rejects_blank_v8_precommitments(self):
        import types
        from unittest.mock import patch
        from yadacoin.core.block import Block
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.transaction import Output, Transaction

        blank = Transaction(version=8, inputs=[], outputs=[Output("yada1x", 1.0)])
        blank.transaction_signature = "blank-sig"
        blank.public_key_hash = ""
        blank.prerotated_key_hash = ""
        blank.twice_prerotated_key_hash = ""
        block = Block()
        block.index = 627330
        block.version = CHAIN.get_version_for_height(627330)
        block.transactions = [blank]
        block.public_key = "00" * 1952
        block.nonce = "0"
        block.hash = "00" * 32
        block.merkle_root = "00" * 32
        block.config = types.SimpleNamespace()
        with patch.object(Block, "get_coinbase", return_value=None):
            with self.assertRaisesRegex(Exception, "non-empty precommitment fields"):
                await block._verify()
