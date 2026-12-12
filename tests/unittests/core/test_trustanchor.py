"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from coincurve import PrivateKey

from yadacoin.core.trustanchor import (
    TrustAnchorError,
    resolve_anchor_public_key,
    sign_anchor_rotation,
    verify_anchor_rotation,
)

ANCHOR = "anchorIdentityTxnAAAA"
NEW_ANCHOR = "newAnchorIdentityTxnBBBB"


class _Signer:
    def __init__(self):
        key = PrivateKey()
        self.secret = key.secret.hex()
        self.public = key.public_key.format().hex()


class AnchorRotationTests(unittest.TestCase):
    def setUp(self):
        self.signer = _Signer()

    def test_sign_and_verify_round_trip(self):
        doc = sign_anchor_rotation(ANCHOR, NEW_ANCHOR, self.signer.secret)
        self.assertTrue(verify_anchor_rotation(doc, self.signer.public))
        self.assertEqual(doc["version"], 1)

    def test_wrong_key_rejected(self):
        doc = sign_anchor_rotation(ANCHOR, NEW_ANCHOR, self.signer.secret)
        self.assertFalse(verify_anchor_rotation(doc, _Signer().public))

    def test_tampered_new_anchor_rejected(self):
        doc = sign_anchor_rotation(ANCHOR, NEW_ANCHOR, self.signer.secret)
        self.assertFalse(
            verify_anchor_rotation(
                {**doc, "new_anchor": "otherAnchorCCCC"}, self.signer.public
            )
        )

    def test_invalid_shapes_rejected(self):
        self.assertFalse(verify_anchor_rotation("nope", self.signer.public))
        self.assertFalse(verify_anchor_rotation({}, self.signer.public))
        doc = sign_anchor_rotation(ANCHOR, NEW_ANCHOR, self.signer.secret)
        self.assertFalse(
            verify_anchor_rotation({**doc, "version": 2}, self.signer.public)
        )
        self.assertFalse(
            verify_anchor_rotation({**doc, "previous_anchor": ""}, self.signer.public)
        )
        self.assertFalse(verify_anchor_rotation(doc, ""))
        self.assertFalse(
            verify_anchor_rotation({**doc, "signature": "!!"}, self.signer.public)
        )

    def test_invalid_anchor_inputs_rejected(self):
        for bad in ("", "has space", 5, "x" * 257):
            with self.assertRaises(TrustAnchorError):
                sign_anchor_rotation(bad, NEW_ANCHOR, self.signer.secret)
            with self.assertRaises(TrustAnchorError):
                sign_anchor_rotation(ANCHOR, bad, self.signer.secret)


class ResolveAnchorTests(unittest.IsolatedAsyncioTestCase):
    def _mongo(self, doc):
        mongo = MagicMock()
        mongo.async_db.blocks.find_one = AsyncMock(return_value=doc)
        return mongo

    def _doc(self, txn_id=ANCHOR, relationship=None, public_key="anchorKey"):
        return {
            "transactions": [
                {
                    "id": txn_id,
                    "public_key": public_key,
                    "relationship": (
                        relationship
                        if relationship is not None
                        else {"identity": {"username": "center"}}
                    ),
                }
            ]
        }

    async def test_resolves_latest_key(self):
        mongo = self._mongo(self._doc())
        inception = SimpleNamespace(public_key="anchorKey")
        latest = SimpleNamespace(public_key="rotatedKey")
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
            new=AsyncMock(return_value=inception),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=latest),
        ):
            self.assertEqual(
                await resolve_anchor_public_key(mongo, ANCHOR), "rotatedKey"
            )

    async def test_falls_back_to_inception_when_no_tip(self):
        mongo = self._mongo(self._doc())
        inception = SimpleNamespace(public_key="anchorKey")
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
            new=AsyncMock(return_value=inception),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=None),
        ):
            self.assertEqual(
                await resolve_anchor_public_key(mongo, ANCHOR), "anchorKey"
            )

    async def test_transaction_signature_id_fallback(self):
        doc = {
            "transactions": [
                {
                    "transaction_signature": ANCHOR,
                    "public_key": "anchorKey",
                    "relationship": {"identity": {}},
                }
            ]
        }
        mongo = self._mongo(doc)
        inception = SimpleNamespace(public_key="anchorKey")
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
            new=AsyncMock(return_value=inception),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=None),
        ):
            self.assertEqual(
                await resolve_anchor_public_key(mongo, ANCHOR), "anchorKey"
            )

    async def test_invalid_anchor_rejected(self):
        mongo = self._mongo(None)
        with self.assertRaises(TrustAnchorError):
            await resolve_anchor_public_key(mongo, "")

    async def test_missing_transaction_rejected(self):
        mongo = self._mongo(None)
        with self.assertRaises(TrustAnchorError):
            await resolve_anchor_public_key(mongo, ANCHOR)

    async def test_non_identity_relationship_rejected(self):
        mongo = self._mongo(self._doc(relationship={"credential": {}}))
        with self.assertRaises(TrustAnchorError):
            await resolve_anchor_public_key(mongo, ANCHOR)

    async def test_missing_public_key_rejected(self):
        mongo = self._mongo(self._doc(public_key=None))
        with self.assertRaises(TrustAnchorError):
            await resolve_anchor_public_key(mongo, ANCHOR)

    async def test_missing_kel_rejected(self):
        mongo = self._mongo(self._doc())
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
            new=AsyncMock(return_value=None),
        ):
            with self.assertRaises(TrustAnchorError):
                await resolve_anchor_public_key(mongo, ANCHOR)

    async def test_tip_without_public_key_rejected(self):
        mongo = self._mongo(self._doc())
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
            new=AsyncMock(return_value=SimpleNamespace(public_key="anchorKey")),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=SimpleNamespace(public_key=None)),
        ):
            with self.assertRaises(TrustAnchorError):
                await resolve_anchor_public_key(mongo, ANCHOR)


if __name__ == "__main__":
    unittest.main()
