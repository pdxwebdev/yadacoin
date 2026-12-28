"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from yadacoin.core import pqcrypto
from yadacoin.core.chain import CHAIN
from yadacoin.core.dualrotation import (
    KELRotationElement,
    document_kel_fields,
)
from yadacoin.core.identityannouncement import IdentityAnnouncement
from yadacoin.core.pqaddress import encode_pq_address
from yadacoin.core.transaction import (
    InvalidTransactionException,
    InvalidTransactionSignatureException,
    Output,
    Transaction,
)

from ..test_setup import AsyncTestCase


class _PQCursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self._iter = None

    def __aiter__(self):
        self._iter = iter(self._docs)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class _PQCollection:
    def __init__(self, docs=None, error=None):
        self.docs = docs or []
        self.error = error

    def find(self, *args, **kwargs):
        if self.error:
            raise self.error
        return _PQCursor(self.docs)


class TestPQKeyFromBytes(AsyncTestCase):
    async def test_invalid_hex_returns_none(self):
        assert Transaction._pq_key_from_bytes("not-hex!!") is None

    async def test_wrong_length_returns_none(self):
        assert Transaction._pq_key_from_bytes("00" * 100) is None

    async def test_valid_1952_key_returns_bytes(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([1]) * 32)
        assert Transaction._pq_key_from_bytes(pub.hex()) == pub


class TestPQCommitmentFromTx(AsyncTestCase):
    async def test_dict_path_no_rotations_no_rel(self):
        tx = {"inception_public_key_hash": "inc", "public_key_hash": "inc"}
        assert Transaction._pq_commitment_from_tx(tx) is None

    async def test_dict_path_with_pq_rotation(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([2]) * 32)
        tx = {
            "inception_public_key_hash": "inc",
            "public_key_hash": "inc",
            "rotations": [{"public_key": pub.hex()}],
        }
        result = Transaction._pq_commitment_from_tx(tx)
        assert result is not None
        assert result[0] == pub

    async def test_dict_path_with_pq_identity(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([3]) * 32)
        tx = {
            "inception_public_key_hash": "inc",
            "public_key_hash": "inc",
            "relationship": {"identity": {"public_key": pub.hex()}},
        }
        result = Transaction._pq_commitment_from_tx(tx)
        assert result is not None
        assert result[0] == pub

    async def test_object_path_with_public_key(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([4]) * 32)
        tx = object.__new__(Transaction)
        tx.transaction_signature = "sig"
        tx.inception_public_key_hash = "inc"
        tx.public_key_hash = "inc"
        tx.public_key = pub.hex()
        tx.rotations = []
        tx.relationship = ""
        result = Transaction._pq_commitment_from_tx(tx)
        assert result is not None
        assert result[0] == pub

    async def test_object_path_with_rotations(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([5]) * 32)
        elem = MagicMock()
        elem.public_key = pub.hex()
        tx = object.__new__(Transaction)
        tx.transaction_signature = "sig"
        tx.inception_public_key_hash = "inc"
        tx.public_key_hash = "inc"
        tx.public_key = ""
        tx.rotations = [elem]
        tx.relationship = ""
        result = Transaction._pq_commitment_from_tx(tx)
        assert result is not None
        assert result[0] == pub

    async def test_object_path_with_identity_announcement(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([6]) * 32)
        rel = object.__new__(IdentityAnnouncement)
        rel.public_key = pub.hex()
        tx = object.__new__(Transaction)
        tx.transaction_signature = "sig"
        tx.inception_public_key_hash = "inc"
        tx.public_key_hash = "inc"
        tx.public_key = ""
        tx.rotations = []
        tx.relationship = rel
        result = Transaction._pq_commitment_from_tx(tx)
        assert result is not None
        assert result[0] == pub

    async def test_conflicting_candidates_raises(self):
        _, pub1 = pqcrypto.pq_keypair_from_seed(bytes([7]) * 32)
        _, pub2 = pqcrypto.pq_keypair_from_seed(bytes([8]) * 32)
        tx = {
            "inception_public_key_hash": "inc",
            "public_key_hash": "inc",
            "rotations": [{"public_key": pub1.hex()}],
            "relationship": {"identity": {"public_key": pub2.hex()}},
        }
        with pytest.raises(InvalidTransactionSignatureException):
            Transaction._pq_commitment_from_tx(tx)

    async def test_no_candidates_returns_none(self):
        tx = object.__new__(Transaction)
        tx.transaction_signature = "sig"
        tx.inception_public_key_hash = "inc"
        tx.public_key_hash = "inc"
        tx.public_key = ""
        tx.rotations = []
        tx.relationship = ""
        assert Transaction._pq_commitment_from_tx(tx) is None


class TestPQCommitmentSuccessors(AsyncTestCase):
    async def test_dict_path_with_pq_rotation(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([9]) * 32)
        tx = {"rotations": [{"public_key": pub.hex()}]}
        assert Transaction._pq_commitment_successors(tx) == {pub}

    async def test_dict_path_no_pq(self):
        tx = {"rotations": [{"public_key": ""}]}
        assert Transaction._pq_commitment_successors(tx) == set()

    async def test_object_path_with_pq_rotation(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([10]) * 32)
        elem = MagicMock()
        elem.public_key = pub.hex()
        tx = object.__new__(Transaction)
        tx.rotations = [elem]
        assert Transaction._pq_commitment_successors(tx) == {pub}

    async def test_object_path_no_rotations(self):
        tx = object.__new__(Transaction)
        tx.rotations = []
        assert Transaction._pq_commitment_successors(tx) == set()


class TestPQCommitmentSuccessorAddresses(AsyncTestCase):
    async def test_yada1_address_passthrough(self):
        tx = {"rotations": [{"public_key_hash": "yada1abc"}]}
        result = Transaction._pq_commitment_successor_addresses(tx)
        assert "yada1abc" in result

    async def test_pq_key_to_address(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([11]) * 32)
        tx = {"rotations": [{"public_key": pub.hex()}]}
        result = Transaction._pq_commitment_successor_addresses(tx)
        assert encode_pq_address(pub) in result

    async def test_object_path(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([12]) * 32)
        elem = MagicMock()
        elem.public_key = pub.hex()
        tx = object.__new__(Transaction)
        tx.rotations = [elem]
        result = Transaction._pq_commitment_successor_addresses(tx)
        assert encode_pq_address(pub) in result

    async def test_empty(self):
        tx = {"rotations": []}
        assert Transaction._pq_commitment_successor_addresses(tx) == set()


class TestPQCommittedPublicKey(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = MagicMock()
        self.config.mongo = MagicMock()
        self.config.mongo.async_db = MagicMock()
        self.config.LatestBlock = MagicMock()
        self.config.LatestBlock.block = MagicMock(index=0)
        self.config.app_log = MagicMock()

    def _config_with_blocks(self, blocks_docs, mempool_docs=None, latest=0):
        self.config.mongo.async_db.blocks = _PQCollection(blocks_docs)
        self.config.mongo.async_db.miner_transactions = _PQCollection(
            mempool_docs or []
        )
        self.config.LatestBlock.block.index = latest

    async def test_coinbase_returns_own_commitment(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([13]) * 32)
        txn = object.__new__(Transaction)
        txn.coinbase = True
        txn.inception_public_key_hash = "inc"
        txn.public_key_hash = "inc"
        txn.public_key = pub.hex()
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.config = self.config
        result = await txn.pq_committed_public_key()
        assert result == pub

    async def test_no_inception_returns_none(self):
        txn = object.__new__(Transaction)
        txn.coinbase = False
        txn.inception_public_key_hash = None
        txn.public_key_hash = "inc"
        txn.public_key = ""
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.config = self.config
        result = await txn.pq_committed_public_key()
        assert result is None

    async def test_with_batch_txns_prior_commitment(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([14]) * 32)
        txn = object.__new__(Transaction)
        txn.coinbase = False
        txn.inception_public_key_hash = "inc"
        txn.public_key_hash = "inc"
        txn.public_key = pub.hex()
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.config = self.config

        other = object.__new__(Transaction)
        other.transaction_signature = "other"
        other.inception_public_key_hash = "inc"
        other.public_key_hash = "inc"
        other.public_key = pub.hex()
        other.rotations = []
        other.relationship = ""

        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        result = await txn.pq_committed_public_key(batch_txns=[other])
        assert result == pub

    async def test_block_path_exception_swallowed(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([15]) * 32)
        txn = object.__new__(Transaction)
        txn.coinbase = False
        txn.inception_public_key_hash = "inc"
        txn.public_key_hash = "inc"
        txn.public_key = pub.hex()
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.app_log = MagicMock()
        txn.config = self.config

        class BadBlock:
            index = 0
            transactions = []

        self.config.mongo.async_db.blocks = _PQCollection([], error=RuntimeError("db"))
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        self.config.LatestBlock.block.index = 10**9
        result = await txn.pq_committed_public_key(block=BadBlock())
        assert result == pub

    async def test_mongo_blocks_query_uses_fork_nin(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([16]) * 32)
        txn = object.__new__(Transaction)
        txn.coinbase = False
        txn.inception_public_key_hash = "inc"
        txn.public_key_hash = "inc"
        txn.public_key = pub.hex()
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.app_log = MagicMock()
        txn.config = self.config

        seen = {}

        class FakeCursor:
            def __init__(self, query, projection):
                seen["query"] = query

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        class FakeColl:
            def find(self, query, projection=None):
                return FakeCursor(query, projection)

        self.config.mongo.async_db.blocks = FakeColl()
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        self.config.LatestBlock.block.index = 5
        block = MagicMock(index=5)
        extra = MagicMock(index=100)
        await txn.pq_committed_public_key(block=block, extra_blocks=[extra])
        assert "$nin" in seen["query"]["index"]
        assert 100 in seen["query"]["index"]["$nin"]

    async def test_mempool_query_exception_swallowed(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([17]) * 32)
        txn = object.__new__(Transaction)
        txn.coinbase = False
        txn.inception_public_key_hash = "inc"
        txn.public_key_hash = "inc"
        txn.public_key = pub.hex()
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.app_log = MagicMock()
        txn.config = self.config

        class BadColl:
            def find(self, *args, **kwargs):
                raise RuntimeError("boom")

        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = BadColl()
        self.config.LatestBlock.block.index = 0
        result = await txn.pq_committed_public_key()
        assert result == pub

    async def test_conflicting_commitments_raises(self):
        _, pub1 = pqcrypto.pq_keypair_from_seed(bytes([18]) * 32)
        _, pub2 = pqcrypto.pq_keypair_from_seed(bytes([19]) * 32)
        txn = object.__new__(Transaction)
        txn.coinbase = False
        txn.inception_public_key_hash = "inc"
        txn.public_key_hash = "inc"
        txn.public_key = pub1.hex()
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.config = self.config

        other = object.__new__(Transaction)
        other.transaction_signature = "other"
        other.inception_public_key_hash = "inc"
        other.public_key_hash = "inc"
        other.public_key = pub2.hex()
        other.rotations = []
        other.relationship = ""

        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        with pytest.raises(InvalidTransactionSignatureException):
            await txn.pq_committed_public_key(batch_txns=[other])

    async def test_pq_enrollment_before_fork_raises(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([20]) * 32)
        txn = object.__new__(Transaction)
        txn.coinbase = False
        txn.inception_public_key_hash = "inc"
        txn.public_key_hash = "inc"
        txn.public_key = pub.hex()
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = "sig"
        txn.config = self.config

        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        self.config.LatestBlock.block.index = CHAIN.PQ_SIGNATURE_FORK + 100
        with pytest.raises(InvalidTransactionSignatureException):
            await txn.pq_committed_public_key()


class TestVerifySignatureV8(AsyncTestCase):
    async def test_v8_wrong_public_key_length_raises(self):
        txn = object.__new__(Transaction)
        txn.version = 8
        txn.transaction_signature = "sig"
        txn.public_key = "00" * 100
        txn.hash = "ab" * 32
        with pytest.raises(InvalidTransactionSignatureException):
            txn.verify_signature("addr", require_pq=False)

    async def test_v8_ml_dsa_verify_failure_raises(self):
        txn = object.__new__(Transaction)
        txn.version = 8
        txn.transaction_signature = "badsig"
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([21]) * 32)
        txn.public_key = pub.hex()
        txn.hash = "ab" * 32
        with pytest.raises(InvalidTransactionSignatureException):
            txn.verify_signature("addr", require_pq=False)


class TestTransactionInitFlatSchema(AsyncTestCase):
    async def test_init_with_confirming_fields(self):
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key_hash="pkh",
            prerotated_key_hash="prkh",
            twice_prerotated_key_hash="tprkh",
            confirming_public_key_hash="cpkh",
            confirming_prerotated_key_hash="cprkh",
            confirming_twice_prerotated_key_hash="ctprkh",
            confirming_prev_public_key_hash="cppkh",
            confirming_public_key="cpk",
            confirming_signature="csig",
        )
        assert txn.confirming_public_key_hash == "cpkh"
        assert txn.confirming_prerotated_key_hash == "cprkh"
        assert txn.confirming_twice_prerotated_key_hash == "ctprkh"
        assert txn.confirming_prev_public_key_hash == "cppkh"
        assert txn.confirming_public_key == "cpk"
        assert txn.confirming_signature == "csig"
        assert len(txn.rotations) == 2

    async def test_init_merges_public_key_into_first_rotation(self):
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key_hash="pkh",
            prerotated_key_hash="prkh",
            twice_prerotated_key_hash="tprkh",
            public_key="mypub",
        )
        assert txn.public_key == "mypub"
        assert len(txn.rotations) == 1
        assert txn.rotations[0].public_key == "mypub"

    async def test_init_second_rotation_without_public_key(self):
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key_hash="pkh",
            prerotated_key_hash="prkh",
            twice_prerotated_key_hash="tprkh",
            confirming_public_key_hash="cpkh",
            confirming_prerotated_key_hash="cprkh",
            confirming_twice_prerotated_key_hash="ctprkh",
        )
        assert txn.public_key == txn.rotations[0].public_key == ""
        assert txn.confirming_public_key == ""
        assert len(txn.rotations) == 2
        assert txn.rotations[1].public_key == ""

    async def test_confirming_values_first_is_none(self):
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key_hash="",
            prerotated_key_hash="",
            twice_prerotated_key_hash="",
            prev_public_key_hash="",
            confirming_public_key_hash="cpkh",
            confirming_prerotated_key_hash="cprkh",
            confirming_twice_prerotated_key_hash="ctprkh",
            confirming_public_key="cpk",
            confirming_signature="csig",
        )
        assert txn.rotations[0].public_key_hash == ""
        assert txn.rotations[1].public_key_hash == "cpkh"
        assert txn.rotations[1].prev_public_key_hash == ""

    async def test_legacy_v8_root_public_key_mismatch_raises(self):
        from yadacoin.core.dualrotation import KELRotationElement

        txn_dict = {
            "version": CHAIN.MULTI_ROTATION_TXN_VERSION,
            "public_key": "rootpub",
            "rotations": [
                {
                    "prev_public_key_hash": "",
                    "public_key_hash": "pkh",
                    "prerotated_key_hash": "prkh",
                    "twice_prerotated_key_hash": "tprkh",
                    "public_key": "otherpub",
                }
            ],
        }
        with pytest.raises(InvalidTransactionException, match="legacy v8"):
            Transaction._from_dict_v8_rotations(txn_dict)

    async def test_legacy_v8_root_public_key_merges_when_first_empty(self):
        txn_dict = {
            "version": CHAIN.MULTI_ROTATION_TXN_VERSION,
            "public_key": "rootpub",
            "rotations": [
                {
                    "prev_public_key_hash": "",
                    "public_key_hash": "pkh",
                    "prerotated_key_hash": "prkh",
                    "twice_prerotated_key_hash": "tprkh",
                    "public_key": "",
                }
            ],
        }
        rotations, root, root_pub, legacy_only = Transaction._from_dict_v8_rotations(
            txn_dict
        )
        assert rotations[0].public_key == "rootpub"
        assert root_pub == "rootpub"

    async def test_legacy_v8_first_public_key_sets_root(self):
        txn_dict = {
            "version": CHAIN.MULTI_ROTATION_TXN_VERSION,
            "public_key": "",
            "rotations": [
                {
                    "prev_public_key_hash": "",
                    "public_key_hash": "pkh",
                    "prerotated_key_hash": "prkh",
                    "twice_prerotated_key_hash": "tprkh",
                    "public_key": "firstpub",
                }
            ],
        }
        rotations, root, root_pub, legacy_only = Transaction._from_dict_v8_rotations(
            txn_dict
        )
        assert rotations[0].public_key == "firstpub"
        assert root_pub == "firstpub"

    async def test_init_first_public_key_empty_sets_txn_public_key(self):
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            rotations=[
                {
                    "prev_public_key_hash": "",
                    "public_key_hash": "pkh",
                    "prerotated_key_hash": "prkh",
                    "twice_prerotated_key_hash": "tprkh",
                    "public_key": "",
                }
            ],
            public_key="signerpub",
        )
        assert txn.rotations[0].public_key == "signerpub"

    async def test_init_txn_public_key_empty_uses_first_rotation(self):
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            rotations=[
                {
                    "prev_public_key_hash": "",
                    "public_key_hash": "pkh",
                    "prerotated_key_hash": "prkh",
                    "twice_prerotated_key_hash": "tprkh",
                    "public_key": "firstpub",
                }
            ],
        )
        assert txn.public_key == "firstpub"

    async def test_from_dict_v8_confirming_first_none(self):
        txn_dict = {
            "version": CHAIN.MULTI_ROTATION_TXN_VERSION,
            "rotations": [],
            "confirming_public_key_hash": "cpkh",
            "confirming_prerotated_key_hash": "cprkh",
            "confirming_twice_prerotated_key_hash": "ctprkh",
            "confirming_public_key": "cpk",
            "confirming_signature": "csig",
        }
        rotations, root, root_pub, legacy_only = Transaction._from_dict_v8_rotations(
            txn_dict
        )
        assert len(rotations) == 2
        assert rotations[0].public_key_hash == ""
        assert rotations[1].public_key_hash == "cpkh"


class TestRotationValidation(AsyncTestCase):
    async def test_rotations_public_key_mismatch_raises(self):
        from yadacoin.core.pqkeychain import pq_kel_key

        _priv0, _pub0, addr0 = pq_kel_key("rot-test", "pin", 0)
        _priv1, _pub1, addr1 = pq_kel_key("rot-test", "pin", 1)
        _priv2, _pub2, addr2 = pq_kel_key("rot-test", "pin", 2)

        txn = object.__new__(Transaction)
        # Transaction-level KEL fields match the rotation so the mirroring
        # check passes, but the signer differs from the revealed key.
        txn.public_key = _pub1.hex()
        txn.public_key_hash = addr0
        txn.prerotated_key_hash = addr1
        txn.twice_prerotated_key_hash = addr2
        txn.prev_public_key_hash = ""
        txn.rotations = [
            KELRotationElement(
                prev_public_key_hash="",
                public_key_hash=addr0,
                prerotated_key_hash=addr1,
                twice_prerotated_key_hash=addr2,
                public_key=_pub0.hex(),
            )
        ]
        with pytest.raises(ValueError, match="must match the transaction signer"):
            txn.validate_rotations_structure()


class TestBlockCoinbaseNonKel(AsyncTestCase):
    async def _build(self, index, triplet, node_pq_keypair=None):
        from yadacoin.core.block import Block

        block = object.__new__(Block)
        block.index = index
        block.config = MagicMock()
        block.config.kel_manager = MagicMock()
        if node_pq_keypair is not None:
            block.config.kel_manager.node_pq_keypair = MagicMock(
                return_value=node_pq_keypair
            )
        txn = MagicMock()
        txn.coinbase = False
        txn.fee = 0.0
        txn.masternode_fee = 0.0
        txn.outputs = []
        return await block.pay_masternodes([txn], triplet, 50.0)

    async def test_post_fork_coinbase_carries_flat_precommitments(self):
        from yadacoin.core import pqcrypto
        from yadacoin.core.pqaddress import encode_pq_address

        pq_priv, pq_pub = pqcrypto.pq_keypair_from_seed(bytes([31]) * 32)
        triplet = MagicMock()
        triplet.coinbase_prerotated = "1pre"
        triplet.coinbase_twice_prerotated = "1twice"
        triplet.coinbase_public_key_hash = "1pkh"
        triplet.coinbase_prev_public_key_hash = "1ppkh"
        triplet.coinbase_counter = 0
        triplet.coinbase_inception_public_key_hash = "1inc"
        triplet.signer_public_key = pq_pub.hex()
        triplet.signer_private_key = pq_priv

        txn = await self._build(
            627000, triplet, node_pq_keypair=(pq_priv, pq_pub)
        )
        assert txn.version == CHAIN.MULTI_ROTATION_TXN_VERSION
        assert len(txn.rotations) == 2
        assert txn.public_key_hash == encode_pq_address(pq_pub)
        assert txn.prerotated_key_hash.startswith("yada1")
        assert txn.twice_prerotated_key_hash.startswith("yada1")
        assert txn.prerotated_key_hash != txn.public_key_hash
        assert txn.twice_prerotated_key_hash not in (
            txn.public_key_hash,
            txn.prerotated_key_hash,
        )
        assert txn.prev_public_key_hash == ""
        assert txn.inception_public_key_hash == encode_pq_address(pq_pub)
        assert txn.confirming_public_key_hash
        assert txn.confirming_prerotated_key_hash
        assert txn.confirming_twice_prerotated_key_hash
        assert getattr(txn, "template_kel", False)
        serialized = txn.to_dict()
        assert "rotations" not in serialized
        assert serialized["public_key_hash"] == txn.public_key_hash
        assert serialized["prerotated_key_hash"] == txn.prerotated_key_hash
        assert serialized["twice_prerotated_key_hash"] == txn.twice_prerotated_key_hash
        assert serialized["confirming_public_key_hash"] == txn.confirming_public_key_hash

    async def test_pre_fork_coinbase_sets_kel_scalar_fields(self):
        from coincurve import PrivateKey

        from yadacoin.core.block import Block

        secp_priv = PrivateKey(b"\x11" * 32)
        triplet = MagicMock()
        triplet.coinbase_prerotated = "1pre"
        triplet.coinbase_twice_prerotated = "1twice"
        triplet.coinbase_public_key_hash = "1pkh"
        triplet.coinbase_prev_public_key_hash = "1ppkh"
        triplet.coinbase_counter = 7
        triplet.coinbase_inception_public_key_hash = "1inc"
        triplet.signer_public_key = secp_priv.public_key.format(
            compressed=True
        ).hex()
        triplet.signer_private_key = secp_priv.secret.hex()

        txn = await self._build(626999, triplet)
        assert txn.version == 7
        assert txn.template_kel is True
        assert txn.prerotated_key_hash == "1pre"
        assert txn.twice_prerotated_key_hash == "1twice"
        assert txn.public_key_hash == "1pkh"
        assert txn.prev_public_key_hash == "1ppkh"
        assert txn.counter == 7
        assert txn.inception_public_key_hash == "1inc"


class TestBlockFindKelParent(AsyncTestCase):
    async def test_falsey_prev_returns_none(self):
        from yadacoin.core.block import Block

        assert await Block._find_kel_parent(None) is None


class TestDualRotationValidatePublicKeyHash(AsyncTestCase):
    async def test_exception_in_address_check_returns_false(self):
        elem = KELRotationElement()
        elem.public_key_hash = "1abc"
        elem.public_key = "not-hex!!"
        assert elem.matches_public_key() is False


class TestDualRotationDocumentKelFields(AsyncTestCase):
    async def test_confirming_public_key_hash_match(self):
        doc = {
            "public_key_hash": "primary",
            "confirming_public_key_hash": "confirming",
        }
        result = document_kel_fields(doc, "confirming")
        assert result["public_key_hash"] == "confirming"

    async def test_root_public_key_hash_mismatch_returns_none(self):
        doc = {
            "rotations": [
                {
                    "public_key_hash": "rotpkh",
                    "prerotated_key_hash": "rotprkh",
                    "twice_prerotated_key_hash": "rottprkh",
                    "prev_public_key_hash": "",
                }
            ]
        }
        result = document_kel_fields(doc, "otherpkh")
        assert result is None

    async def test_non_dict_document_returns_fields(self):
        obj = MagicMock()
        obj.public_key_hash = "objpkh"
        obj.prev_public_key_hash = "objppkh"
        obj.prerotated_key_hash = "objprkh"
        obj.twice_prerotated_key_hash = "objtprkh"
        obj.rotations = []
        result = document_kel_fields(obj)
        assert result["public_key_hash"] == "objpkh"

    async def test_no_rotations_empty_root_mismatch_returns_none(self):
        doc = {"public_key_hash": "", "rotations": []}
        result = document_kel_fields(doc, "otherpkh")
        assert result is None

    async def test_non_dict_no_rotations_no_hash_returns_fields(self):
        obj = MagicMock()
        obj.public_key_hash = ""
        obj.prev_public_key_hash = ""
        obj.prerotated_key_hash = ""
        obj.twice_prerotated_key_hash = ""
        obj.rotations = []
        result = document_kel_fields(obj)
        assert result["public_key_hash"] == ""
        assert result["prev_public_key_hash"] == ""


class TestIdentityAnnouncementVerifyPQ(AsyncTestCase):
    async def test_verify_public_key_address_exception(self):
        from yadacoin.core import pqcrypto
        from yadacoin.core.identityannouncement import IdentityAnnouncement

        priv, pub = pqcrypto.pq_keypair_from_seed(bytes([60]) * 32)
        username = "testuser"
        sig = pqcrypto.mldsa_sign(username.encode("utf-8"), priv)
        announcement = IdentityAnnouncement(
            username=username,
            username_signature=sig,
            identity_type="email",
        )
        cfg = MagicMock()
        cfg.mongo.async_db.blocks.find = MagicMock(return_value=_PQCursor([]))
        cfg.mongo.async_db.miner_transactions.find_one = AsyncMock(return_value=None)
        with patch(
            "yadacoin.core.keyeventlog.public_key_address",
            side_effect=RuntimeError("bad key"),
        ):
            with pytest.raises(Exception, match="invalid public key"):
                await announcement.verify(pub.hex())


class TestIdentityAnnouncementExistsPublicKey(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = MagicMock()
        self.config.mongo = MagicMock()
        self.config.mongo.async_db = MagicMock()

    def _cfg(self, block_docs=None, mempool_result=None):
        cfg = MagicMock()
        cfg.mongo.async_db.blocks.find = MagicMock(
            return_value=_PQCursor(block_docs or [])
        )
        cfg.mongo.async_db.miner_transactions.find_one = AsyncMock(
            return_value=mempool_result
        )
        return cfg

    async def test_public_key_validation_exception(self):
        cfg = self._cfg()
        with patch(
            "yadacoin.core.keyeventlog.public_key_address",
            side_effect=RuntimeError("bad key"),
        ):
            result = await IdentityAnnouncement.exists_public_key("1addr", config=cfg)
        assert result is False

    async def test_dict_path_rel_not_dict(self):
        cfg = self._cfg()
        tx = {"relationship": {"other": "value"}, "public_key_hash": "pkh"}
        result = await IdentityAnnouncement.exists_public_key(
            "pkh", batch_txns=[tx], config=cfg
        )
        assert result is False

    async def test_require_pq_exception(self):
        cfg = self._cfg()
        tx = {
            "relationship": {"identity": {"username": "u1"}},
            "public_key_hash": "pkh",
            "public_key": "not-hex!!",
        }
        result = await IdentityAnnouncement.exists_public_key(
            "pkh", require_pq=True, batch_txns=[tx], config=cfg
        )
        assert result is False

    async def test_extra_blocks_below_index_continue(self):
        cfg = self._cfg()
        block = MagicMock()
        block.index = 100
        block.transactions = [
            {"public_key_hash": "pkh", "relationship": {"identity": {}}}
        ]
        result = await IdentityAnnouncement.exists_public_key(
            "pkh", extra_blocks=[block], below_index=50, config=cfg
        )
        assert result is False

    async def test_extra_blocks_matches_tx(self):
        cfg = self._cfg()
        block = MagicMock()
        block.index = 10
        block.transactions = [
            {
                "public_key_hash": "pkh",
                "relationship": {"identity": {"username": "u1"}},
            }
        ]
        result = await IdentityAnnouncement.exists_public_key(
            "pkh", extra_blocks=[block], config=cfg
        )
        assert result is True

    async def test_mongo_fork_indices_skip(self):
        cfg = self._cfg(
            block_docs=[
                {
                    "index": 5,
                    "transactions": [
                        {"public_key_hash": "pkh", "relationship": {"identity": {}}}
                    ],
                }
            ]
        )
        block = MagicMock()
        block.index = 5
        result = await IdentityAnnouncement.exists_public_key(
            "pkh", extra_blocks=[block], config=cfg
        )
        assert result is False

    async def test_mongo_txn_match(self):
        cfg = self._cfg(
            block_docs=[
                {
                    "index": 1,
                    "transactions": [
                        {
                            "public_key_hash": "pkh",
                            "relationship": {"identity": {"username": "u1"}},
                        }
                    ],
                }
            ]
        )
        result = await IdentityAnnouncement.exists_public_key("pkh", config=cfg)
        assert result is True


class TestPQCommittedPublicKeyEdges(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = MagicMock()
        self.config.mongo = MagicMock()
        self.config.mongo.async_db = MagicMock()
        self.config.LatestBlock = MagicMock()
        self.config.LatestBlock.block = MagicMock(index=0)
        self.config.app_log = MagicMock()

    def _txn(self, pub_hex, inception="inc", coinbase=False, sig="sig"):
        txn = object.__new__(Transaction)
        txn.coinbase = coinbase
        txn.inception_public_key_hash = inception
        txn.public_key_hash = inception
        txn.public_key = pub_hex
        txn.rotations = []
        txn.relationship = ""
        txn.transaction_signature = sig
        txn.app_log = MagicMock()
        txn.config = self.config
        return txn

    async def test_batch_txns_skips_self_and_nonmatching(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([41]) * 32)
        txn = self._txn(pub.hex())
        nonmatching = object.__new__(Transaction)
        nonmatching.transaction_signature = "other"
        nonmatching.inception_public_key_hash = "otherinc"
        nonmatching.public_key_hash = "otherinc"
        nonmatching.public_key = "02dead"
        nonmatching.rotations = []
        nonmatching.relationship = ""

        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        result = await txn.pq_committed_public_key(batch_txns=[txn, nonmatching])
        # self skipped (1253), nonmatching skipped (1255), own returned
        assert result == pub

    async def test_block_loop_nonmatching_and_matching(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([42]) * 32)
        txn = self._txn(pub.hex())

        class Block:
            index = 5
            transactions = [
                self._txn("02dead", inception="otherinc", sig="other"),
                self._txn(pub.hex()),
            ]

        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        result = await txn.pq_committed_public_key(block=Block())
        assert result == pub

    async def test_block_index_nonint_uses_zero(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([43]) * 32)
        txn = self._txn(pub.hex())

        class Block:
            index = "notanint"
            transactions = []

        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        result = await txn.pq_committed_public_key(block=Block())
        assert result == pub

    async def test_latest_block_index_nonint_uses_one(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([44]) * 32)
        txn = self._txn(pub.hex())
        self.config.LatestBlock.block.index = "bad"
        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        result = await txn.pq_committed_public_key()
        assert result == pub

    async def test_mongo_blocks_loop_nonmatching_and_matching(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([45]) * 32)
        txn = self._txn(pub.hex())

        def block_doc(index, txs):
            return {"index": index, "transactions": txs}

        cursor = _PQCursor(
            [
                block_doc(
                    1,
                    [
                        {
                            "inception_public_key_hash": "otherinc",
                            "public_key_hash": "otherinc",
                            "public_key": "02dead",
                        }
                    ],
                ),
                block_doc(
                    2,
                    [
                        {
                            "inception_public_key_hash": "inc",
                            "public_key_hash": "inc",
                            "rotations": [{"public_key": pub.hex()}],
                        }
                    ],
                ),
            ]
        )
        self.config.mongo.async_db.blocks = MagicMock()
        self.config.mongo.async_db.blocks.find = MagicMock(return_value=cursor)
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        result = await txn.pq_committed_public_key()
        assert result == pub

    async def test_mempool_loop_skips_self_and_matches(self):
        _, pub = pqcrypto.pq_keypair_from_seed(bytes([46]) * 32)
        txn = self._txn(pub.hex())

        cursor = _PQCursor(
            [
                {
                    "id": "sig",
                    "inception_public_key_hash": "inc",
                    "public_key_hash": "inc",
                    "rotations": [{"public_key": "02dead"}],
                },
                {
                    "id": "other",
                    "inception_public_key_hash": "inc",
                    "public_key_hash": "inc",
                    "rotations": [{"public_key": pub.hex()}],
                },
            ]
        )
        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = MagicMock()
        self.config.mongo.async_db.miner_transactions.find = MagicMock(
            return_value=cursor
        )
        result = await txn.pq_committed_public_key()
        assert result == pub

    async def test_successor_match_returns_own_key(self):
        _, own = pqcrypto.pq_keypair_from_seed(bytes([49]) * 32)
        _, committed = pqcrypto.pq_keypair_from_seed(bytes([50]) * 32)
        txn = self._txn(own.hex())
        prior2 = object.__new__(Transaction)
        prior2.transaction_signature = "prior2"
        prior2.inception_public_key_hash = "inc"
        prior2.public_key_hash = "inc"
        prior2.public_key = committed.hex()
        prior2.rotations = [KELRotationElement(public_key=own.hex())]
        prior2.relationship = ""
        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        result = await txn.pq_committed_public_key(batch_txns=[prior2])
        assert result == own

    async def test_encode_pq_address_exception_swallowed(self):
        # First encode_pq_address call (for own_address at line 1446) raises
        # and is swallowed at 1447-1448; subsequent calls (successor
        # addresses) succeed, then own_key matches a successor and is returned.
        _, own = pqcrypto.pq_keypair_from_seed(bytes([51]) * 32)
        _, committed = pqcrypto.pq_keypair_from_seed(bytes([52]) * 32)
        txn = self._txn(own.hex())
        prior2 = object.__new__(Transaction)
        prior2.transaction_signature = "prior2"
        prior2.inception_public_key_hash = "inc"
        prior2.public_key_hash = "inc"
        prior2.public_key = committed.hex()
        prior2.rotations = [KELRotationElement(public_key=own.hex())]
        prior2.relationship = ""
        self.config.mongo.async_db.blocks = _PQCollection([])
        self.config.mongo.async_db.miner_transactions = _PQCollection([])
        calls = {"n": 0}

        def flaky_encode(key):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("encode fail")
            return encode_pq_address(key)

        with patch(
            "yadacoin.core.pqaddress.encode_pq_address",
            side_effect=flaky_encode,
        ):
            result = await txn.pq_committed_public_key(batch_txns=[prior2])
        assert result == own
        assert calls["n"] >= 2


class TestFlatSchemaRoundTripSignature(AsyncTestCase):
    """Regression: confirming_* flat fields must reflect rotations[1] even when
    rotations[1].signature/public_key are assigned after __init__ (PQ inception
    and multi-rotation builders sign rotations[1] post-construction). Without
    this, to_dict/from_dict drops the rotation[1] signature and revalidation
    fails with 'rotation[1] must carry a signature over the transaction hash'."""

    async def test_roundtrip_preserves_rotations1_signature_set_late(self):
        from yadacoin.core.pqkeychain import pq_kel_key
        from yadacoin.core.pqcrypto import mldsa_sign

        keys = [pq_kel_key("rt-test", "pin", i) for i in range(4)]
        p0, p1, p2, p3 = keys
        rotations = [
            KELRotationElement(
                public_key_hash=p0[2],
                prerotated_key_hash=p1[2],
                twice_prerotated_key_hash=p2[2],
                prev_public_key_hash="",
                public_key=p0[1].hex(),
            ),
            KELRotationElement(
                public_key_hash=p1[2],
                prerotated_key_hash=p2[2],
                twice_prerotated_key_hash=p3[2],
                public_key=p1[1].hex(),
                prev_public_key_hash=p0[2],
            ),
        ]
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key=p0[1].hex(),
            inception_public_key_hash=p0[2],
            inputs=[],
            outputs=[Output(p1[2], 0.0)],
            rotations=rotations,
        )
        txn.hash = "h"
        txn.transaction_signature = "sig"
        # Sign rotations[1] AFTER construction (as _create_pq_inception does).
        rotations[1].signature = mldsa_sign("h".encode(), p1[0])

        restored = Transaction.from_dict(txn.to_dict())
        restored.validate_rotations_structure()
        restored.verify_rotation_signatures()
        assert restored.rotations[1].signature == rotations[1].signature

    async def test_roundtrip_preserves_rotations1_public_key_set_late(self):
        from yadacoin.core.pqkeychain import pq_kel_key

        keys = [pq_kel_key("rt-pub", "pin", i) for i in range(4)]
        p0, p1, p2, p3 = keys
        rotations = [
            KELRotationElement(
                public_key_hash=p0[2],
                prerotated_key_hash=p1[2],
                twice_prerotated_key_hash=p2[2],
                prev_public_key_hash="",
                public_key=p0[1].hex(),
            ),
            KELRotationElement(
                public_key_hash=p1[2],
                prerotated_key_hash=p2[2],
                twice_prerotated_key_hash=p3[2],
                public_key="",
                prev_public_key_hash=p0[2],
            ),
        ]
        txn = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key=p0[1].hex(),
            inception_public_key_hash=p0[2],
            inputs=[],
            outputs=[Output(p1[2], 0.0)],
            rotations=rotations,
        )
        txn.hash = "h"
        txn.transaction_signature = "sig"
        rotations[1].public_key = p1[1].hex()
        restored = Transaction.from_dict(txn.to_dict())
        assert restored.rotations[1].public_key == p1[1].hex()
