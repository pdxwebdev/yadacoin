"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2026 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import time
import unittest

from yadacoin.verifier.credential_verifier import (
    PresentationError,
    verify_presentation,
)
from yadacoin.core.credentialannouncement import did_for

from ..core.test_credentialannouncement import generate_proof

SUBJECT = "subjectUsernameSignatureAAAA"
OTHER_SUBJECT = "otherSubjectUsernameSigZZZZ"
ISSUER = "issuerUsernameSignatureBBBB"
OTHER_ISSUER = "otherIssuerUsernameSigDDDD"


def make_vc(
    types=("AgeOver18Credential",),
    subject_fields=None,
    issuer=ISSUER,
    subject=SUBJECT,
    expires=None,
):
    expires = int(time.time() + 3600) if expires is None else int(expires)
    fields = {"ageOver18": True} if subject_fields is None else subject_fields
    return {
        "@context": ["https://www.w3.org/ns/credentials/v2"],
        "type": ["VerifiableCredential", *types],
        "issuer": did_for(issuer),
        "credentialSubject": {"id": did_for(subject), **fields},
        "expires": expires,
        "proof": generate_proof("11" * 32, prev_key_hash=subject),
    }


def make_vp(vcs, holder=SUBJECT):
    return {
        "type": ["VerifiablePresentation"],
        "holder": did_for(holder),
        "verifiableCredential": list(vcs),
    }


AGE_GATE = {"claim": "ageOver18", "issuer": ""}


class CredentialVerifierTests(unittest.TestCase):
    def test_valid_presentation_passes(self):
        vp = make_vp([make_vc()])
        result = verify_presentation(vp, gates=[AGE_GATE])
        self.assertTrue(result["ok"])
        self.assertEqual(result["subject"], SUBJECT)

    def test_named_issuer_gate_passes_for_matching_signature(self):
        vp = make_vp([make_vc()])
        verify_presentation(vp, gates=[{"claim": "ageOver18", "issuer": ISSUER}])

    def test_wrong_issuer_rejected(self):
        vp = make_vp([make_vc(issuer=OTHER_ISSUER)])
        with self.assertRaises(PresentationError):
            verify_presentation(vp, gates=[{"claim": "ageOver18", "issuer": ISSUER}])

    def test_expired_credential_rejected(self):
        vp = make_vp([make_vc(expires=int(time.time()) - 1)])
        with self.assertRaises(PresentationError):
            verify_presentation(vp, gates=[AGE_GATE])

    def test_holder_mismatch_rejected(self):
        vp = make_vp([make_vc()], holder=OTHER_SUBJECT)
        with self.assertRaises(PresentationError):
            verify_presentation(vp, gates=[AGE_GATE])

    def test_bad_proof_rejected(self):
        vc = make_vc()
        vc["proof"]["s"] = "00" * 31 + "01"
        with self.assertRaises(PresentationError):
            verify_presentation(make_vp([vc]), gates=[AGE_GATE])

    def test_proof_bound_to_other_subject_rejected(self):
        vc = make_vc()
        vc["proof"] = generate_proof("11" * 32, prev_key_hash=OTHER_SUBJECT)
        with self.assertRaises(PresentationError):
            verify_presentation(make_vp([vc]), gates=[AGE_GATE])

    def test_missing_second_gate_rejected(self):
        vp = make_vp([make_vc()])
        gates = [AGE_GATE, {"claim": "civilianVerified", "issuer": ""}]
        with self.assertRaises(PresentationError):
            verify_presentation(vp, gates=gates)

    def test_all_gates_satisfied_passes(self):
        vc_civ = make_vc(
            types=("CivilianVerifiedCredential",),
            subject_fields={"civilianVerified": True},
        )
        vp = make_vp([make_vc(), vc_civ])
        gates = [AGE_GATE, {"claim": "civilianVerified", "issuer": ""}]
        verify_presentation(vp, gates=gates)

    def test_wrong_claim_rejected(self):
        vc = make_vc(
            types=("StudentCredential",),
            subject_fields={"student": True, "schoolId": "SCH-1"},
        )
        with self.assertRaises(PresentationError):
            verify_presentation(make_vp([vc]), gates=[AGE_GATE])

    def test_presentation_type_required(self):
        vp = make_vp([make_vc()])
        vp["type"] = ["Other"]
        with self.assertRaises(PresentationError):
            verify_presentation(vp, gates=[AGE_GATE])

    def test_no_gates_passes_without_presentation(self):
        self.assertEqual(
            verify_presentation(None, gates=[]), {"ok": True, "subject": ""}
        )


if __name__ == "__main__":
    unittest.main()
