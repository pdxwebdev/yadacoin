import unittest

import pytest

from yadacoin.core import kemenvelope as ke


class TestKemEnvelope(unittest.TestCase):
    def test_hybrid_roundtrip(self):
        kp = ke.generate_hybrid_keypair()
        env = ke.wrap(b"secret payload", kp.x25519_public_b64, kp.kem_public_b64, b"ctx")
        out = ke.unwrap(env, kp, b"ctx")
        self.assertEqual(out, b"secret payload")

    def test_wrong_context_rejected(self):
        kp = ke.generate_hybrid_keypair()
        env = ke.wrap(b"secret", kp.x25519_public_b64, kp.kem_public_b64, b"a")
        with pytest.raises(Exception):
            ke.unwrap(env, kp, b"b")

    def test_tampered_ciphertext_rejected(self):
        import base64

        kp = ke.generate_hybrid_keypair()
        env = ke.wrap(b"secret", kp.x25519_public_b64, kp.kem_public_b64, b"a")
        ct = bytearray(base64.b64decode(env["ciphertext"]))
        ct[0] ^= 1
        env["ciphertext"] = base64.b64encode(bytes(ct)).decode()
        with pytest.raises(Exception):
            ke.unwrap(env, kp, b"a")

    def test_wrong_recipient_rejected(self):
        kp = ke.generate_hybrid_keypair()
        other = ke.generate_hybrid_keypair()
        env = ke.wrap(b"secret", kp.x25519_public_b64, kp.kem_public_b64, b"a")
        with pytest.raises(Exception):
            ke.unwrap(env, other, b"a")

    def test_unsupported_version_rejected(self):
        kp = ke.generate_hybrid_keypair()
        env = ke.wrap(b"secret", kp.x25519_public_b64, kp.kem_public_b64, b"a")
        env["version"] = 99
        with pytest.raises(Exception):
            ke.unwrap(env, kp, b"a")

    def test_bytes_helpers(self):
        kp = ke.generate_hybrid_keypair()
        raw = ke.wrap_bytes(b"abc", kp.x25519_public_b64, kp.kem_public_b64, b"x")
        self.assertEqual(ke.unwrap_bytes(raw, kp, b"x"), b"abc")


if __name__ == "__main__":
    unittest.main()


class TestKemEnvelopeCoverage(unittest.TestCase):
    def test_kem_available_and_unavailable(self):
        self.assertTrue(ke.kem_available())
        from unittest.mock import patch

        with patch.object(ke, "_mlkem", None):
            self.assertFalse(ke.kem_available())
            with pytest.raises(ke.KEMUnavailableError):
                ke._require_kem()
            with pytest.raises(ke.KEMUnavailableError):
                ke.generate_hybrid_keypair()
            with pytest.raises(ke.KEMUnavailableError):
                ke.recipient_keypair_from_seed_material(b"seed")
            with pytest.raises(ke.KEMUnavailableError):
                ke.keypair_from_private_bytes(b"\x01" * 32, None)
            with pytest.raises(ke.KEMUnavailableError):
                ke.wrap(b"x", "a", "b")
            with pytest.raises(ke.KEMUnavailableError):
                ke.unwrap({}, None)

    def test_public_dict(self):
        kp = ke.generate_hybrid_keypair()
        d = kp.public_dict()
        self.assertEqual(d["x25519_public"], kp.x25519_public_b64)
        self.assertEqual(d["mlkem_public"], kp.kem_public_b64)
        self.assertEqual(d["kem_algorithm"], ke.KEM_ALGORITHM)

    def test_second_factor_resolution(self):
        import os
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        c = SimpleNamespace(
            kel_manager=SimpleNamespace(_second_factor="from-kel")
        )
        self.assertEqual(ke._second_factor_for_config(c), "from-kel")

        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write("  file-sf \n")
            path = fh.name
        try:
            c = SimpleNamespace(kel_manager=None, second_factor_file=path)
            with patch.dict(os.environ, {"SECOND_FACTOR_FILE": "", "SECOND_FACTOR": ""}):
                self.assertEqual(ke._second_factor_for_config(c), "file-sf")
        finally:
            os.unlink(path)

        c = SimpleNamespace(kel_manager=None, second_factor_file="/nonexistent/sf")
        with patch.dict(
            os.environ,
            {"SECOND_FACTOR_FILE": "", "SECOND_FACTOR": "env-sf"},
        ):
            self.assertEqual(ke._second_factor_for_config(c), "env-sf")
        with patch.dict(os.environ, {"SECOND_FACTOR_FILE": "", "SECOND_FACTOR": ""}):
            self.assertEqual(ke._second_factor_for_config(c), "")

    def test_recipient_seed_material_and_keypair(self):
        from types import SimpleNamespace

        c = SimpleNamespace(
            kel_manager=SimpleNamespace(_pq_seed=b"pq-seed"),
            seed="irrelevant",
        )
        self.assertEqual(ke.recipient_seed_material_from_config(c), b"pq-seed")

        c = SimpleNamespace(kel_manager=None, seed="", second_factor_file="")
        self.assertEqual(ke.recipient_seed_material_from_config(c), b"")

        c = SimpleNamespace(
            kel_manager=None,
            seed="abandon " * 11 + "about",
            second_factor_file="/nonexistent",
        )
        self.assertEqual(
            ke.recipient_seed_material_from_config(c), b""
        )

        class _K:
            _second_factor = "sf"

        c.kel_manager = _K()
        material = ke.recipient_seed_material_from_config(c)
        self.assertTrue(material)
        kp = ke.recipient_keypair_from_seed_material(material)
        env = ke.wrap(b"v", kp.x25519_public_b64, kp.kem_public_b64, b"c")
        self.assertEqual(ke.unwrap(env, kp, b"c"), b"v")
        with pytest.raises(ValueError):
            ke.recipient_keypair_from_seed_material(b"")

    def test_wrap_and_unwrap_validation(self):
        import base64

        kp = ke.generate_hybrid_keypair()
        with pytest.raises(ValueError):
            ke.wrap(b"", kp.x25519_public_b64, kp.kem_public_b64)
        with pytest.raises(ValueError):
            ke.wrap(b"x", "", kp.kem_public_b64)
        env = ke.wrap(b"secret", kp.x25519_public_b64, kp.kem_public_b64, b"a")
        with pytest.raises(ValueError):
            ke.unwrap("not-a-dict", kp, b"a")
        bad_alg = dict(env)
        bad_alg["kem_algorithm"] = "other"
        with pytest.raises(ValueError):
            ke.unwrap(bad_alg, kp, b"a")
        no_kem = ke.HybridKeypair(
            x25519_private=kp.x25519_private,
            x25519_public_b64=kp.x25519_public_b64,
            kem_private=None,
            kem_public_b64=kp.kem_public_b64,
        )
        with pytest.raises(ValueError):
            ke.unwrap(env, no_kem, b"a")
        bad_nonce = dict(env)
        bad_nonce["nonce"] = base64.b64encode(b"short").decode()
        with pytest.raises(ValueError):
            ke.unwrap(bad_nonce, kp, b"a")
