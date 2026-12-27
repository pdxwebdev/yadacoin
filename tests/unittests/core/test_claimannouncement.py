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
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from coincurve import PrivateKey

import yadacoin.core.config
from yadacoin.core.chain import CHAIN
from yadacoin.core.claimannouncement import ClaimAnnouncement, ClaimAnnouncementError
from yadacoin.core.config import Config
from yadacoin.core.credentialannouncement import CredentialAnnouncement, did_for
from yadacoin.core.revocationannouncement import RevocationAnnouncement
from yadacoin.core.transaction import InvalidTransactionException, Transaction

from ..test_setup import AsyncTestCase
from .test_credentialannouncement import generate_proof

SUBJECT = "subjectUsernameSignatureAAAA"
ISSUER = "issuerUsernameSignatureBBBB"
CLAIM_TXN = "claimTxnIdCCCCCCCCCCCCCCCC"
NOW = int(time.time())


def _fields(**overrides):
    values = {
        "claim_id": "student",
        "claim_version": 1,
        "description": "The holder is currently enrolled at the issuing school.",
        "fields": ["student", "schoolId", "status"],
        "issued_at": NOW,
    }
    values.update(overrides)
    return values


def _doc(**overrides):
    return ClaimAnnouncement(**_fields(**overrides)).to_dict()


def _credential(
    claim_transaction_id=CLAIM_TXN,
    claim="student",
    version=2,
    subject_identity_announcement=None,
    expires=NOW + 3600,
):
    proof = generate_proof("11" * 32, prev_key_hash=SUBJECT)
    vc = {
        "@context": ["https://www.w3.org/ns/credentials/v2"],
        "type": ["VerifiableCredential", "StudentCredential"],
        "issuer": did_for(ISSUER),
        "credentialSubject": {"id": did_for(SUBJECT), "schoolId": "SCH-1"},
        "expires": NOW + 3600,
        "proof": proof,
    }
    return CredentialAnnouncement(
        subject_username_signature=SUBJECT,
        claim=claim,
        expires=expires,
        vc=vc,
        subject_identity_announcement=subject_identity_announcement,
        claim_transaction_id=claim_transaction_id,
        version=version,
    )


class ClaimAnnouncementFormatTests(unittest.TestCase):
    def test_round_trip(self):
        doc = _doc()
        self.assertEqual(ClaimAnnouncement.from_dict(doc).to_dict(), doc)

    def test_no_nested_signature_publisher_alias_or_disclosure(self):
        doc = _doc()
        for field in (
            "signature",
            "publisher_username_signature",
            "aliases",
            "disclosure",
        ):
            self.assertNotIn(field, doc)

    def test_validation_rejects_bad_fields(self):
        bad_values = {
            "claim_id": "has-dash",
            "claim_version": 0,
            "description": "",
            "fields": ["a", "a"],
            "issued_at": 0,
        }
        for key, value in bad_values.items():
            with self.assertRaises(ClaimAnnouncementError, msg=key):
                ClaimAnnouncement(**_fields(**{key: value}))

    def test_claim_version_and_time_must_be_ints(self):
        for key in ("claim_version", "issued_at"):
            with self.assertRaises(ClaimAnnouncementError):
                ClaimAnnouncement(**_fields(**{key: True}))
            with self.assertRaises(ClaimAnnouncementError):
                ClaimAnnouncement(**_fields(**{key: 1.5}))

    def test_fields_must_be_strings(self):
        for bad in ("student", [""], [5]):
            with self.assertRaises(ClaimAnnouncementError):
                ClaimAnnouncement(**_fields(fields=bad))

    def test_delegator_claim_round_trip(self):
        doc = _doc(
            claim_id="studentIssuer",
            description="May issue the student claim.",
            fields=[],
            delegates=["claimTxnStudent", "claimTxnAlumni"],
        )
        ann = ClaimAnnouncement.from_dict(doc)
        self.assertEqual(ann.to_dict(), doc)
        self.assertTrue(ann.delegates_claim("claimTxnStudent"))
        self.assertFalse(ann.delegates_claim("claimTxnOther"))
        self.assertIn("claimTxnStudent", ann.to_string())

    def test_blank_or_empty_delegates_is_not_delegating(self):
        for blank in (None, [], ""):
            ann = ClaimAnnouncement(**_fields(delegates=blank))
            self.assertIsNone(ann.delegates)
            self.assertNotIn("delegates", ann.to_dict())
            self.assertFalse(ann.delegates_claim("claimTxnStudent"))

    def test_invalid_delegates_rejected(self):
        for bad in ("claimTxn", ["claimTxn", "claimTxn"], [""], [5], ["has space"]):
            with self.assertRaises(ClaimAnnouncementError):
                ClaimAnnouncement(**_fields(delegates=bad, claim_id="studentIssuer"))

    def test_from_dict_requires_fields(self):
        for field in (
            "claim_id",
            "claim_version",
            "description",
            "fields",
            "issued_at",
        ):
            broken = {k: v for k, v in _doc().items() if k != field}
            with self.assertRaises(ClaimAnnouncementError):
                ClaimAnnouncement.from_dict(broken)
        with self.assertRaises(ClaimAnnouncementError):
            ClaimAnnouncement.from_dict("nope")

    def test_from_relationship_requires_key(self):
        with self.assertRaises(ClaimAnnouncementError):
            ClaimAnnouncement.from_relationship({"credential": {}})
        with self.assertRaises(ClaimAnnouncementError):
            ClaimAnnouncement.from_relationship("nope")
        rel = {ClaimAnnouncement.RELATIONSHIP_KEY: _doc()}
        self.assertEqual(ClaimAnnouncement.from_relationship(rel).claim_id, "student")

    def test_repr_and_extra_fields(self):
        ann = ClaimAnnouncement.from_dict({**_doc(), "note": "kept"})
        self.assertEqual(ann.to_dict()["note"], "kept")
        self.assertIn("student", repr(ann))


class CredentialVersionTests(unittest.TestCase):
    def test_v1_has_no_reference_and_keeps_wire_format(self):
        cred = _credential(claim_transaction_id=None, version=1)
        self.assertNotIn("version", cred.to_dict())
        self.assertNotIn("claim_transaction_id", cred.to_dict())
        self.assertFalse(cred.to_string().endswith(CLAIM_TXN))

    def test_v1_rejects_reference(self):
        with self.assertRaises(ValueError):
            _credential(claim_transaction_id=CLAIM_TXN, version=1)

    def test_v2_requires_reference(self):
        for bad in (None, ""):
            with self.assertRaises(ValueError):
                _credential(claim_transaction_id=bad, version=2)

    def test_unknown_or_bool_version_rejected(self):
        for bad in (0, 3, True):
            with self.assertRaises(ValueError):
                _credential(claim_transaction_id=None, version=bad)

    def test_v2_round_trip_serialises_version_and_reference(self):
        cred = _credential()
        data = cred.to_dict()
        self.assertEqual(data["version"], 2)
        self.assertEqual(data["claim_transaction_id"], CLAIM_TXN)
        restored = CredentialAnnouncement.from_dict(data)
        self.assertEqual(restored.version, 2)
        self.assertEqual(restored.claim_transaction_id, CLAIM_TXN)

    def test_subject_identity_announcement_round_trips(self):
        cred = _credential(subject_identity_announcement="schoolIdentityTxn")
        self.assertIn("schoolIdentityTxn", cred.to_string())
        data = cred.to_dict()
        self.assertEqual(data["subject_identity_announcement"], "schoolIdentityTxn")
        self.assertEqual(
            CredentialAnnouncement.from_dict(data).subject_identity_announcement,
            "schoolIdentityTxn",
        )

    def test_subject_identity_announcement_only_on_v2(self):
        with self.assertRaises(ValueError):
            _credential(
                claim_transaction_id=None,
                version=1,
                subject_identity_announcement="schoolIdentityTxn",
            )

    def test_subject_identity_announcement_validated(self):
        for bad in ("", "has space", 5, "x" * 257):
            with self.assertRaises(ValueError):
                _credential(subject_identity_announcement=bad)

    def test_v2_preimage_commits_to_version_and_reference(self):
        self.assertIn("2" + CLAIM_TXN, _credential().to_string())

    def test_v2_preimage_commits_to_full_vc_body(self):
        cred = _credential()
        preimage = cred.to_string()
        self.assertTrue(preimage.endswith(cred.vc_commitment()))
        cred.vc["credentialSubject"]["schoolId"] = "SCH-2"
        self.assertNotEqual(cred.to_string(), preimage)

    def test_vc_commitment_is_order_insensitive(self):
        import copy

        first = _credential()
        second = _credential()
        second.vc = copy.deepcopy(first.vc)
        second.vc = dict(reversed(list(second.vc.items())))
        self.assertEqual(first.vc_commitment(), second.vc_commitment())

    def test_expiry_and_vc_are_validated(self):
        vc = {"proof": {"commitment": "02", "R": "02", "s": "00"}}
        for expires, vc_value in ((0, vc), (-1, vc), (NOW + 1, {})):
            with self.assertRaises(ValueError):
                CredentialAnnouncement(
                    subject_username_signature=SUBJECT,
                    claim="student",
                    expires=expires,
                    vc=vc_value,
                    claim_transaction_id=CLAIM_TXN,
                    version=2,
                )

    def test_legacy_identity_announcement_must_be_non_empty(self):
        for bad in ("", 5):
            with self.assertRaises(ValueError):
                CredentialAnnouncement(
                    subject_username_signature=SUBJECT,
                    claim="student",
                    expires=NOW + 3600,
                    vc={"proof": {"commitment": "02", "R": "02", "s": "00"}},
                    issuer_identity_announcement=bad,
                    version=1,
                )

    def test_v1_from_dict_round_trip(self):
        data = _credential(claim_transaction_id=None, version=1).to_dict()
        restored = CredentialAnnouncement.from_dict(data)
        self.assertEqual(restored.version, 1)
        self.assertIsNone(restored.claim_transaction_id)


class CredentialLegacyV1Tests(unittest.TestCase):
    def _legacy(self, issuer="legacyIssuerSignatureZZZZ"):
        proof = generate_proof("11" * 32, prev_key_hash=SUBJECT)
        vc = {
            "@context": ["https://www.w3.org/ns/credentials/v2"],
            "type": ["VerifiableCredential", "StudentCredential"],
            "issuer": did_for(issuer or ISSUER),
            "credentialSubject": {"id": did_for(SUBJECT), "student": True},
            "expires": NOW + 3600,
            "proof": proof,
        }
        return CredentialAnnouncement(
            subject_username_signature=SUBJECT,
            issuer_identity_announcement="identityTxnDDDD",
            claim="student",
            expires=NOW + 3600,
            vc=vc,
            issuer_username_signature=issuer,
            version=1,
        )

    def test_legacy_issuer_is_preserved_and_round_trips(self):
        cred = self._legacy()
        data = cred.to_dict()
        self.assertEqual(data["issuer_username_signature"], "legacyIssuerSignatureZZZZ")
        restored = CredentialAnnouncement.from_dict(data)
        self.assertEqual(restored.to_dict(), data)

    def test_legacy_preimage_matches_historical_formula(self):
        cred = self._legacy()
        proof = cred.vc["proof"]
        expected = (
            SUBJECT
            + "legacyIssuerSignatureZZZZ"
            + "identityTxnDDDD"
            + "student"
            + str(NOW + 3600)
            + proof["commitment"]
            + proof["R"]
            + proof["s"]
        )
        self.assertEqual(cred.to_string(), expected)

    def test_v2_rejects_legacy_issuer(self):
        with self.assertRaises(ValueError):
            CredentialAnnouncement(
                subject_username_signature=SUBJECT,
                issuer_identity_announcement="identityTxnDDDD",
                claim="student",
                expires=NOW + 3600,
                vc={"proof": {"commitment": "02", "R": "02", "s": "00"}},
                issuer_username_signature="legacy",
                claim_transaction_id="claimTxn",
                version=2,
            )

    def test_v2_rejects_identity_announcement_field(self):
        with self.assertRaises(ValueError):
            CredentialAnnouncement(
                subject_username_signature=SUBJECT,
                claim="student",
                expires=NOW + 3600,
                vc={"proof": {"commitment": "02", "R": "02", "s": "00"}},
                issuer_identity_announcement="identityTxnDDDD",
                claim_transaction_id="claimTxn",
                version=2,
            )

    def test_legacy_issuer_must_be_non_empty_string(self):
        for bad in ("", 5):
            with self.assertRaises(ValueError):
                self._legacy(issuer=bad)


class ClaimAnnouncementTransactionTests(AsyncTestCase):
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

    async def test_parse_from_dict(self):
        raw = {
            "id": "fakeid",
            "public_key": yadacoin.core.config.CONFIG.public_key,
            "relationship": {"claim": _doc()},
            "relationship_hash": "",
        }
        txn = Transaction.from_dict(raw)
        self.assertIsInstance(txn.relationship, ClaimAnnouncement)
        self.assertIn("claim", txn.to_dict()["relationship"])

    async def test_fork_height_gate(self):
        rel = ClaimAnnouncement.from_dict(_doc())
        txn = await self._txn(rel)
        block = MagicMock()
        block.index = CHAIN.CREDENTIAL_ANNOUNCEMENT_FORK - 1
        with self.assertRaises(InvalidTransactionException) as ctx:
            await txn.verify(check_credential_announcement=False, block=block)
        self.assertIn("Claim announcement transactions not allowed", str(ctx.exception))

    async def test_accepted_once_fork_active(self):
        rel = ClaimAnnouncement.from_dict(_doc())
        txn = await self._txn(rel)
        block = MagicMock()
        block.index = CHAIN.CREDENTIAL_CLAIMS_FORK
        try:
            await txn.verify(check_credential_announcement=False, block=block)
        except Exception as exc:
            self.assertNotIn("not allowed before fork", str(exc))


class _Cursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.docs:
            raise StopAsyncIteration
        return self.docs.pop(0)


def _prior_grant_row(grant_id="oldGrantId", index=5, expires=NOW + 3600):
    return {
        "index": index,
        "transactions": [
            {
                "id": grant_id,
                "relationship": {"credential": _credential(expires=expires).to_dict()},
            }
        ],
    }


def _revocation_row(grant_id="oldGrantId", index=6):
    return {
        "index": index,
        "transactions": [
            {
                "id": "revocationTxnId",
                "relationship": {
                    "revocation": {
                        "version": 1,
                        "grant_transaction_id": grant_id,
                        "reason": "misconduct",
                        "issued_at": NOW,
                    }
                },
            }
        ],
    }


class RevokedIssuancePrecedenceTests(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        yadacoin.core.config.CONFIG = Config()

    def _txn(self, cursor_rows):
        txn = Transaction()
        txn.relationship = _credential()
        txn.transaction_signature = "newGrantSig"
        txn.config = MagicMock()
        txn.config.mongo.async_db.blocks.find = MagicMock(
            side_effect=[_Cursor(rows) for rows in cursor_rows]
        )
        txn.config.mongo.async_db.miner_transactions.find_one = MagicMock()
        return txn

    async def test_reissue_after_revocation_is_allowed(self):
        txn = self._txn([[_prior_grant_row()], [_revocation_row()]])
        await txn.assert_unique_credential_issuance(block_index=10, use_mempool=False)

    async def test_reissue_without_revocation_is_rejected(self):
        txn = self._txn([[_prior_grant_row()], []])
        with self.assertRaises(InvalidTransactionException) as ctx:
            await txn.assert_unique_credential_issuance(
                block_index=10, use_mempool=False
            )
        self.assertIn("Duplicate credential issuance", str(ctx.exception))

    async def test_revocation_in_candidate_chain_allows_reissue(self):
        prior = Transaction()
        prior.transaction_signature = "oldGrantId"
        prior.relationship = _credential()
        revocation = Transaction()
        revocation.transaction_signature = "revocationTxnId"
        revocation.relationship = RevocationAnnouncement.from_dict(
            {
                "version": 1,
                "grant_transaction_id": "oldGrantId",
                "reason": "misconduct",
                "issued_at": NOW,
            }
        )
        extra_blocks = [
            MagicMock(index=5, transactions=[prior]),
            MagicMock(index=6, transactions=[revocation]),
        ]
        txn = self._txn([[], []])
        await txn.assert_unique_credential_issuance(
            block_index=10, extra_blocks=extra_blocks, use_mempool=False
        )

    async def test_reissue_after_expiry_is_allowed(self):
        txn = self._txn([[_prior_grant_row(expires=NOW - 10)], []])
        await txn.assert_unique_credential_issuance(
            block_index=10, use_mempool=False, now=NOW
        )

    async def test_reissue_before_expiry_is_rejected(self):
        txn = self._txn([[_prior_grant_row(expires=NOW + 3600)], []])
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_unique_credential_issuance(
                block_index=10, use_mempool=False, now=NOW
            )

    async def test_expired_prior_in_candidate_block_allowed(self):
        prior = Transaction()
        prior.transaction_signature = "oldGrantId"
        prior.relationship = _credential(expires=NOW - 10)
        extra_blocks = [MagicMock(index=5, transactions=[prior])]
        txn = self._txn([[], []])
        await txn.assert_unique_credential_issuance(
            block_index=10,
            extra_blocks=extra_blocks,
            use_mempool=False,
            now=NOW,
        )

    def test_expiry_helper(self):
        self.assertEqual(
            Transaction._credential_expiry({"credential": {"expires": NOW}}), NOW
        )
        self.assertIsNone(
            Transaction._credential_expiry({"credential": {"expires": 0}})
        )
        self.assertIsNone(Transaction._credential_expiry({"credential": {}}))
        self.assertIsNone(Transaction._credential_expiry("nope"))
        self.assertTrue(
            Transaction._credential_expired({"credential": {"expires": NOW}}, NOW)
        )
        self.assertFalse(
            Transaction._credential_expired({"credential": {"expires": NOW + 1}}, NOW)
        )

    async def test_same_block_duplicate_still_rejected(self):
        duplicate = MagicMock()
        duplicate.transaction_signature = "otherSig"
        duplicate.relationship = _credential()
        txn = self._txn([[], []])
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_unique_credential_issuance(
                block_index=10, batch_txns=[duplicate], use_mempool=False
            )


def _pubkey(seed):
    return PrivateKey(hashlib.sha256(seed.encode()).digest()).public_key.format().hex()


def _txn_with(relationship, public_key="", signature="sig", rows=None):
    txn = Transaction()
    txn.relationship = relationship
    txn.public_key = public_key
    txn.transaction_signature = signature
    txn.config = MagicMock()
    txn.config.mongo.async_db.blocks.find = MagicMock(return_value=_Cursor(rows or []))
    return txn


class ClaimChainChecksTests(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        yadacoin.core.config.CONFIG = Config()

    def _patch_inception(self):
        return patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
            new=AsyncMock(return_value=None),
        )

    async def test_duplicate_claim_from_same_publisher_rejected(self):
        publisher = _pubkey("publisher")
        incoming = _txn_with(ClaimAnnouncement.from_dict(_doc()), publisher)
        duplicate = _txn_with(
            ClaimAnnouncement.from_dict(_doc()), publisher, signature="other"
        )
        with self._patch_inception():
            with self.assertRaises(InvalidTransactionException):
                await incoming.assert_unique_claim(batch_txns=[duplicate])

    async def test_same_claim_from_other_publisher_allowed(self):
        incoming = _txn_with(ClaimAnnouncement.from_dict(_doc()), _pubkey("one"))
        other = _txn_with(
            ClaimAnnouncement.from_dict(_doc()), _pubkey("two"), signature="other"
        )
        with self._patch_inception():
            await incoming.assert_unique_claim(batch_txns=[other])

    async def test_other_claim_version_allowed(self):
        incoming = _txn_with(ClaimAnnouncement.from_dict(_doc()), _pubkey("one"))
        other = _txn_with(
            ClaimAnnouncement.from_dict(_doc(claim_version=2)),
            _pubkey("one"),
            signature="other",
        )
        with self._patch_inception():
            await incoming.assert_unique_claim(batch_txns=[other])

    async def test_confirmed_claim_duplicate_rejected(self):
        publisher = _pubkey("publisher")
        incoming = _txn_with(ClaimAnnouncement.from_dict(_doc()), publisher)
        row = {
            "index": 4,
            "transactions": [
                {
                    "id": "oldClaim",
                    "public_key": publisher,
                    "relationship": {"claim": _doc()},
                }
            ],
        }
        incoming.config.mongo.async_db.blocks.find = MagicMock(
            return_value=_Cursor([row])
        )
        with self._patch_inception():
            with self.assertRaises(InvalidTransactionException):
                await incoming.assert_unique_claim(block_index=10)

    async def test_missing_delegate_rejected(self):
        txn = _txn_with(
            ClaimAnnouncement.from_dict(
                _doc(claim_id="studentIssuer", fields=[], delegates=["missingClaim"])
            )
        )
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_delegate_references(block_index=10)

    async def test_delegate_in_same_block_allowed(self):
        txn = _txn_with(
            ClaimAnnouncement.from_dict(
                _doc(claim_id="studentIssuer", fields=[], delegates=["claimA"])
            )
        )
        delegate = _txn_with({"claim": _doc()}, signature="claimA")
        await txn.assert_delegate_references(block_index=10, batch_txns=[delegate])

    async def test_delegate_non_claim_rejected(self):
        txn = _txn_with(
            ClaimAnnouncement.from_dict(
                _doc(claim_id="studentIssuer", fields=[], delegates=["claimA"])
            )
        )
        not_a_claim = _txn_with({"credential": {}}, signature="claimA")
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_delegate_references(
                block_index=10, batch_txns=[not_a_claim]
            )

    async def test_confirmed_delegate_allowed(self):
        txn = _txn_with(
            ClaimAnnouncement.from_dict(
                _doc(claim_id="studentIssuer", fields=[], delegates=["claimA"])
            )
        )
        row = {
            "index": 3,
            "transactions": [{"id": "claimA", "relationship": {"claim": _doc()}}],
        }
        txn.config.mongo.async_db.blocks.find = MagicMock(return_value=_Cursor([row]))
        await txn.assert_delegate_references(block_index=10)

    async def test_revocation_must_be_signed_by_grant_issuer(self):
        root = _pubkey("root")
        revocation = _txn_with(
            RevocationAnnouncement(
                grant_transaction_id="grantA", reason="misconduct", issued_at=NOW
            ),
            root,
        )
        grant = _txn_with(
            {"credential": _credential().to_dict()}, root, signature="grantA"
        )
        with self._patch_inception():
            await revocation.assert_revocation_issuer(
                block_index=10, batch_txns=[grant]
            )

    async def test_revocation_from_other_signer_rejected(self):
        revocation = _txn_with(
            RevocationAnnouncement(
                grant_transaction_id="grantA", reason="misconduct", issued_at=NOW
            ),
            _pubkey("attacker"),
        )
        grant = _txn_with(
            {"credential": _credential().to_dict()},
            _pubkey("root"),
            signature="grantA",
        )
        with self._patch_inception():
            with self.assertRaises(InvalidTransactionException):
                await revocation.assert_revocation_issuer(
                    block_index=10, batch_txns=[grant]
                )

    async def test_revocation_without_grant_rejected(self):
        revocation = _txn_with(
            RevocationAnnouncement(
                grant_transaction_id="missing", reason="misconduct", issued_at=NOW
            ),
            _pubkey("root"),
        )
        with self.assertRaises(InvalidTransactionException):
            await revocation.assert_revocation_issuer(block_index=10)

    async def test_revocation_of_branch_announcement_allowed(self):
        root = _pubkey("root")
        revocation = _txn_with(
            RevocationAnnouncement(
                grant_transaction_id="branchA", reason="key_compromise", issued_at=NOW
            ),
            root,
        )
        branch = _txn_with(
            {
                "branch": {
                    "prerotated_key_hash": "Kp0",
                    "twice_prerotated_key_hash": "Kp1",
                }
            },
            root,
            signature="branchA",
        )
        with self._patch_inception():
            await revocation.assert_revocation_issuer(
                block_index=10, batch_txns=[branch]
            )

    async def test_revocation_of_branch_from_other_identity_rejected(self):
        revocation = _txn_with(
            RevocationAnnouncement(
                grant_transaction_id="branchA", reason="key_compromise", issued_at=NOW
            ),
            _pubkey("attacker"),
        )
        branch = _txn_with(
            {
                "branch": {
                    "prerotated_key_hash": "Kp0",
                    "twice_prerotated_key_hash": "Kp1",
                }
            },
            _pubkey("root"),
            signature="branchA",
        )
        with self._patch_inception():
            with self.assertRaises(InvalidTransactionException):
                await revocation.assert_revocation_issuer(
                    block_index=10, batch_txns=[branch]
                )

    async def test_revocation_of_non_branch_reference_rejected(self):
        root = _pubkey("root")
        revocation = _txn_with(
            RevocationAnnouncement(
                grant_transaction_id="rotA", reason="key_compromise", issued_at=NOW
            ),
            root,
        )
        main_rotation = _txn_with({}, root, signature="rotA")
        with self._patch_inception():
            with self.assertRaises(InvalidTransactionException):
                await revocation.assert_revocation_issuer(
                    block_index=10, batch_txns=[main_rotation]
                )

    async def test_revocation_of_nested_branch_by_main_identity_allowed(self):
        main_key = _pubkey("main")
        branch_key = _pubkey("branch")
        revocation = _txn_with(
            RevocationAnnouncement(
                grant_transaction_id="nestedBranch", reason="key_compromise", issued_at=NOW
            ),
            main_key,
        )
        branch = _txn_with(
            {
                "branch": {
                    "prerotated_key_hash": "KpChild",
                    "twice_prerotated_key_hash": "KpChildNext",
                }
            },
            branch_key,
            signature="nestedBranch",
        )

        async def _same_inception(*args, **kwargs):
            return types.SimpleNamespace(inception_public_key_hash="Inc1")

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
            new=AsyncMock(side_effect=_same_inception),
        ):
            await revocation.assert_revocation_issuer(
                block_index=10, batch_txns=[branch]
            )

    async def test_claim_reference_in_same_block_allowed(self):
        credential = CredentialAnnouncement.from_dict(_credential().to_dict())
        txn = _txn_with(credential)
        claim_txn = _txn_with({"claim": _doc()}, signature=CLAIM_TXN)
        await txn.assert_claim_reference(block_index=10, batch_txns=[claim_txn])

    async def test_claim_reference_wrong_claim_in_same_block_rejected(self):
        credential = CredentialAnnouncement.from_dict(_credential().to_dict())
        txn = _txn_with(credential)
        claim_txn = _txn_with({}, signature="")
        claim_txn.transaction_signature = CLAIM_TXN
        claim_txn.relationship = {"claim": _doc(claim_id="ageOver18")}
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_claim_reference(block_index=10, batch_txns=[claim_txn])


class ClaimReferenceChainTests(AsyncTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        yadacoin.core.config.CONFIG = Config()

    def _txn_with_mongo(self, rows):
        txn = Transaction()
        txn.relationship = _credential(claim_transaction_id=CLAIM_TXN)
        txn.config = MagicMock()

        class Cursor:
            def __init__(self, docs):
                self.docs = list(docs)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self.docs:
                    raise StopAsyncIteration
                return self.docs.pop(0)

        txn.config.mongo.async_db.blocks.find = MagicMock(return_value=Cursor(rows))
        return txn

    async def test_confirmed_matching_claim_accepted(self):
        row = {
            "index": 4,
            "transactions": [
                {"id": "other", "relationship": {}},
                {
                    "id": CLAIM_TXN,
                    "relationship": {
                        "claim": {"claim_id": "student", "claim_version": 1}
                    },
                },
            ],
        }
        txn = self._txn_with_mongo([row])
        await txn.assert_claim_reference(block_index=10)
        query = txn.config.mongo.async_db.blocks.find.call_args[0][0]
        self.assertEqual(query, {"transactions.id": CLAIM_TXN, "index": {"$lt": 10}})

    async def test_reference_without_block_index_has_no_height_filter(self):
        row = {
            "index": 4,
            "transactions": [
                {"id": CLAIM_TXN, "relationship": {"claim": {"claim_id": "student"}}}
            ],
        }
        txn = self._txn_with_mongo([row])
        await txn.assert_claim_reference(block_index=None)
        query = txn.config.mongo.async_db.blocks.find.call_args[0][0]
        self.assertEqual(query, {"transactions.id": CLAIM_TXN})

    async def test_unknown_reference_rejected(self):
        txn = self._txn_with_mongo([])
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_claim_reference(block_index=10)

    async def test_reference_to_other_claim_rejected(self):
        row = {
            "index": 4,
            "transactions": [
                {"id": CLAIM_TXN, "relationship": {"claim": {"claim_id": "ageOver18"}}}
            ],
        }
        txn = self._txn_with_mongo([row])
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_claim_reference(block_index=10)

    async def test_reference_to_non_claim_transaction_rejected(self):
        row = {
            "index": 4,
            "transactions": [
                {"id": CLAIM_TXN, "relationship": {"credential": {}}},
                {"id": CLAIM_TXN + "2", "relationship": "text"},
            ],
        }
        txn = self._txn_with_mongo([row])
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_claim_reference(block_index=10)

    async def test_claim_reference_in_candidate_block_accepted(self):
        claim_txn = Transaction()
        claim_txn.transaction_signature = CLAIM_TXN
        claim_txn.relationship = ClaimAnnouncement.from_dict(_doc())
        extra = MagicMock(index=4, transactions=[claim_txn])
        txn = self._txn_with_mongo([])
        await txn.assert_claim_reference(block_index=10, extra_blocks=[extra])

    async def test_claim_reference_in_candidate_block_at_same_height_rejected(self):
        claim_txn = Transaction()
        claim_txn.transaction_signature = CLAIM_TXN
        claim_txn.relationship = ClaimAnnouncement.from_dict(_doc())
        extra = MagicMock(index=10, transactions=[claim_txn])
        txn = self._txn_with_mongo([])
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_claim_reference(block_index=10, extra_blocks=[extra])

    async def test_claim_reference_candidate_block_other_claim_rejected(self):
        claim_txn = Transaction()
        claim_txn.transaction_signature = CLAIM_TXN
        claim_txn.relationship = ClaimAnnouncement.from_dict(_doc(claim_id="ageOver18"))
        extra = MagicMock(index=4, transactions=[claim_txn])
        txn = self._txn_with_mongo([])
        with self.assertRaises(InvalidTransactionException):
            await txn.assert_claim_reference(block_index=10, extra_blocks=[extra])

    async def test_credential_verify_checks_reference(self):
        from unittest.mock import AsyncMock, patch

        from yadacoin.core.keyrotation import NodeKeyRotationManager

        txn = await Transaction.generate(
            public_key=yadacoin.core.config.CONFIG.public_key,
            private_key=yadacoin.core.config.CONFIG.private_key,
        )
        rel = _credential(claim_transaction_id=CLAIM_TXN)
        txn.relationship = rel
        txn.relationship_hash = hashlib.sha256(rel.to_string().encode()).digest().hex()
        txn.hash = await txn.generate_hash()
        txn.transaction_signature = NodeKeyRotationManager._sign(
            yadacoin.core.config.CONFIG.private_key, txn.hash
        )
        block = MagicMock()
        block.index = CHAIN.CREDENTIAL_CLAIMS_FORK
        with patch.object(
            txn, "assert_unique_credential_issuance", new=AsyncMock()
        ), patch.object(txn, "assert_claim_reference", new=AsyncMock()) as ref:
            try:
                await txn.verify(check_credential_announcement=True, block=block)
            except Exception:
                pass
            ref.assert_awaited_once_with(
                block_index=CHAIN.CREDENTIAL_CLAIMS_FORK,
                extra_blocks=None,
                batch_txns=None,
            )


if __name__ == "__main__":
    unittest.main()
