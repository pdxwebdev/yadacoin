"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Claim announcements: on-chain definitions of a claim.

Wire format::

    {"claim": {
      "claim_id": "student",
      "claim_version": 1,
      "description": "...",
      "fields": ["student", "schoolId", "status"],
      "delegates": ["<claim txn id>", ...],   # optional
      "issued_at": <unix int>
    }}

There is no nested signature. The transaction that carries the announcement is
signed by its publisher, and that outer signature is the authority. Verifiers
resolve the publisher's identity through its KEL.

A claim with a non-empty ``delegates`` array is a delegator claim: holding a
credential for it authorizes the holder to issue the referenced claims. The
array holds claim announcement transaction IDs, so delegation pins exact claim
versions. An empty, blank, or missing ``delegates`` value means the claim is
not delegating.

Delegation is one hop: only the trust root may issue a credential for a
delegator claim. A holder can issue the delegated claims but cannot re-delegate
the delegator role itself.
"""

import re

_CLAIM_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,63}$")
_PAYLOAD_KEYS = (
    "claim_id",
    "claim_version",
    "description",
    "fields",
    "delegates",
    "issued_at",
)
_REQUIRED_KEYS = frozenset(key for key in _PAYLOAD_KEYS if key != "delegates")


class ClaimAnnouncementError(ValueError):
    pass


def _validate(fields: dict) -> None:
    claim_id = fields["claim_id"]
    if not isinstance(claim_id, str) or not _CLAIM_ID_RE.match(claim_id):
        raise ClaimAnnouncementError("claim_id must be an alphanumeric identifier")
    claim_version = fields["claim_version"]
    if (
        isinstance(claim_version, bool)
        or not isinstance(claim_version, int)
        or claim_version < 1
    ):
        raise ClaimAnnouncementError("claim_version must be a positive integer")
    if not isinstance(fields["description"], str) or not fields["description"]:
        raise ClaimAnnouncementError("description is required")
    fields_list = fields["fields"]
    if not isinstance(fields_list, list) or not all(
        isinstance(item, str) and item for item in fields_list
    ):
        raise ClaimAnnouncementError("fields must be a list of strings")
    if len(set(fields_list)) != len(fields_list):
        raise ClaimAnnouncementError("fields must not repeat entries")
    delegates = fields.get("delegates")
    if delegates:
        for reference in delegates:
            if (
                not isinstance(reference, str)
                or not reference
                or len(reference) > 256
                or any(ch.isspace() for ch in reference)
            ):
                raise ClaimAnnouncementError(
                    "delegates entries must be claim transaction IDs"
                )
        if len(set(delegates)) != len(delegates):
            raise ClaimAnnouncementError("delegates must not repeat entries")
    issued_at = fields["issued_at"]
    if isinstance(issued_at, bool) or not isinstance(issued_at, int) or issued_at <= 0:
        raise ClaimAnnouncementError("issued_at must be a positive unix timestamp")


class ClaimAnnouncement:
    """On-chain claim definition. Credentials reference it by transaction ID."""

    RELATIONSHIP_KEY = "claim"

    def __init__(
        self,
        claim_id,
        claim_version,
        description,
        fields,
        issued_at,
        delegates=None,
        **kwargs,
    ):
        if not delegates:
            delegates = None
        elif not isinstance(delegates, (list, tuple)):
            raise ClaimAnnouncementError("delegates must be a list of claim txn ids")
        else:
            delegates = list(delegates)
        values = {
            "claim_id": claim_id,
            "claim_version": claim_version,
            "description": description,
            "fields": fields,
            "issued_at": issued_at,
        }
        if delegates is not None:
            values["delegates"] = delegates
        _validate(values)
        self.claim_id = claim_id
        self.claim_version = claim_version
        self.description = description
        self.fields = list(fields)
        self.delegates = delegates
        self.issued_at = issued_at
        self.extra_fields = {k: v for k, v in kwargs.items()}

    @staticmethod
    def from_dict(data: dict) -> "ClaimAnnouncement":
        if not isinstance(data, dict):
            raise ClaimAnnouncementError("data must be a dict")
        missing = sorted(_REQUIRED_KEYS - set(data))
        if missing:
            raise ClaimAnnouncementError(f"{missing[0]} field is required")
        return ClaimAnnouncement(**data)

    @staticmethod
    def from_relationship(rel: dict) -> "ClaimAnnouncement":
        if not isinstance(rel, dict) or ClaimAnnouncement.RELATIONSHIP_KEY not in rel:
            raise ClaimAnnouncementError("relationship does not contain a 'claim' key")
        return ClaimAnnouncement.from_dict(rel[ClaimAnnouncement.RELATIONSHIP_KEY])

    def to_dict(self) -> dict:
        d = {
            "claim_id": self.claim_id,
            "claim_version": self.claim_version,
            "description": self.description,
            "fields": list(self.fields),
            "issued_at": self.issued_at,
        }
        if self.delegates is not None:
            d["delegates"] = list(self.delegates)
        if self.extra_fields:
            d.update(self.extra_fields)
        return d

    def to_string(self) -> str:
        return (
            self.claim_id
            + str(self.claim_version)
            + self.description
            + ",".join(self.fields)
            + (",".join(self.delegates) if self.delegates is not None else "")
            + str(self.issued_at)
        )

    def delegates_claim(self, claim_transaction_id: str) -> bool:
        return claim_transaction_id in (self.delegates or [])

    def __repr__(self):
        return (
            f"ClaimAnnouncement(claim_id={self.claim_id!r}, "
            f"version={self.claim_version})"
        )
