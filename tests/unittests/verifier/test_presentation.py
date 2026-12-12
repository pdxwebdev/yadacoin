"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import unittest

from coincurve import PrivateKey

from yadacoin.verifier.presentation import (
    VPError,
    build_presentation,
    presentation_payload_bytes,
    sign_presentation,
    verify_presentation_challenge,
    verify_presentation_signature,
)

HOLDER = "holderIdentityTxnAAAA"
CHALLENGE = "challenge-123"
DOMAIN = "centeridentity.com"


class _Signer:
    def __init__(self):
        key = PrivateKey()
        self.secret = key.secret.hex()
        self.public = key.public_key.format().hex()


def _vp():
    return build_presentation(
        [{"type": ["VerifiableCredential"]}], HOLDER, CHALLENGE, DOMAIN
    )


class PresentationBuildTests(unittest.TestCase):
    def test_build_shape(self):
        vp = _vp()
        self.assertEqual(vp["holder"], HOLDER)
        self.assertEqual(vp["challenge"], CHALLENGE)
        self.assertEqual(vp["domain"], DOMAIN)
        self.assertEqual(vp["type"], ["VerifiablePresentation"])
        self.assertNotIn("proof", vp)

    def test_invalid_inputs_rejected(self):
        for holder, challenge, domain in (
            ("", CHALLENGE, None),
            (HOLDER, "", None),
            (HOLDER, CHALLENGE, ""),
        ):
            with self.assertRaises(VPError):
                build_presentation([{}], holder, challenge, domain)
        with self.assertRaises(VPError):
            build_presentation([], HOLDER, CHALLENGE)
        with self.assertRaises(VPError):
            build_presentation(None, HOLDER, CHALLENGE)

    def test_domain_optional(self):
        vp = build_presentation([{"x": 1}], HOLDER, CHALLENGE)
        self.assertNotIn("domain", vp)


class PresentationProofTests(unittest.TestCase):
    def setUp(self):
        self.signer = _Signer()

    def test_sign_and_verify_round_trip(self):
        vp = sign_presentation(_vp(), self.signer.secret)
        self.assertTrue(verify_presentation_signature(vp, self.signer.public))
        self.assertEqual(vp["proof"]["type"], "YadaCoinKelSignature2026")

    def test_wrong_key_rejected(self):
        vp = sign_presentation(_vp(), self.signer.secret)
        self.assertFalse(verify_presentation_signature(vp, _Signer().public))

    def test_tampered_challenge_rejected(self):
        vp = sign_presentation(_vp(), self.signer.secret)
        self.assertFalse(
            verify_presentation_signature(
                {**vp, "challenge": "other"}, self.signer.public
            )
        )

    def test_missing_or_bad_proof_rejected(self):
        vp = sign_presentation(_vp(), self.signer.secret)
        self.assertFalse(verify_presentation_signature(_vp(), self.signer.public))
        self.assertFalse(
            verify_presentation_signature({**vp, "proof": {}}, self.signer.public)
        )
        self.assertFalse(
            verify_presentation_signature(
                {**vp, "proof": {"proofValue": "!!"}}, self.signer.public
            )
        )
        self.assertFalse(verify_presentation_signature(vp, ""))
        self.assertFalse(verify_presentation_signature("nope", self.signer.public))

    def test_sign_requires_fields(self):
        with self.assertRaises(VPError):
            sign_presentation({"holder": HOLDER}, self.signer.secret)
        with self.assertRaises(VPError):
            sign_presentation("nope", self.signer.secret)


class PresentationChallengeTests(unittest.TestCase):
    def test_challenge_and_domain(self):
        vp = _vp()
        self.assertTrue(verify_presentation_challenge(vp, CHALLENGE, DOMAIN))
        self.assertTrue(verify_presentation_challenge(vp, CHALLENGE))
        self.assertFalse(verify_presentation_challenge(vp, "wrong"))
        self.assertFalse(verify_presentation_challenge(vp, CHALLENGE, "other.example"))
        self.assertFalse(verify_presentation_challenge(vp, ""))
        self.assertFalse(verify_presentation_challenge("nope", CHALLENGE))


class PresentationPayloadTests(unittest.TestCase):
    def test_proof_is_excluded_and_payload_is_stable(self):
        vp = sign_presentation(_vp(), _Signer().secret)
        unsigned = {k: v for k, v in vp.items() if k != "proof"}
        self.assertEqual(
            presentation_payload_bytes(vp), presentation_payload_bytes(unsigned)
        )


if __name__ == "__main__":
    unittest.main()
