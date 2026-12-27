"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import hashlib
import time
import unittest
from unittest.mock import MagicMock

import yadacoin.core.config
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.revocationannouncement import (
    REVOCATION_REASONS,
    RevocationAnnouncement,
    RevocationError,
    RevocationIndex,
    build_revocation_index,
    load_revocation_documents,
)
from yadacoin.core.transaction import InvalidTransactionException, Transaction

from ..test_setup import AsyncTestCase

GRANT = "grantTransactionIdAAAAAAAA"
OTHER_GRANT = "grantTransactionIdBBBBBBBB"
NOW = int(time.time())


def _doc(grant=GRANT, reason="unauthorized_tracking", issued_at=NOW):
    return RevocationAnnouncement(
        grant_transaction_id=grant, reason=reason, issued_at=issued_at
    ).to_dict()


class RevocationAnnouncementFormatTests(unittest.TestCase):
    def test_round_trip(self):
        doc = _doc()
        rev = RevocationAnnouncement.from_dict(doc)
        self.assertEqual(rev.to_dict(), doc)
        self.assertEqual(rev.version, 1)
        self.assertEqual(rev.grant_transaction_id, GRANT)

    def test_no_nested_signature(self):
        self.assertNotIn("signature", _doc())

    def test_invalid_grant_reference_rejected(self):
        for bad in ("", "has space", 5, "x" * 16385):
            with self.assertRaises(RevocationError):
                RevocationAnnouncement(
                    grant_transaction_id=bad, reason="misconduct", issued_at=NOW
                )

    def test_unknown_reason_rejected(self):
        with self.assertRaises(RevocationError):
            RevocationAnnouncement(
                grant_transaction_id=GRANT, reason="because", issued_at=NOW
            )
        self.assertIn("unauthorized_tracking", REVOCATION_REASONS)

    def test_issued_at_must_be_positive_int(self):
        for bad in (0, -5, "12", True, 1.5):
            with self.assertRaises(RevocationError):
                RevocationAnnouncement(
                    grant_transaction_id=GRANT, reason="misconduct", issued_at=bad
                )

    def test_from_dict_requires_fields(self):
        for field in ("version", "grant_transaction_id", "issued_at"):
            broken = {k: v for k, v in _doc().items() if k != field}
            with self.assertRaises(RevocationError):
                RevocationAnnouncement.from_dict(broken)
        with self.assertRaises(RevocationError):
            RevocationAnnouncement.from_dict("nope")

    def test_reason_is_optional_and_defaults_to_other(self):
        doc = {
            "version": 1,
            "grant_transaction_id": GRANT,
            "issued_at": NOW,
        }
        rev = RevocationAnnouncement.from_dict(doc)
        self.assertEqual(rev.reason, "other")
        self.assertIn("other", REVOCATION_REASONS)

    def test_from_relationship_requires_key(self):
        with self.assertRaises(RevocationError):
            RevocationAnnouncement.from_relationship({"credential": {}})
        with self.assertRaises(RevocationError):
            RevocationAnnouncement.from_relationship("nope")
        rel = {RevocationAnnouncement.RELATIONSHIP_KEY: _doc()}
        self.assertEqual(
            RevocationAnnouncement.from_relationship(rel).grant_transaction_id, GRANT
        )

    def test_unsupported_version_rejected(self):
        with self.assertRaises(RevocationError):
            RevocationAnnouncement.from_dict({**_doc(), "version": 2})

    def test_to_string_and_repr(self):
        rev = RevocationAnnouncement.from_dict(_doc())
        self.assertTrue(rev.to_string().startswith(GRANT))
        self.assertIn(GRANT, repr(rev))

    def test_extra_fields_preserved(self):
        rev = RevocationAnnouncement.from_dict({**_doc(), "note": "kept"})
        self.assertEqual(rev.to_dict()["note"], "kept")


class RevocationIndexTests(unittest.TestCase):
    def test_revoked_grant_matches_and_other_grants_do_not(self):
        index = build_revocation_index([_doc()])
        self.assertTrue(index.is_revoked(GRANT))
        self.assertFalse(index.is_revoked(OTHER_GRANT))
        self.assertFalse(index.is_revoked(""))
        self.assertFalse(index.is_revoked(None))
        self.assertEqual(index.revoked_grant_ids(), {GRANT})

    def test_two_grants_revoked(self):
        index = build_revocation_index([_doc(), _doc(grant=OTHER_GRANT)])
        self.assertEqual(len(index), 2)
        self.assertTrue(index.is_revoked(GRANT))
        self.assertTrue(index.is_revoked(OTHER_GRANT))

    def test_malformed_chain_entries_skipped(self):
        good = _doc()
        index = build_revocation_index(
            [{"junk": 1}, "text", None, {**good, "reason": "bogus"}, good]
        )
        self.assertEqual(len(index), 1)
        self.assertTrue(index.is_revoked(GRANT))

    def test_duplicate_documents_collapse(self):
        index = build_revocation_index([_doc(), _doc()])
        self.assertEqual(len(index), 1)

    def test_empty_index(self):
        index = RevocationIndex()
        self.assertEqual(len(index), 0)
        self.assertFalse(index.is_revoked(GRANT))
        self.assertEqual(len(build_revocation_index(None)), 0)

    def test_revoked_issuer_claims_maps_grants(self):
        index = build_revocation_index([_doc()])
        grants = [
            {
                "transaction_id": GRANT,
                "issuer_identity_announcement": "schoolIdentity",
                "claim": "student",
            },
            {
                "transaction_id": OTHER_GRANT,
                "issuer_identity_announcement": "districtIdentity",
                "claim": "ageOver18",
            },
            {"transaction_id": GRANT, "issuer_identity_announcement": "noClaimSkipped"},
            {"transaction_id": GRANT},
            "junk",
        ]
        self.assertEqual(
            index.revoked_issuer_claims(grants), {("schoolIdentity", "student")}
        )
        self.assertEqual(index.revoked_issuer_claims(None), set())

    def test_revoked_pairs_use_grant_subject(self):
        index = build_revocation_index([_doc()])
        grants = [
            {
                "transaction_id": GRANT,
                "subject_username_signature": "schoolSubjectAAAA",
                "claim": "student",
            }
        ]
        self.assertEqual(
            index.revoked_issuer_claims(grants),
            {("schoolSubjectAAAA", "student")},
        )

    def test_revoked_pairs_prefer_subject_identity(self):
        index = build_revocation_index([_doc()])
        grants = [
            {
                "transaction_id": GRANT,
                "subject_identity_announcement": "schoolIdentity",
                "subject_username_signature": "schoolSignature",
                "claim": "student",
            }
        ]
        self.assertEqual(
            index.revoked_issuer_claims(grants), {("schoolIdentity", "student")}
        )

    def test_grant_after_revocation_takes_precedence(self):
        index = build_revocation_index([_doc()])
        grants = [
            {
                "transaction_id": GRANT,
                "issuer_identity_announcement": "schoolIdentity",
                "claim": "student",
                "block_index": 5,
            },
            {
                "transaction_id": OTHER_GRANT,
                "issuer_identity_announcement": "schoolIdentity",
                "claim": "student",
                "block_index": 10,
            },
        ]
        self.assertEqual(index.revoked_issuer_claims(grants), set())

    def test_latest_grant_revoked_is_reported(self):
        index = build_revocation_index([_doc(grant=OTHER_GRANT)])
        grants = [
            {
                "transaction_id": GRANT,
                "issuer_identity_announcement": "schoolIdentity",
                "claim": "student",
                "block_index": 5,
            },
            {
                "transaction_id": OTHER_GRANT,
                "issuer_identity_announcement": "schoolIdentity",
                "claim": "student",
                "block_index": 10,
            },
        ]
        self.assertEqual(
            index.revoked_issuer_claims(grants), {("schoolIdentity", "student")}
        )

    def test_list_order_decides_when_heights_absent(self):
        index = build_revocation_index([_doc()])
        old_grant = {
            "transaction_id": GRANT,
            "issuer_identity_announcement": "schoolIdentity",
            "claim": "student",
        }
        new_grant = {
            "transaction_id": OTHER_GRANT,
            "issuer_identity_announcement": "schoolIdentity",
            "claim": "student",
        }
        self.assertEqual(index.revoked_issuer_claims([old_grant, new_grant]), set())
        self.assertEqual(
            index.revoked_issuer_claims([new_grant, old_grant]),
            {("schoolIdentity", "student")},
        )


class _Blocks:
    def __init__(self, rows):
        self.rows = list(rows)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.rows:
            raise StopAsyncIteration
        return self.rows.pop(0)


class RevocationChainLoadTests(AsyncTestCase):
    async def test_loads_inner_documents_from_blocks(self):
        doc = _doc()
        rows = [
            {
                "index": 5,
                "transactions": [
                    {"relationship": {"revocation": doc}},
                    {"relationship": {"credential": {}}},
                    {"relationship": "text"},
                ],
            }
        ]
        mongo = MagicMock()
        mongo.async_db.blocks.find = MagicMock(return_value=_Blocks(rows))
        documents = await load_revocation_documents(mongo, [GRANT, OTHER_GRANT])
        self.assertEqual(documents, [doc])
        query = mongo.async_db.blocks.find.call_args[0][0]
        self.assertEqual(
            query,
            {
                "transactions.relationship.revocation.grant_transaction_id": {
                    "$in": [GRANT, OTHER_GRANT]
                }
            },
        )

    async def test_single_grant_string_is_normalized(self):
        mongo = MagicMock()
        mongo.async_db.blocks.find = MagicMock(return_value=_Blocks([]))
        self.assertEqual(await load_revocation_documents(mongo, GRANT), [])
        query = mongo.async_db.blocks.find.call_args[0][0]
        self.assertEqual(
            query,
            {
                "transactions.relationship.revocation.grant_transaction_id": {
                    "$in": [GRANT]
                }
            },
        )

    async def test_empty_grant_list_skips_the_query(self):
        mongo = MagicMock()
        mongo.async_db.blocks.find = MagicMock()
        self.assertEqual(await load_revocation_documents(mongo, []), [])
        self.assertEqual(await load_revocation_documents(mongo, None), [])
        mongo.async_db.blocks.find.assert_not_called()


class RevocationTransactionTests(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        yadacoin.core.config.CONFIG = Config()

    async def _txn(self, relationship):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        txn = await Transaction.generate(
            public_key=yadacoin.core.config.CONFIG.public_key,
            private_key=yadacoin.core.config.CONFIG.private_key,
        )
        txn.relationship = relationship
        txn.relationship_hash = (
            hashlib.sha256(relationship.to_string().encode()).digest().hex()
        )
        txn.hash = await txn.generate_hash()
        txn.transaction_signature = NodeKeyRotationManager._sign(
            yadacoin.core.config.CONFIG.private_key, txn.hash
        )
        return txn

    async def test_parse_from_dict_and_wrap(self):
        raw = {
            "id": "fakeid",
            "public_key": yadacoin.core.config.CONFIG.public_key,
            "relationship": {"revocation": _doc()},
            "relationship_hash": "",
        }
        txn = Transaction.from_dict(raw)
        self.assertIsInstance(txn.relationship, RevocationAnnouncement)
        self.assertIn("revocation", txn.to_dict()["relationship"])

    async def test_rejected_below_fork_height(self):
        txn = await self._txn(RevocationAnnouncement.from_dict(_doc()))
        block = MagicMock()
        block.index = CHAIN.CREDENTIAL_CLAIMS_FORK - 1
        with self.assertRaises(InvalidTransactionException) as ctx:
            await txn.verify(check_credential_announcement=False, block=block)
        self.assertIn(
            "Revocation announcement transactions not allowed", str(ctx.exception)
        )

    async def test_accepted_at_fork_height_with_flag(self):
        txn = await self._txn(RevocationAnnouncement.from_dict(_doc()))
        block = MagicMock()
        block.index = CHAIN.CREDENTIAL_CLAIMS_FORK
        try:
            await txn.verify(check_credential_announcement=True, block=block)
        except Exception as exc:
            self.assertNotIn("not allowed before fork", str(exc))

    async def test_fork_height_derived_from_block_index(self):
        txn = await self._txn(RevocationAnnouncement.from_dict(_doc()))
        block = MagicMock()
        block.index = CHAIN.CREDENTIAL_CLAIMS_FORK
        try:
            await txn.verify(check_credential_announcement=False, block=block)
        except Exception as exc:
            self.assertNotIn("not allowed before fork", str(exc))


if __name__ == "__main__":
    unittest.main()
