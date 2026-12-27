"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Revocation announcements: on-chain withdrawal of a trust grant.

A trust grant is a credential announcement issued by the trust root to an
issuer for a claim. Its transaction ID is the grant's identity. A revocation
references that transaction ID, so it withdraws exactly one grant without
duplicating the issuer or claim fields.

Wire format::

    {"revocation": {
      "version": 1,
      "grant_transaction_id": "<txn id of the grant credential announcement>",
      "reason": "unauthorized_tracking",
      "issued_at": <unix int>
    }}

There is no nested signature. The transaction that carries the announcement is
signed by the grant issuer, and that outer signature is the authority. A
verifier resolves the grant's issuer identity, checks the revocation
transaction's signer against that identity's KEL, and rejects any revocation
that does not match. The chain stores the announcement and checks its
structure. It does not decide authority. Revoking a grant is final for that
grant only; a grant issued after the revocation takes precedence over it, and
reinstating an issuer is done by issuing a new grant with its own transaction
ID.
"""

REVOCATION_VERSION = 1
REVOCATION_REASONS = {
    "misconduct": (
        "The issuer engaged in misconduct that makes it unfit to keep issuing "
        "this claim."
    ),
    "unauthorized_tracking": (
        "The issuer tracked holders or shared their data beyond the claim's "
        "disclosure policy."
    ),
    "key_compromise": (
        "The issuer's signing key was compromised, so new credentials can no "
        "longer be trusted."
    ),
    "credential_misuse": (
        "The issuer misused credentials it issued or issued them outside the "
        "scope of this claim."
    ),
    "other": "The trust root revoked this grant for a reason not listed above.",
}
_PAYLOAD_KEYS = (
    "version",
    "grant_transaction_id",
    "reason",
    "issued_at",
)
_REQUIRED_KEYS = frozenset(key for key in _PAYLOAD_KEYS if key != "reason")


class RevocationError(ValueError):
    pass


MAX_REFERENCE_LENGTH = 16384


def _valid_reference(value) -> bool:
    if not isinstance(value, str) or not value or len(value) > MAX_REFERENCE_LENGTH:
        return False
    return not any(ch.isspace() for ch in value)


def _validate(fields: dict) -> None:
    if not _valid_reference(fields["grant_transaction_id"]):
        raise RevocationError("grant_transaction_id is invalid")
    if fields["reason"] not in REVOCATION_REASONS:
        raise RevocationError(f"reason must be one of: {sorted(REVOCATION_REASONS)}")
    issued_at = fields["issued_at"]
    if isinstance(issued_at, bool) or not isinstance(issued_at, int):
        raise RevocationError("issued_at must be a unix timestamp int")
    if issued_at <= 0:
        raise RevocationError("issued_at must be a positive unix timestamp")


class RevocationAnnouncement:
    """On-chain withdrawal of one trust grant, referenced by transaction ID."""

    RELATIONSHIP_KEY = "revocation"

    def __init__(
        self,
        grant_transaction_id,
        issued_at,
        reason=None,
        version=REVOCATION_VERSION,
        **kwargs,
    ):
        if version != REVOCATION_VERSION:
            raise RevocationError("unsupported revocation version")
        reason = reason or "other"
        values = {
            "grant_transaction_id": grant_transaction_id,
            "reason": reason,
            "issued_at": issued_at,
        }
        _validate(values)
        self.version = REVOCATION_VERSION
        self.grant_transaction_id = grant_transaction_id
        self.reason = reason
        self.issued_at = issued_at
        self.extra_fields = {k: v for k, v in kwargs.items()}

    @staticmethod
    def from_dict(data: dict) -> "RevocationAnnouncement":
        if not isinstance(data, dict):
            raise RevocationError("data must be a dict")
        missing = sorted(_REQUIRED_KEYS - set(data))
        if missing:
            raise RevocationError(f"{missing[0]} field is required")
        return RevocationAnnouncement(**data)

    @staticmethod
    def from_relationship(rel: dict) -> "RevocationAnnouncement":
        if (
            not isinstance(rel, dict)
            or RevocationAnnouncement.RELATIONSHIP_KEY not in rel
        ):
            raise RevocationError("relationship does not contain a 'revocation' key")
        return RevocationAnnouncement.from_dict(
            rel[RevocationAnnouncement.RELATIONSHIP_KEY]
        )

    def to_dict(self) -> dict:
        d = {
            "version": self.version,
            "grant_transaction_id": self.grant_transaction_id,
            "reason": self.reason,
            "issued_at": self.issued_at,
        }
        if self.extra_fields:
            d.update(self.extra_fields)
        return d

    def to_string(self) -> str:
        return self.grant_transaction_id + self.reason + str(self.issued_at)

    def __repr__(self):
        return (
            f"RevocationAnnouncement(grant={self.grant_transaction_id!r}, "
            f"reason={self.reason!r})"
        )


class RevocationIndex:
    """Revoked grant transaction IDs, built from structurally valid revocations."""

    def __init__(self):
        self._revoked = set()

    def add(self, revocation: RevocationAnnouncement) -> None:
        self._revoked.add(revocation.grant_transaction_id)

    def is_revoked(self, grant_transaction_id: str) -> bool:
        return str(grant_transaction_id or "") in self._revoked

    def revoked_grant_ids(self) -> set:
        return set(self._revoked)

    def revoked_issuer_claims(self, grants) -> set:
        """(grant subject, claim) pairs whose latest grant is revoked.

        ``grants`` are credential announcement dicts that carry the grant's
        ``transaction_id`` (or ``id``) next to
        ``subject_identity_announcement`` (falling back to
        ``subject_username_signature``; legacy v1 grants may carry
        ``issuer_identity_announcement`` instead)
        and ``claim``. The newest grant per pair wins, so a grant issued after a
        revocation restores trust and the pair is not reported. Ordering uses
        ``block_index``/``index`` when present, otherwise list order.
        """
        latest = {}
        for position, grant in enumerate(grants or []):
            if not isinstance(grant, dict):
                continue
            subject = (
                grant.get("subject_identity_announcement")
                or grant.get("subject_username_signature")
                or grant.get("issuer_identity_announcement")
            )
            claim = grant.get("claim")
            if not subject or not claim:
                continue
            order = grant.get("block_index", grant.get("index"))
            order = int(order) if order is not None else position
            key = (subject, claim)
            previous = latest.get(key)
            if previous is None or order >= previous[0]:
                latest[key] = (order, grant)
        revoked = set()
        for key, (_, grant) in latest.items():
            grant_id = grant.get("transaction_id") or grant.get("id")
            if self.is_revoked(grant_id):
                revoked.add(key)
        return revoked

    def __len__(self) -> int:
        return len(self._revoked)


def build_revocation_index(documents) -> RevocationIndex:
    """Collect grant IDs from structurally valid revocations.

    ``documents`` are the inner ``revocation`` dicts read from the chain.
    Malformed entries are skipped, never raised. Authority is not decided here:
    the caller keeps only transactions signed by the grant issuer.
    """
    index = RevocationIndex()
    for doc in documents or []:
        try:
            revocation = RevocationAnnouncement.from_dict(doc)
        except (RevocationError, TypeError):
            continue
        index.add(revocation)
    return index


async def load_revocation_documents(mongo, grant_transaction_ids) -> list:
    """Inner ``revocation`` dicts for the given grant transaction IDs."""
    if isinstance(grant_transaction_ids, str):
        grant_transaction_ids = [grant_transaction_ids]
    grant_transaction_ids = list(grant_transaction_ids or [])
    if not grant_transaction_ids:
        return []
    cursor = mongo.async_db.blocks.find(
        {
            "transactions.relationship.revocation.grant_transaction_id": {
                "$in": grant_transaction_ids
            }
        },
        {"transactions.relationship.revocation": 1},
    )
    documents = []
    async for block in cursor:
        for txn in block.get("transactions") or []:
            relationship = txn.get("relationship")
            if not isinstance(relationship, dict):
                continue
            inner = relationship.get(RevocationAnnouncement.RELATIONSHIP_KEY)
            if isinstance(inner, dict):
                documents.append(inner)
    return documents
