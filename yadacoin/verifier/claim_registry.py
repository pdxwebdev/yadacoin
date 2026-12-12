"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Published claim registry.

Each entry defines a claim ID, a schema version, the credentialSubject fields a
narrow credential for that claim may carry, and the aliases accepted for it.
Trust lists reference these IDs. Verifiers reject credentialSubject fields that
are not listed here, so a holder cannot disclose more than the claim needs.
"""

CLAIM_REGISTRY_VERSION = 1

CLAIMS = {
    "ageOver18": {
        "version": 1,
        "description": "The holder is at least 18 years old.",
        "aliases": ["isOver18"],
        "fields": ["ageOver18"],
        "disclosure": "boolean only",
    },
    "student": {
        "version": 1,
        "description": "The holder is currently enrolled at the issuing school.",
        "aliases": [],
        "fields": ["student", "schoolId", "status"],
        "disclosure": "student flag, school identifier and enrollment status only",
    },
    "vleiEntity": {
        "version": 1,
        "description": "The holder is a legal entity with a vLEI credential.",
        "aliases": [],
        "fields": ["vleiEntity", "lei"],
        "disclosure": "legal entity flag and legal entity identifier only",
    },
    "civilianVerified": {
        "version": 1,
        "description": "The holder has completed civilian identity verification.",
        "aliases": [],
        "fields": ["civilianVerified"],
        "disclosure": "boolean only",
    },
}

_ALIAS_TO_CLAIM = {
    alias: claim_id for claim_id, entry in CLAIMS.items() for alias in entry["aliases"]
}


def canonical_claim(claim) -> str:
    """Map a claim ID or alias to its registry ID. Unknown values are returned stripped."""
    text = str(claim or "").strip()
    return _ALIAS_TO_CLAIM.get(text, text)


def is_registered(claim) -> bool:
    return canonical_claim(claim) in CLAIMS


def claim_entry(claim):
    return CLAIMS.get(canonical_claim(claim))


def claim_aliases(claim) -> tuple:
    """Every accepted name for a registry claim, registry ID first."""
    claim_id = canonical_claim(claim)
    entry = CLAIMS.get(claim_id)
    if not entry:
        return (claim_id,) if claim_id else ()
    return (claim_id, *entry["aliases"])


def allowed_subject_keys(claim) -> frozenset:
    """credentialSubject keys a narrow credential for this claim may carry."""
    entry = claim_entry(claim)
    if not entry:
        return frozenset()
    return frozenset({"id", *entry["fields"], *entry["aliases"]})


def disallowed_subject_fields(vc, claim) -> list:
    """credentialSubject keys outside the claim's disclosure policy. Empty when compliant."""
    if not isinstance(vc, dict):
        return []
    subject = vc.get("credentialSubject")
    if not isinstance(subject, dict):
        return []
    allowed = allowed_subject_keys(claim)
    return sorted(key for key in subject if key not in allowed)


def registry_document() -> dict:
    """Publishable JSON document for centeridentity.com."""
    return {
        "registry_version": CLAIM_REGISTRY_VERSION,
        "claims": [
            {
                "id": claim_id,
                "version": entry["version"],
                "description": entry["description"],
                "aliases": list(entry["aliases"]),
                "fields": list(entry["fields"]),
                "disclosure": entry["disclosure"],
            }
            for claim_id, entry in sorted(CLAIMS.items())
        ],
    }
