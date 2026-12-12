"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Verifiable Presentation envelope.

The holder signs the presentation together with a verifier-supplied challenge
and optional domain, so a captured presentation cannot be replayed::

    {"@context": ["https://www.w3.org/ns/credentials/v2"],
     "type": ["VerifiablePresentation"],
     "holder": "<holder identity announcement txn id>",
     "challenge": "<verifier challenge>",
     "domain": "<optional verifier domain>",
     "verifiableCredential": [...],
     "proof": {"type": "YadaCoinKelSignature2026",
               "created": <unix>,
               "proofValue": "<base64 signature>"}}

The signature covers the canonical JSON of the presentation without ``proof``.
Verifiers resolve the holder identity announcement to its current KEL key and
check the challenge and domain before accepting the presentation.
"""

import base64
import json
import time

from coincurve import PrivateKey, verify_signature

VP_CONTEXT = "https://www.w3.org/ns/credentials/v2"
VP_PROOF_TYPE = "YadaCoinKelSignature2026"


class VPError(ValueError):
    pass


def _canonical_json_bytes(doc) -> bytes:
    return json.dumps(
        doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def presentation_payload_bytes(vp: dict) -> bytes:
    return _canonical_json_bytes({k: v for k, v in vp.items() if k != "proof"})


def _valid_text(value) -> bool:
    return isinstance(value, str) and bool(value) and len(value) <= 1024


def build_presentation(verifiable_credential, holder, challenge, domain=None):
    if not _valid_text(holder):
        raise VPError("holder must be an identity announcement txn id")
    if not _valid_text(challenge):
        raise VPError("challenge is required")
    if domain is not None and not _valid_text(domain):
        raise VPError("domain must be a non-empty string when provided")
    if not isinstance(verifiable_credential, (list, dict)) or not verifiable_credential:
        raise VPError("verifiableCredential is required")
    vp = {
        "@context": [VP_CONTEXT],
        "type": ["VerifiablePresentation"],
        "holder": holder,
        "challenge": challenge,
        "verifiableCredential": verifiable_credential,
    }
    if domain is not None:
        vp["domain"] = domain
    return vp


def sign_presentation(vp: dict, private_key_hex: str) -> dict:
    if not isinstance(vp, dict):
        raise VPError("presentation must be a dict")
    for field in ("holder", "challenge", "verifiableCredential"):
        if field not in vp:
            raise VPError(f"{field} is required")
    signed = {k: v for k, v in vp.items() if k != "proof"}
    signature = PrivateKey(bytes.fromhex(private_key_hex)).sign(
        presentation_payload_bytes(signed)
    )
    signed["proof"] = {
        "type": VP_PROOF_TYPE,
        "created": int(time.time()),
        "proofValue": base64.b64encode(signature).decode("ascii"),
    }
    return signed


def verify_presentation_signature(vp: dict, holder_public_key_hex: str) -> bool:
    if not isinstance(vp, dict) or not holder_public_key_hex:
        return False
    proof = vp.get("proof")
    if not isinstance(proof, dict):
        return False
    try:
        signature = base64.b64decode(proof.get("proofValue") or "", validate=True)
        return bool(
            verify_signature(
                signature,
                presentation_payload_bytes(vp),
                bytes.fromhex(holder_public_key_hex),
            )
        )
    except Exception:
        return False


def verify_presentation_challenge(vp, challenge, domain=None) -> bool:
    if not isinstance(vp, dict) or not _valid_text(challenge):
        return False
    if vp.get("challenge") != challenge:
        return False
    if domain is not None and vp.get("domain") != domain:
        return False
    return True
