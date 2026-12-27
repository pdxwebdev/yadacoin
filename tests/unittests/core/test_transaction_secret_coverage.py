"""Coverage tests for secret/device-branch transaction hooks and revocation refs."""

import hashlib
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import yadacoin.core.config
from yadacoin.core.branchannouncement import BranchAnnouncement
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.keyrotation import NodeKeyRotationManager
from yadacoin.core.revocationannouncement import RevocationAnnouncement
from yadacoin.core.secretannouncement import SecretAnnouncement
from yadacoin.core.transaction import (
    InvalidTransactionException,
    Transaction,
)

from ..test_setup import AsyncTestCase


_HASH = hashlib.sha256(b"ciphertext").hexdigest()


class TestTransactionSecretCoverage(AsyncTestCase):
    async def asyncSetUp(self):
        yadacoin.core.config.CONFIG = Config()
        yadacoin.core.config.CONFIG.network = "regnet"

    async def _signed_txn(self, ann):
        txn = await Transaction.generate(
            public_key=yadacoin.core.config.CONFIG.public_key,
            private_key=yadacoin.core.config.CONFIG.private_key,
        )
        txn.relationship = ann
        txn.prev_public_key_hash = "1PrevAddressXXXXXXXXXXXXXXXXXXX"
        txn.relationship_hash = hashlib.sha256(
            ann.to_string().encode()
        ).digest().hex()
        txn.hash = await txn.generate_hash()
        txn.transaction_signature = NodeKeyRotationManager._sign(
            yadacoin.core.config.CONFIG.private_key, txn.hash
        )
        return txn

    async def test_secret_relationship_parse_generate_hash_to_dict(self):
        ann = SecretAnnouncement(
            secret_id="sec_abc123",
            version=1,
            content_hash=_HASH,
            owner="alice.example",
            key_version=2,
        )
        parsed = Transaction(relationship={"secret": ann.to_dict()})
        self.assertIsInstance(parsed.relationship, SecretAnnouncement)
        self.assertEqual(parsed.relationship.to_string(), ann.to_string())

        txn = await self._signed_txn(ann)
        self.assertIn("secret", txn.to_dict()["relationship"])
        self.assertEqual(txn.relationship_hash, hashlib.sha256(ann.to_string().encode()).hexdigest())

    async def test_secret_announcement_rejected_before_fork(self):
        ann = SecretAnnouncement(
            secret_id="sec_abc123",
            version=1,
            content_hash=_HASH,
            owner="alice.example",
            key_version=2,
        )
        txn = await self._signed_txn(ann)
        block = MagicMock()
        block.index = CHAIN.SECRET_ANNOUNCEMENT_FORK - 1
        with self.assertRaises(InvalidTransactionException) as ctx:
            await txn.verify(block=block, check_kel=False)
        self.assertIn("Secret announcement", str(ctx.exception))

    async def test_device_branch_rejected_before_device_fork(self):
        ann = BranchAnnouncement(
            prerotated_key_hash="1ArsFNcc5fU3cfSUiNJCu6LhT8CeZgtEcC",
            twice_prerotated_key_hash="1NDTiygBwjhUwsK9n9qJqrKitDURg4csxP",
            type="device",
        )
        txn = await self._signed_txn(ann)
        block = MagicMock()
        block.index = CHAIN.KEL_BRANCH_DEVICE_FORK - 1
        with self.assertRaises(InvalidTransactionException) as ctx:
            await txn.verify(check_branch_announcement=True, block=block)
        self.assertIn("Device branch announcement", str(ctx.exception))

    def test_branch_announcement_of_instance(self):
        ann = BranchAnnouncement(
            prerotated_key_hash="1Kp0",
            twice_prerotated_key_hash="1Kp1",
            type="device",
        )
        txn = types.SimpleNamespace(relationship=ann)
        self.assertIs(Transaction._branch_announcement_of(txn), ann)

    async def test_find_referenced_transaction_extra_blocks(self):
        txn = Transaction(
            public_key="02" + "11" * 32,
            transaction_signature="sig",
        )
        referenced = types.SimpleNamespace(transaction_signature="ref-extra")
        extra = types.SimpleNamespace(index=5, transactions=[referenced])
        found = await txn._find_referenced_transaction(
            "ref-extra", block_index=10, extra_blocks=[extra]
        )
        self.assertIs(found, referenced)

    async def test_find_referenced_transaction_in_blocks(self):
        txn = Transaction(public_key="02" + "11" * 32, transaction_signature="sig")

        class _Cursor:
            def __init__(self, rows):
                self._rows = list(rows)
                self._it = None

            def __aiter__(self):
                self._it = iter(self._rows)
                return self

            async def __anext__(self):
                try:
                    return next(self._it)
                except StopIteration:
                    raise StopAsyncIteration

        stored = {"id": "ref-block", "public_key": "02" + "22" * 32}
        blocks = MagicMock()
        blocks.find = MagicMock(
            return_value=_Cursor(
                [
                    {"index": 1, "transactions": [{"id": "other"}]},
                    {"index": 2, "transactions": [stored]},
                ]
            )
        )
        fake_mongo = types.SimpleNamespace(
            async_db=types.SimpleNamespace(blocks=blocks)
        )
        original = getattr(txn, "config", None)
        txn.config = types.SimpleNamespace(mongo=fake_mongo)
        try:
            found = await txn._find_referenced_transaction(
                "ref-block", block_index=10
            )
        finally:
            if original is not None:
                txn.config = original
        self.assertIs(found, stored)

    async def _revocation(self, reference, *, public_key="02" + "33" * 32):
        class _Cursor:
            def __init__(self, rows=None):
                self._rows = list(rows or [])

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._rows:
                    raise StopAsyncIteration
                return self._rows.pop(0)

        txn = Transaction()
        txn.public_key = public_key
        txn.relationship = RevocationAnnouncement(
            grant_transaction_id=reference,
            reason="key_compromise",
            issued_at=1,
        )
        txn.transaction_signature = "rev-sig"
        txn.config = MagicMock()
        txn.config.mongo.async_db.blocks.find = MagicMock(
            return_value=_Cursor([])
        )
        return txn

    async def test_revocation_branch_missing_public_key(self):
        rev = await self._revocation("branchA")
        branch = {
            "id": "branchA",
            "public_key": "",
            "relationship": {
                "branch": {
                    "prerotated_key_hash": "1Kp0",
                    "twice_prerotated_key_hash": "1Kp1",
                }
            },
        }
        with self.assertRaises(InvalidTransactionException) as ctx:
            await rev.assert_revocation_issuer(block_index=10, batch_txns=[branch])
        self.assertIn("missing its signing public key", str(ctx.exception))

    async def test_revocation_branch_rejects_branch_key_revoker(self):
        revoker_pub = "02" + "44" * 32
        from bitcoin.wallet import P2PKHBitcoinAddress

        revoker_addr = str(
            P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(revoker_pub))
        )
        rev = await self._revocation("branchA", public_key=revoker_pub)
        branch = {
            "id": "branchA",
            "public_key": "02" + "55" * 32,
            "relationship": {
                "branch": {
                    "prerotated_key_hash": "1Kp0",
                    "twice_prerotated_key_hash": "1Kp1",
                }
            },
        }
        with patch.object(
            Transaction,
            "_issuer_identity_tag",
            new=AsyncMock(return_value="Inc"),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_branch_tree_docs",
            new=AsyncMock(return_value=[{"public_key_hash": revoker_addr}]),
        ):
            with self.assertRaises(InvalidTransactionException) as ctx:
                await rev.assert_revocation_issuer(
                    block_index=10, batch_txns=[branch]
                )
        self.assertIn("main identity KEL", str(ctx.exception))

    async def test_revocation_branch_tree_lookup_failure_is_ignored(self):
        rev = await self._revocation("branchA")
        branch = {
            "id": "branchA",
            "public_key": "02" + "55" * 32,
            "relationship": {
                "branch": {
                    "prerotated_key_hash": "1Kp0",
                    "twice_prerotated_key_hash": "1Kp1",
                }
            },
        }
        with patch.object(
            Transaction,
            "_issuer_identity_tag",
            new=AsyncMock(return_value="Inc"),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_branch_tree_docs",
            new=AsyncMock(side_effect=RuntimeError("tree lookup failed")),
        ):
            await rev.assert_revocation_issuer(block_index=10, batch_txns=[branch])


class TestCrossKeyAuthTreeLookupError(AsyncTestCase):
    async def test_tree_tip_lookup_error_falls_back_false(self):
        from logging import getLogger

        if not hasattr(Config(), "app_log"):
            Config().app_log = getLogger("tornado.application")
        config = Config()
        spender = Transaction(
            public_key=config.public_key,
            prerotated_key_hash="1BranchNext",
            twice_prerotated_key_hash="1BranchTwice",
            public_key_hash="1BranchTip",
            prev_public_key_hash="1BranchPrev",
            inception_public_key_hash="1Inc",
            transaction_signature="sig-branch-tip",
        )
        mock_lb = MagicMock()
        mock_lb.block.index = CHAIN.KEL_CROSS_KEY_SPENDING_FORK + 10
        with patch.object(config, "LatestBlock", create=True, new=mock_lb):
            with patch(
                "yadacoin.core.keyeventlog.KeyEventLog._latest_from_inception_tag",
                new=AsyncMock(return_value=None),
            ), patch(
                "yadacoin.core.keyeventlog.KeyEventLog.is_identity_tree_tip",
                new=AsyncMock(side_effect=RuntimeError("branch lookup down")),
            ):
                ok = await spender.get_kel_cross_key_auth(
                    "1BranchTip", mempool=True
                )
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
