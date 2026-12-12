"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Credential announcements — on-chain W3C VCs with recovery-style Schnorr proofs.

Wire format::

    {"credential": {
      "subject_username_signature": "...",
      "subject_identity_announcement": "<grantee identity txn id>",  # v2 grants
      "claim": "ageOver18",
      "version": 2,                  # absent means v1
      "claim_transaction_id": "<txn id of the claim announcement>",  # v2 only
      "expires": <unix int>,
      "vc": { /* W3C VC */ }
    }}

The issuer is the transaction signer. Verifiers resolve the signer's identity
announcement through its KEL; no issuer field is stored. A grant names its
grantee with ``subject_identity_announcement`` so verifiers can match the
grantee against the identity announcement resolved from the credential signer.

v1 has no claim reference and is kept for existing credentials. Its historical
wire format also carried ``issuer_username_signature`` and
``issuer_identity_announcement``; both are still accepted (and committed to the
preimage when present) so previously mined v1 credentials keep verifying. v2
drops them and instead requires ``claim_transaction_id``, which pins the
credential to a published claim announcement for the same claim ID.

Must not collide with ``credential_receipt``.
"""

import hashlib
from datetime import datetime, timezone

from yadacoin.core.locationrecovery import verify_proof

DID_PREFIX = "did:yadacoin:"
CLAIM_AGE_OVER_18 = "ageOver18"


def did_for(username_signature: str) -> str:
    return f"{DID_PREFIX}{username_signature}"


def parse_did(did: str) -> str:
    if not isinstance(did, str) or not did.startswith(DID_PREFIX):
        raise ValueError("DID must be did:yadacoin:<username_signature>")
    sig = did[len(DID_PREFIX) :].strip()
    if not sig:
        raise ValueError("DID username_signature is empty")
    return sig


def expiration_iso(expires: int) -> str:
    return datetime.fromtimestamp(int(expires), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class CredentialAnnouncement:
    """On-chain verifiable credential embedded in a transaction relationship."""

    RELATIONSHIP_KEY = "credential"

    def __init__(
        self,
        subject_username_signature,
        claim,
        expires,
        vc,
        subject_identity_announcement=None,
        issuer_identity_announcement=None,
        issuer_username_signature=None,
        claim_transaction_id=None,
        version=1,
        **kwargs,
    ):
        for name, val in (
            ("subject_username_signature", subject_username_signature),
            ("claim", claim),
        ):
            if not val or not isinstance(val, str):
                raise ValueError(f"{name} is required and must be a non-empty string")
        try:
            expires = int(expires)
        except (TypeError, ValueError):
            raise ValueError("expires must be a unix timestamp int")
        if expires <= 0:
            raise ValueError("expires must be a positive unix timestamp")
        if not isinstance(vc, dict) or not vc:
            raise ValueError("vc is required and must be a dict")
        self.subject_username_signature = subject_username_signature
        self.issuer_identity_announcement = issuer_identity_announcement
        self.claim = str(claim).strip()
        self.expires = expires
        self.vc = vc
        if version not in (1, 2) or isinstance(version, bool):
            raise ValueError("credential version must be 1 or 2")
        if issuer_username_signature is not None and (
            not isinstance(issuer_username_signature, str)
            or not issuer_username_signature
        ):
            raise ValueError("issuer_username_signature must be a non-empty string")
        if issuer_identity_announcement is not None and (
            not isinstance(issuer_identity_announcement, str)
            or not issuer_identity_announcement
        ):
            raise ValueError("issuer_identity_announcement must be a non-empty string")
        if subject_identity_announcement is not None and (
            not isinstance(subject_identity_announcement, str)
            or not subject_identity_announcement
            or len(subject_identity_announcement) > 256
            or any(ch.isspace() for ch in subject_identity_announcement)
        ):
            raise ValueError(
                "subject_identity_announcement must be a transaction ID reference"
            )
        if version == 2:
            if not isinstance(claim_transaction_id, str) or not claim_transaction_id:
                raise ValueError("v2 credentials require claim_transaction_id")
            for name, value in (
                ("issuer_username_signature", issuer_username_signature),
                ("issuer_identity_announcement", issuer_identity_announcement),
            ):
                if value is not None:
                    raise ValueError(f"{name} is only allowed on v1 credentials")
        elif subject_identity_announcement is not None:
            raise ValueError(
                "subject_identity_announcement is only allowed on v2 credentials"
            )
        elif claim_transaction_id is not None:
            raise ValueError("claim_transaction_id is only allowed on v2 credentials")
        self.version = version
        self.subject_identity_announcement = subject_identity_announcement
        self.issuer_username_signature = issuer_username_signature
        self.claim_transaction_id = claim_transaction_id
        self.extra_fields = {k: v for k, v in kwargs.items()}

    @staticmethod
    def get_string(value) -> str:
        if value is None:
            return ""
        return str(value)

    def proof_parts(self):
        proof = self.vc.get("proof") or {}
        if not isinstance(proof, dict):
            raise ValueError("vc.proof must be an object")
        commitment = proof.get("commitment")
        R = proof.get("R")
        s = proof.get("s")
        if not commitment or not R or not s:
            raise ValueError("vc.proof must include commitment, R, and s")
        return str(commitment), str(R), str(s)

    def verify_zkp(self) -> bool:
        commitment, R, s = self.proof_parts()
        return verify_proof(
            commitment,
            R,
            s,
            prev_key_hash=self.subject_username_signature,
        )

    def to_dict(self) -> dict:
        d = {
            "subject_username_signature": self.subject_username_signature,
            "claim": self.claim,
            "expires": self.expires,
            "vc": self.vc,
        }
        if self.version == 1:
            if self.issuer_username_signature is not None:
                d["issuer_username_signature"] = self.issuer_username_signature
            if self.issuer_identity_announcement is not None:
                d["issuer_identity_announcement"] = self.issuer_identity_announcement
        if self.version == 2:
            d["version"] = self.version
            d["claim_transaction_id"] = self.claim_transaction_id
            if self.subject_identity_announcement is not None:
                d["subject_identity_announcement"] = self.subject_identity_announcement
        if self.extra_fields:
            d.update(self.extra_fields)
        return d

    def to_string(self) -> str:
        commitment, R, s = self.proof_parts()
        preimage = (
            self.get_string(self.subject_username_signature)
            + (
                self.get_string(self.issuer_username_signature)
                + self.get_string(self.issuer_identity_announcement)
                if self.version == 1
                else ""
            )
            + self.get_string(self.claim)
            + str(self.expires)
            + commitment
            + R
            + s
        )
        if self.version == 2:
            preimage += (
                str(self.version)
                + self.claim_transaction_id
                + self.get_string(self.subject_identity_announcement)
                + self.vc_commitment()
            )
        return preimage

    def vc_commitment(self) -> str:
        """Hash of the full vc document, binding every field into the txn signature."""
        import json

        encoded = json.dumps(
            self.vc, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def from_dict(data: dict) -> "CredentialAnnouncement":
        if not isinstance(data, dict):
            raise ValueError("data must be a dict")
        for field in (
            "subject_username_signature",
            "claim",
            "expires",
            "vc",
        ):
            if field not in data:
                raise ValueError(f"{field} field is required")
        return CredentialAnnouncement(**data)

    @staticmethod
    def from_relationship(rel: dict) -> "CredentialAnnouncement":
        if (
            not isinstance(rel, dict)
            or CredentialAnnouncement.RELATIONSHIP_KEY not in rel
        ):
            raise ValueError("relationship does not contain a 'credential' key")
        return CredentialAnnouncement.from_dict(
            rel[CredentialAnnouncement.RELATIONSHIP_KEY]
        )

    def __repr__(self):
        return (
            f"CredentialAnnouncement(claim={self.claim!r}, "
            f"subject={self.subject_username_signature[:12]!r}…)"
        )
