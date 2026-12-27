import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bitcoin.wallet import P2PKHBitcoinAddress
from coincurve import PrivateKey

from yadacoin.core import keyeventlog as kel
from yadacoin.core.block import (
    Block,
    _branch_commit_pair,
    _tree_value_totals,
)
from yadacoin.core.blockchain import Blockchain
from yadacoin.core.blockchainutils import BlockChainUtils
from yadacoin.core.branchannouncement import BranchAnnouncement
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.keyeventlog import KeyEvent, KeyEventFlag, KeyEventLog
from yadacoin.core.pqkeychain import pq_kel_key
from yadacoin.core.pqv8 import build_pq_multi_rotation_txn
from yadacoin.core.revocationannouncement import RevocationAnnouncement
from yadacoin.core.transaction import (
    Input,
    InvalidTransactionException,
    NotEnoughMoneyException,
    Output,
    Transaction,
    _cache_identity_view,
    _verify_tree_value_conservation,
)
from yadacoin.core.transactionutils import TU
from tests.unittests.test_setup import AsyncTestCase


def _secp(label):
    private_key = hashlib.sha256(label.encode()).digest()
    public_key = PrivateKey(private_key).public_key.format(compressed=True).hex()
    address = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(public_key)))
    return private_key.hex(), public_key, address


def _branch(commit, commit_next):
    return BranchAnnouncement(
        prerotated_key_hash=commit,
        twice_prerotated_key_hash=commit_next,
        type="device",
    )


class _FakeCursor:
    def __init__(self, docs):
        self.docs = docs

    def __aiter__(self):
        async def gen():
            for doc in self.docs:
                yield doc

        return gen()

    async def to_list(self, length=None):
        return list(self.docs)


class TestIdentityTreeCoverageEdges(AsyncTestCase):
    async def test_helper_edge_branches(self):
        _, _, addr = _secp("edge")
        previous = SimpleNamespace(
            relationship=_branch("B0", "B1"), public_key_hash=""
        )
        current = SimpleNamespace(
            prev_public_key_hash="", public_key_hash="B0", prerotated_key_hash="B1"
        )
        self.assertFalse(kel.is_branch_link(previous, current))
        self.assertIsNone(
            kel._kel_entry_for_pkh(
                SimpleNamespace(rotations=[], public_key_hash="other"), "missing"
            )
        )

        with patch.object(kel, "Config", side_effect=RuntimeError("no config")):
            self.assertFalse(kel.branch_root_fork_active())
        self.assertFalse(kel.branch_root_fork_active("not-an-int"))

        self.assertFalse(
            await kel.announcement_is_revoked(
                SimpleNamespace(transaction_signature=""), "r", None
            )
        )
        self.assertFalse(
            await kel.address_is_owned_by_identity("", "root", None)
        )
        self.assertFalse(
            await kel.address_is_owned_by_identity("addr", "", None)
        )
        self.assertIsNone(
            await kel.identity_root_of_txn(
                SimpleNamespace(are_kel_fields_populated=lambda: False, public_key="zz"),
                None,
            )
        )

    async def test_resolve_identity_edge_paths(self):
        _, pub, addr = _secp("resolve-edge")
        self.assertIsNone(
            await kel.resolve_kel_identity(
                SimpleNamespace(
                    public_key_hash="", public_key="", prev_public_key_hash=""
                ),
                view=kel.IdentityChainView(),
            )
        )
        info = await kel.resolve_kel_identity(
            SimpleNamespace(
                public_key_hash="root",
                public_key="",
                prev_public_key_hash="",
                transaction_signature="sig-root",
            ),
            view=kel.IdentityChainView(),
        )
        self.assertEqual(info["root"], "root")
        self.assertIsNone(
            await kel.resolve_kel_identity(
                SimpleNamespace(
                    public_key_hash="wrong",
                    public_key=pub,
                    prev_public_key_hash="",
                    transaction_signature="sig-wrong",
                ),
                view=kel.IdentityChainView(),
            )
        )
        self.assertIsNone(
            await kel.resolve_kel_identity(
                SimpleNamespace(
                    public_key_hash="x",
                    public_key="zz",
                    prev_public_key_hash="",
                    transaction_signature="sig-invalid",
                ),
                view=kel.IdentityChainView(),
            )
        )
        cycle = SimpleNamespace(
            public_key_hash=addr,
            public_key=pub,
            prerotated_key_hash=addr,
            twice_prerotated_key_hash=addr,
            prev_public_key_hash=addr,
            transaction_signature="cycle",
        )
        self.assertIsNone(
            await kel.resolve_kel_identity(
                cycle, view=kel.IdentityChainView(batch_txns=[cycle])
            )
        )
        missing = SimpleNamespace(
            public_key_hash=addr,
            public_key=pub,
            prev_public_key_hash="missing-parent",
            transaction_signature="sig-missing",
        )
        self.assertIsNone(
            await kel.resolve_kel_identity(missing, view=kel.IdentityChainView())
        )

        class _BadFieldsView:
            async def find_by_pkh(self, pkh):
                return SimpleNamespace(
                    rotations=[], public_key_hash="not-prev", public_key=""
                )

        self.assertIsNone(
            await kel.resolve_kel_identity(missing, view=_BadFieldsView())
        )

        _, parent_pub, parent_addr = _secp("resolve-parent")
        parent = SimpleNamespace(
            public_key_hash=parent_addr,
            public_key=parent_pub,
            prerotated_key_hash="unrelated",
            twice_prerotated_key_hash="unrelated2",
            prev_public_key_hash="",
            transaction_signature="parent-sig",
        )
        child = SimpleNamespace(
            public_key_hash=addr,
            public_key=pub,
            prerotated_key_hash="child-pre",
            twice_prerotated_key_hash="child-twice",
            prev_public_key_hash=parent_addr,
            transaction_signature="child-sig",
        )
        self.assertIsNone(
            await kel.resolve_kel_identity(
                child, view=kel.IdentityChainView(batch_txns=[parent])
            )
        )
        parent.pre = addr
        parent.twice = child.prerotated_key_hash
        parent.prerotated_key_hash = addr
        parent.twice_prerotated_key_hash = child.prerotated_key_hash
        with patch.object(kel, "MAX_IDENTITY_WALK", 0):
            self.assertIsNone(
                await kel.resolve_kel_identity(
                    child, view=kel.IdentityChainView(batch_txns=[parent])
                )
            )
        self.assertIsNone(
            await kel.resolve_authorized_identity(
                child, view=kel.IdentityChainView()
            )
        )

    async def test_identity_view_init_query_and_cache_edges(self):
        _, _, addr = _secp("view")
        view = kel.IdentityChainView(
            batch_txns=[{"id": "dict-batch", "public_key_hash": "p"}],
            extra_blocks=[
                SimpleNamespace(transactions=[]),
                SimpleNamespace(index=None, transactions=[]),
            ],
        )
        self.assertEqual(len(view.batch_txns), 1)
        self.assertIsNone(view._batch(lambda t: 1 / 0))
        self.assertIsNone(
            kel.IdentityChainView(
                extra_blocks=[
                    SimpleNamespace(index=1, transactions=[object()])
                ]
            )._extra(lambda t: 1 / 0)
        )
        marker = SimpleNamespace(tag="found")
        self.assertIs(
            kel.IdentityChainView(
                extra_blocks=[
                    SimpleNamespace(index=1, transactions=[marker])
                ]
            )._extra(lambda t: t.tag == "found"),
            marker,
        )
        self.assertIsNone(await view.find_by_field("public_key_hash", ""))
        self.assertIsNone(await view.find_by_branch_commit(""))
        view._cache[("branch_commit", "cached")] = "cached-value"
        self.assertEqual(await view.find_by_branch_commit("cached"), "cached-value")
        self.assertEqual(await view.revocations_for(""), [])

        revocation = Transaction(
            transaction_signature="rev-doc",
            public_key="",
            relationship=RevocationAnnouncement(
                grant_transaction_id="grant-1", issued_at=1, reason="other"
            ),
            outputs=[],
        )
        rev_view = kel.IdentityChainView(
            batch_txns=[revocation],
            extra_blocks=[
                SimpleNamespace(index=1, transactions=[revocation])
            ],
        )
        self.assertIn(
            revocation,
            await rev_view.revocations_for("grant-1"),
        )

        announce = Transaction(
            transaction_signature="ann-doc",
            public_key="",
            relationship=_branch("commit-pk", "commit-next"),
            outputs=[],
        )
        cfg = MagicMock()
        cfg.mongo.async_db.blocks.find = MagicMock(return_value=_FakeCursor([]))
        cfg.mongo.async_db.miner_transactions.find = MagicMock(
            return_value=_FakeCursor([announce.to_dict()])
        )
        with patch.object(kel, "Config", return_value=cfg):
            mempool_view = kel.IdentityChainView(use_mempool=True)
            found = await mempool_view.find_by_branch_commit("commit-pk")
            self.assertEqual(found.transaction_signature, "ann-doc")

        cfg.mongo.async_db.miner_transactions.find = MagicMock(
            return_value=_FakeCursor([revocation.to_dict()])
        )
        with patch.object(kel, "Config", return_value=cfg):
            mempool_rev = kel.IdentityChainView(use_mempool=True)
            revoked = await mempool_rev.revocations_for("grant-1")
            self.assertEqual([t.transaction_signature for t in revoked], ["rev-doc"])

    async def test_mempool_kel_root_branch_gates_and_duplicate(self):
        _, pub, child_addr = _secp("branch-child")
        parent = SimpleNamespace(
            relationship=_branch(child_addr, "branch-pre"),
            public_key_hash="main-announce",
        )
        child = SimpleNamespace(
            public_key_hash=child_addr,
            public_key=pub,
            prerotated_key_hash="branch-pre",
            prev_public_key_hash="main-announce",
            transaction_signature="branch-child-sig",
        )
        fake_parent = MagicMock()
        fake_parent.get_onchain_parent = AsyncMock(
            return_value={"key_event": SimpleNamespace(txn=parent)}
        )
        with patch.object(
            kel, "classify_key_event_flag", return_value=KeyEventFlag.UNCONFIRMED
        ), patch.object(kel, "KeyEvent", return_value=fake_parent):
            self.assertEqual(
                await kel.is_mempool_kel_root(
                    child, block_index=CHAIN.KEL_TREE_SPENDING_FORK - 1
                ),
                (False, None),
            )
            fake_view = MagicMock()
            fake_view.find_by_pkh = AsyncMock(
                return_value=SimpleNamespace(transaction_signature="other")
            )
            with patch.object(kel, "IdentityChainView", return_value=fake_view):
                self.assertEqual(
                    await kel.is_mempool_kel_root(
                        child, block_index=CHAIN.KEL_TREE_SPENDING_FORK
                    ),
                    (False, None),
                )

    def test_walk_unique_confirming_extension_classify_exception(self):
        base = SimpleNamespace(public_key_hash="P")
        kid = SimpleNamespace(
            prev_public_key_hash="P",
            transaction_signature="kid",
            are_kel_fields_populated=lambda: True,
        )
        with patch.object(
            kel,
            "classify_key_event_flag",
            side_effect=[KeyEventFlag.INCEPTION, RuntimeError("bad")],
        ):
            self.assertIsNone(kel.walk_unique_confirming_extension(base, [kid]))

        branch_base = SimpleNamespace(
            public_key_hash="P", relationship=_branch("child", "pre")
        )
        branch_kid = SimpleNamespace(
            prev_public_key_hash="P",
            public_key_hash="child",
            prerotated_key_hash="pre",
            transaction_signature="branch-kid",
            are_kel_fields_populated=lambda: True,
        )
        with patch.object(
            kel,
            "classify_key_event_flag",
            side_effect=[
                KeyEventFlag.INCEPTION,
                KeyEventFlag.CONFIRMING,
            ],
        ):
            self.assertIsNone(
                kel.walk_unique_confirming_extension(branch_base, [branch_kid])
            )

    def test_branch_base_confirming_bypass(self):
        log = object.__new__(KeyEventLog)
        parent = SimpleNamespace(
            public_key_hash="P", relationship=_branch("child", "pre")
        )
        child = SimpleNamespace(
            prev_public_key_hash="P",
            public_key_hash="child",
            prerotated_key_hash="pre",
        )
        log.base_key_event = SimpleNamespace(txn=parent)
        log.confirming_key_event = SimpleNamespace(txn=child)
        KeyEventLog.verify_base_and_confirming(log)

    def test_txn_is_kel_child_branch_skip(self):
        _, _, child_addr = _secp("child-skip")
        parent = SimpleNamespace(
            relationship=_branch(child_addr, "pre"),
            public_key_hash="M",
        )
        child = SimpleNamespace(
            prev_public_key_hash="M",
            public_key_hash=child_addr,
            prerotated_key_hash="pre",
        )
        key_event = object.__new__(KeyEvent)
        key_event.txn = parent
        self.assertFalse(key_event._txn_is_kel_child(child))

    async def test_branch_tree_and_spending_helper_edges(self):
        cfg = MagicMock()
        cfg.mongo.async_db.key_event_log.find = MagicMock(
            side_effect=RuntimeError("load failed")
        )
        with patch.object(kel, "Config", return_value=cfg):
            self.assertEqual(await KeyEventLog.get_branch_tree_docs("inc"), [])

        with patch.object(
            KeyEventLog,
            "get_branch_tree_docs",
            new=AsyncMock(return_value=[]),
        ):
            self.assertFalse(await KeyEventLog.is_identity_tree_tip("a", "inc"))

        entry = SimpleNamespace(
            inception_public_key_hash=None,
            public_key_hash="root",
        )
        with patch.object(
            KeyEventLog, "get_log", new=AsyncMock(return_value=[entry])
        ), patch.object(
            KeyEventLog, "addresses_from_log", return_value=set()
        ), patch.object(
            KeyEventLog,
            "get_branch_tree_docs",
            new=AsyncMock(return_value=[]),
        ), patch.object(
            KeyEventLog,
            "branch_tree_addresses_from_docs",
            return_value={"branch-addr"},
        ):
            self.assertIn(
                "branch-addr",
                await KeyEventLog.get_kel_addresses(
                    address="root", onchain_only=False
                ),
            )
        with patch.object(
            KeyEventLog, "get_log", new=AsyncMock(return_value=[entry])
        ), patch.object(
            KeyEventLog, "addresses_from_log", return_value=set()
        ), patch.object(
            KeyEventLog,
            "get_branch_tree_docs",
            new=AsyncMock(side_effect=RuntimeError("tree failed")),
        ):
            self.assertEqual(
                await KeyEventLog.get_kel_addresses(
                    address="root", onchain_only=False
                ),
                frozenset({"root"}),
            )

        _, pub, addr = _secp("spend-edge")
        non_kel = SimpleNamespace(
            public_key=pub, are_kel_fields_populated=lambda: False
        )
        self.assertEqual(
            await KeyEventLog.spending_addresses(non_kel), frozenset({addr})
        )
        unrevealed = SimpleNamespace(
            public_key=pub,
            public_key_hash="wrong",
            prev_public_key_hash="",
            rotations=[],
            are_kel_fields_populated=lambda: True,
        )
        with self.assertRaisesRegex(Exception, "revealed signer"):
            await KeyEventLog.spending_addresses(unrevealed)
        duplicate = SimpleNamespace(
            public_key=pub,
            public_key_hash=addr,
            prev_public_key_hash="",
            rotations=[
                SimpleNamespace(public_key_hash=addr, public_key=pub),
                SimpleNamespace(public_key_hash=addr, public_key=pub),
            ],
            are_kel_fields_populated=lambda: True,
        )
        with self.assertRaisesRegex(Exception, "Repeated signer"):
            await KeyEventLog.spending_addresses(duplicate)

        _, parent_pub, parent_addr = _secp("spend-parent")
        parent = Transaction(
            transaction_signature="parent-spend-doc",
            public_key=parent_pub,
            public_key_hash=parent_addr,
            prerotated_key_hash=addr,
            twice_prerotated_key_hash="child-pre",
            prev_public_key_hash="",
            outputs=[],
        )
        linked = SimpleNamespace(
            public_key=pub,
            public_key_hash=addr,
            prerotated_key_hash="child-pre",
            prev_public_key_hash=parent_addr,
            rotations=[],
            are_kel_fields_populated=lambda: True,
        )
        cfg = MagicMock()
        cfg.mongo.async_db.blocks.find_one = AsyncMock(
            return_value={"transactions": [parent.to_dict()]}
        )
        with patch.object(kel, "Config", return_value=cfg):
            result = await KeyEventLog.spending_addresses(linked)
        self.assertEqual(result, frozenset({addr, parent_addr}))

        cfg.mongo.async_db.blocks.find_one = AsyncMock(
            return_value={"transactions": [parent.to_dict()]}
        )
        with patch.object(kel, "Config", return_value=cfg), patch.object(
            kel, "is_recovers_inception", return_value=True
        ):
            with self.assertRaisesRegex(Exception, "Unlinked recovery"):
                await KeyEventLog.spending_addresses(
                    SimpleNamespace(
                        public_key=pub,
                        public_key_hash=addr,
                        prerotated_key_hash="child-pre",
                        prev_public_key_hash="some-prev",
                        rotations=[],
                        are_kel_fields_populated=lambda: True,
                    )
                )

    async def test_block_helpers_save_and_duplicate_guard(self):
        commit = _branch("B0", "B1")
        self.assertEqual(_branch_commit_pair(commit), ("B0", "B1"))
        self.assertEqual(
            _branch_commit_pair(
                {"branch": {"prerotated_key_hash": "B0", "twice_prerotated_key_hash": "B1"}}
            ),
            ("B0", "B1"),
        )
        self.assertEqual(_branch_commit_pair(None), (None, None))

        coinbase = SimpleNamespace(
            coinbase=True,
            fee=0.0,
            masternode_fee=0.0,
            outputs=[Output("a", 1.0)],
        )
        self.assertEqual(_tree_value_totals(coinbase), (100000000, 0))
        with self.assertRaisesRegex(InvalidTransactionException, "Coinbase cannot"):
            _tree_value_totals(
                SimpleNamespace(
                    coinbase=True, fee=0.1, masternode_fee=0.0, outputs=[]
                )
            )
        with self.assertRaisesRegex(InvalidTransactionException, "Unfunded"):
            _tree_value_totals(
                SimpleNamespace(
                    coinbase=False,
                    fee=0.0,
                    masternode_fee=0.0,
                    inputs=[],
                    outputs=[Output("a", 1.0)],
                )
            )
        self.assertEqual(
            _tree_value_totals(
                SimpleNamespace(
                    coinbase=False,
                    fee=0.1,
                    masternode_fee=0.2,
                    inputs=[SimpleNamespace(id="p")],
                    outputs=[],
                )
            ),
            (0, 30000000),
        )

        txn_a = SimpleNamespace(
            inputs=[SimpleNamespace(id="shared")],
            public_key="a",
            _identity_root="alice",
        )
        txn_b = SimpleNamespace(
            inputs=[SimpleNamespace(id="shared")],
            public_key="b",
            _identity_root="bob",
        )
        used = {}
        await Block.record_input_spends(txn_a, used)
        await Block.record_input_spends(txn_b, used)
        self.assertEqual(used["shared"], [txn_a, txn_b])
        same_a = SimpleNamespace(
            inputs=[SimpleNamespace(id="same")],
            public_key="a",
            _identity_root="same-root",
        )
        same_b = SimpleNamespace(
            inputs=[SimpleNamespace(id="same")],
            public_key="b",
            _identity_root="same-root",
        )
        with self.assertRaisesRegex(InvalidTransactionException, "double spend in block"):
            await Block.record_input_spends(same_b, {"same": [same_a]})

        block = object.__new__(Block)
        block.index = CHAIN.KEL_TREE_SPENDING_FORK
        block.prev_hash = "prev"
        block.config = SimpleNamespace(
            mongo=SimpleNamespace(
                async_db=SimpleNamespace(
                    blocks=SimpleNamespace(
                        find_one=AsyncMock(return_value={"hash": "prev"}),
                        replace_one=AsyncMock(),
                    )
                )
            )
        )
        with patch.object(
            Blockchain, "test_block", new=AsyncMock(return_value=False)
        ):
            with self.assertRaises(InvalidTransactionException):
                await block.save()
        with patch.object(
            Blockchain, "test_block", new=AsyncMock(return_value=True)
        ), patch.object(
            Block, "to_dict", return_value={"index": block.index}
        ):
            await block.save()
        block.config.mongo.async_db.blocks.replace_one.assert_awaited_once()

        b = SimpleNamespace(
            index=CHAIN.KEL_TREE_SPENDING_FORK,
            time=1,
            target=CHAIN.MAX_TARGET,
            special_min=False,
            transactions=[
                SimpleNamespace(transaction_signature="dup"),
                SimpleNamespace(transaction_signature="dup"),
            ],
            verify=AsyncMock(),
        )
        last = SimpleNamespace(index=b.index - 1, time=0)
        cfg = Config()
        cfg.app_log = MagicMock()
        with patch.object(
            Block, "ensure_kel_tags", new=AsyncMock(return_value=None)
        ), patch.object(
            CHAIN, "get_target_10min", new=AsyncMock(return_value=CHAIN.MAX_TARGET)
        ), patch.object(
            CHAIN, "special_target", return_value=CHAIN.MAX_TARGET
        ):
            result = await Blockchain.test_block(b, simulate_last_block=last)
        self.assertFalse(result)

    async def test_pq_v8_builder_input_error_paths(self):
        _tip_priv, _tip_pub, tip_addr = pq_kel_key("kel-seed", "pin", 10)
        tip = SimpleNamespace(
            public_key_hash=tip_addr,
            counter=5,
            inception_public_key_hash=tip_addr,
        )
        with self.assertRaises(InvalidTransactionException):
            await build_pq_multi_rotation_txn(
                tip=tip,
                seed_material="kel-seed",
                second_factor="pin",
                outputs=[],
                inputs=[Input("a"), Input("a")],
            )
        input_txn = SimpleNamespace(
            outputs=[SimpleNamespace(value=1.0, to="other")]
        )
        with self.assertRaises(NotEnoughMoneyException):
            await build_pq_multi_rotation_txn(
                tip=tip,
                seed_material="kel-seed",
                second_factor="pin",
                outputs=[],
                inputs=[Input("b", input_txn=input_txn)],
            )
        owned_input = SimpleNamespace(
            outputs=[SimpleNamespace(value=1.0, to=tip_addr)]
        )
        with self.assertRaises(NotEnoughMoneyException):
            await build_pq_multi_rotation_txn(
                tip=tip,
                seed_material="kel-seed",
                second_factor="pin",
                outputs=[{"to": "recipient", "value": 2.0}],
                inputs=[Input("c", input_txn=owned_input)],
            )

    async def test_miningpool_purge_mempool_paths(self):
        from tests.unittests.core.test_miningpool import (
            _AsyncIterCursor,
            _mk_pool,
        )

        pool = _mk_pool()
        db = pool.config.mongo.async_db
        db.miner_transactions.find = MagicMock(return_value=_AsyncIterCursor([]))
        await pool.purge_onchain_mempool_txs()
        db.miner_transactions.find = MagicMock(
            return_value=_AsyncIterCursor([{"id": "a"}, {"id": "b"}])
        )
        db.blocks.distinct = AsyncMock(return_value=[])
        await pool.purge_onchain_mempool_txs()
        db.blocks.distinct.assert_awaited_once()
        db.blocks.distinct = AsyncMock(return_value=["a"])
        db.miner_transactions.delete_many = AsyncMock()
        await pool.purge_onchain_mempool_txs()
        db.miner_transactions.delete_many.assert_awaited_once_with(
            {"id": {"$in": ["a"]}}
        )

    async def test_transaction_wallet_tree_paths(self):
        _, public_key, address = _secp("wallet-tree")
        config = Config()
        config.app_log = MagicMock()
        config.LatestBlock = SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_TREE_SPENDING_FORK)
        )

        async def source():
            yield {"id": "missing-parent"}

        config.BU = SimpleNamespace(
            get_wallet_unspent_transactions_for_spending=lambda a, inc_mempool=True: source(),
            get_transaction_by_id=AsyncMock(return_value=None),
        )
        txn = Transaction(version=7, public_key=public_key, outputs=[])
        txn.config = config
        with self.assertRaises(NotEnoughMoneyException):
            await txn.generate_inputs(0, address, [], 1.0)

        input_txn = SimpleNamespace(
            outputs=[
                SimpleNamespace(to="owned", value=5.0),
                SimpleNamespace(to=address, value=2.0),
            ]
        )
        inputs = []
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.spending_addresses",
            new=AsyncMock(return_value={"owned"}),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_kel_addresses",
            new=AsyncMock(return_value={address}),
        ):
            total = await txn.sum_inputs(
                Input("parent-1"), input_txn, address, 0, inputs, 7.0
            )
        self.assertEqual(total, 7.0)
        self.assertEqual(len(inputs), 1)

        duplicate = Transaction(
            public_key="", transaction_signature="dup", inputs=[Input("x"), Input("x")]
        )
        with self.assertRaisesRegex(InvalidTransactionException, "Duplicate input"):
            await duplicate.verify()
        invalid_input = Transaction(
            public_key="", transaction_signature="inv", inputs=[Input("")]
        )
        with self.assertRaisesRegex(InvalidTransactionException, "Invalid input id"):
            await invalid_input.verify()
        self_ref = Transaction(
            public_key="", transaction_signature="self", inputs=[Input("self")]
        )
        with self.assertRaisesRegex(InvalidTransactionException, "references itself"):
            await self_ref.verify()

        class _NoCache(object):
            __slots__ = ()

        _cache_identity_view(_NoCache(), "key", "view")
        cached = SimpleNamespace()
        _cache_identity_view(cached, "key", "view")
        self.assertEqual(cached._identity_views["key"], "view")

        self.assertTrue(
            Transaction._kel_in_sibling_txns(
                [
                    SimpleNamespace(
                        transaction_signature="other",
                        prerotated_key_hash="",
                        twice_prerotated_key_hash="",
                        relationship=_branch("addr", "next"),
                    )
                ],
                "addr",
                "cur",
            )
        )

        fake = SimpleNamespace(coinbase=True, inputs=[])
        with self.assertRaisesRegex(InvalidTransactionException, "coinbase funding"):
            _verify_tree_value_conservation(fake, None, 0, 0, 0)
        fake.inputs = [SimpleNamespace(id="x")]
        with self.assertRaisesRegex(InvalidTransactionException, "coinbase funding"):
            _verify_tree_value_conservation(fake, object(), 0, 0, 0)
        with self.assertRaises(Exception):
            _verify_tree_value_conservation(
                SimpleNamespace(coinbase=False, inputs=[]), object(), 1, 2, 0
            )

    async def test_send_v8_tree_rules_address_union(self):
        seed = b"v8-tree-coverage-seed-000000000"
        second_factor = "sf"
        signer = [pq_kel_key(seed, second_factor, index) for index in range(4)]
        tip = SimpleNamespace(
            version=8,
            public_key_hash=signer[0][2],
            prerotated_key_hash=signer[1][2],
            twice_prerotated_key_hash=signer[2][2],
            counter=2,
            inception_public_key_hash=signer[0][2],
        )
        parent = Transaction(
            txn_time=1,
            version=8,
            public_key=signer[1][1].hex(),
            public_key_hash=signer[1][2],
            inputs=[],
            outputs=[Output(to=signer[1][2], value=5.0)],
        )
        parent.transaction_signature = "parent-tree-v8"
        config = Config()
        config.kel_manager = SimpleNamespace(
            _pq_seed=seed, _second_factor=second_factor
        )
        config.LatestBlock = SimpleNamespace(
            block=SimpleNamespace(index=CHAIN.KEL_TREE_SPENDING_FORK)
        )
        config.BU = SimpleNamespace(
            get_unspent_outputs=AsyncMock(
                return_value={"unspent_utxos": [{"id": "parent-tree-v8"}]}
            ),
            get_transaction_by_id=AsyncMock(return_value=parent),
        )
        with patch.object(
            TU,
            "_resolve_kel_spend_tip",
            new=AsyncMock(return_value=(tip, None, None)),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.spending_addresses",
            new=AsyncMock(return_value={signer[0][2]}),
        ) as spending_addresses, patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_kel_addresses",
            new=AsyncMock(return_value={signer[1][2]}),
        ), patch.object(
            TU, "_broadcast_mempool", new=AsyncMock()
        ), patch.object(Transaction, "verify", new=AsyncMock()):
            result = await TU._send_with_kel_v8(
                config, to="recipient", value=4.0, outputs=None, dry_run=False
            )
        self.assertEqual(result["status"], "ok")
        spending_addresses.assert_awaited_once()

    async def test_is_input_spent_identity_conflict_edges(self):
        config = Config()
        config.mongo = SimpleNamespace(
            async_db=SimpleNamespace(
                blocks=SimpleNamespace(
                    aggregate=MagicMock(return_value=_FakeCursor([]))
                ),
                miner_transactions=SimpleNamespace(
                    find=MagicMock(return_value=_FakeCursor([]))
                ),
            )
        )
        bu = BlockChainUtils()
        _, pub, addr = _secp("conflict-edge")
        other = SimpleNamespace(
            transaction_signature="other-txn",
            inputs=[SimpleNamespace(id="spent-id")],
            public_key=pub,
            public_key_hash=addr,
            prerotated_key_hash="",
            twice_prerotated_key_hash="",
            prev_public_key_hash="missing-parent",
            rotations=[],
            are_kel_fields_populated=lambda: True,
        )
        self.assertTrue(
            await bu.is_input_spent(
                ["spent-id"],
                pub,
                inc_mempool=True,
                batch_txns=[other],
                identity_root="identity-root",
            )
        )
        self.assertFalse(
            await bu.is_input_spent(
                ["spent-id"],
                pub,
                inc_mempool=True,
                batch_txns=[other],
                exclude_txn_id="other-txn",
                identity_root="identity-root",
            )
        )
        found_query = {}
        config.mongo.async_db.miner_transactions.find = MagicMock(
            side_effect=lambda query: found_query.update(query)
            or _FakeCursor([])
        )
        self.assertFalse(
            await bu.get_mempool_transactions(
                pub, ["spent-id"], exclude_txn_id="exclude-id"
            )
        )
        self.assertEqual(found_query.get("id"), {"$ne": "exclude-id"})

    async def test_branch_root_verification_fork_gates(self):
        _, child_pub, child_addr = _secp("gate-keyevent")
        _, pre_pub, pre_addr = _secp("gate-pre")
        _, twice_pub, twice_addr = _secp("gate-twice")
        _, recipient_pub, recipient_addr = _secp("gate-recipient")
        parent = SimpleNamespace(
            relationship=_branch(child_addr, pre_addr),
            public_key_hash="announce-pkh",
        )
        child_txn = Transaction(
            version=7,
            public_key=child_pub,
            public_key_hash=child_addr,
            prerotated_key_hash=pre_addr,
            twice_prerotated_key_hash=twice_addr,
            prev_public_key_hash="announce-pkh",
            outputs=[Output(recipient_addr, 1.0)],
            inputs=[],
        )
        with patch.object(
            KeyEvent,
            "get_onchain_parent",
            new=AsyncMock(
                return_value={"key_event": SimpleNamespace(txn=parent)}
            ),
        ), patch.object(
            KeyEvent,
            "sends_to_past_kel_entry",
            new=AsyncMock(return_value=False),
        ):
            with self.assertRaisesRegex(Exception, "before fork height"):
                await KeyEvent(child_txn).verify(
                    block_index=CHAIN.KEL_TREE_SPENDING_FORK - 1
                )
            with patch.object(
                KeyEventLog, "get_latest", new=AsyncMock(return_value=None)
            ):
                with self.assertRaisesRegex(Exception, "before fork height"):
                    await KeyEventLog.init_async(
                        KeyEvent(child_txn),
                        SimpleNamespace(prerotated_key_hashes={}),
                        block_index=CHAIN.KEL_TREE_SPENDING_FORK - 1,
                    )
            fake_view = MagicMock()
            fake_view.find_by_pkh = AsyncMock(
                return_value=SimpleNamespace(
                    transaction_signature="other-branch"
                )
            )
            with patch.object(
                KeyEventLog, "get_latest", new=AsyncMock(return_value=None)
            ), patch.object(
                kel, "IdentityChainView", return_value=fake_view
            ):
                with self.assertRaisesRegex(Exception, "already used"):
                    await KeyEventLog.init_async(
                        KeyEvent(child_txn),
                        SimpleNamespace(prerotated_key_hashes={}),
                        block_index=CHAIN.KEL_TREE_SPENDING_FORK,
                    )

    async def test_pay_masternodes_tree_reward_nodes(self):
        from yadacoin.core import pqcrypto
        from yadacoin.core.nodestester import NodesTester

        block = Block()
        block.index = CHAIN.KEL_TREE_SPENDING_FORK
        block.time = 123
        config = Config()
        config.app_log = MagicMock()
        config.network = "regnet"
        block.config = config
        private_key, public_key = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
        config.kel_manager = SimpleNamespace(
            node_pq_keypair=lambda: (private_key, public_key)
        )
        _, node_public, _ = _secp("reward-node")
        saved = NodesTester.successful_nodes
        NodesTester.successful_nodes = [
            SimpleNamespace(identity=SimpleNamespace(public_key=node_public))
        ]
        try:
            coinbase = await block.pay_masternodes([], None, 5.0)
        finally:
            NodesTester.successful_nodes = saved
        self.assertEqual(
            sorted(float(o.value) for o in coinbase.outputs), [0.5, 4.5]
        )
