"""Secret announcement — new `secret` relationship type. Unit tests."""

import hashlib
import unittest

import pytest

from yadacoin.core.secretannouncement import (
    SecretAnnouncement,
    SecretAnnouncementError,
)

_HASH = hashlib.sha256(b"ciphertext").hexdigest()


def _ann(**overrides):
    data = dict(
        secret_id="sec_abc123",
        version=1,
        content_hash=_HASH,
        owner="alice.example",
        key_version=3,
    )
    data.update(overrides)
    return SecretAnnouncement(**data)


class TestSecretAnnouncementPreimage(unittest.TestCase):
    def test_preimage_covers_all_anchor_fields(self):
        ann = _ann(acl_root="aclroot", supersedes="tx_prev", tombstone=True)
        self.assertEqual(
            ann.to_string(),
            "|".join(
                (
                    "sec_abc123",
                    "1",
                    _HASH,
                    "alice.example",
                    "3",
                    "aclroot",
                    "tx_prev",
                    "1",
                )
            ),
        )

    def test_optional_fields_change_preimage(self):
        base = _ann().to_string()
        self.assertNotEqual(base, _ann(acl_root="x").to_string())
        self.assertNotEqual(base, _ann(supersedes="tx").to_string())
        self.assertNotEqual(base, _ann(tombstone=True).to_string())
        self.assertNotEqual(base, _ann(version=2).to_string())
        self.assertNotEqual(base, _ann(key_version=4).to_string())
        self.assertNotEqual(base, _ann(owner="bob").to_string())

    def test_extra_fields_committed_to_preimage(self):
        plain = _ann().to_string()
        with_extra = _ann(note="hello").to_string()
        self.assertNotEqual(plain, with_extra)
        self.assertTrue(with_extra.startswith(plain + "|"))
        self.assertIn('"note":"hello"', with_extra)

    def test_preimage_is_deterministic(self):
        a = _ann(acl_root="r", note="z", zz="a")
        b = _ann(acl_root="r", zz="a", note="z")
        self.assertEqual(a.to_string(), b.to_string())


class TestSecretAnnouncementSerialization(unittest.TestCase):
    def test_to_dict_from_dict_roundtrip(self):
        ann = _ann(acl_root="r", supersedes="tx0", tombstone=True, extra="v")
        again = SecretAnnouncement.from_dict(ann.to_dict())
        self.assertEqual(again.to_string(), ann.to_string())
        self.assertEqual(again.to_dict(), ann.to_dict())

    def test_from_relationship_roundtrip(self):
        ann = _ann()
        again = SecretAnnouncement.from_relationship({"secret": ann.to_dict()})
        self.assertEqual(again.to_string(), ann.to_string())

    def test_to_dict_contains_all_anchor_fields(self):
        d = _ann().to_dict()
        for key in (
            "secret_id",
            "version",
            "content_hash",
            "owner",
            "key_version",
            "acl_root",
            "supersedes",
            "tombstone",
        ):
            self.assertIn(key, d)

    def test_relationship_key(self):
        self.assertEqual(SecretAnnouncement.RELATIONSHIP_KEY, "secret")


class TestSecretAnnouncementValidation(unittest.TestCase):
    def test_rejects_bad_secret_id(self):
        for bad in ("", " ", "a b", "a|b", "x" * 300, 123):
            with pytest.raises(SecretAnnouncementError):
                _ann(secret_id=bad)

    def test_rejects_bad_version(self):
        for bad in (0, -1, "1", True, 1.5):
            with pytest.raises(SecretAnnouncementError):
                _ann(version=bad)

    def test_rejects_bad_content_hash(self):
        for bad in (
            "",
            "abc",
            "z" * 64,
            "A" * 64,
            _HASH + "0",
            None,
        ):
            with pytest.raises(SecretAnnouncementError):
                _ann(content_hash=bad)

    def test_rejects_bad_owner(self):
        for bad in ("", "a b", "a|b", None, 123):
            with pytest.raises(SecretAnnouncementError):
                _ann(owner=bad)

    def test_rejects_bad_key_version(self):
        for bad in (-1, "0", True, 1.5):
            with pytest.raises(SecretAnnouncementError):
                _ann(key_version=bad)

    def test_optional_refs_reject_whitespace_and_delimiter(self):
        with pytest.raises(SecretAnnouncementError):
            _ann(acl_root="a b")
        with pytest.raises(SecretAnnouncementError):
            _ann(acl_root="a|b")
        with pytest.raises(SecretAnnouncementError):
            _ann(supersedes="a b")
        with pytest.raises(SecretAnnouncementError):
            _ann(supersedes="a|b")

    def test_tombstone_must_be_bool(self):
        for bad in (1, "true", None):
            with pytest.raises(SecretAnnouncementError):
                _ann(tombstone=bad)

    def test_optional_refs_default_none_to_empty(self):
        ann = _ann(acl_root=None, supersedes=None)
        self.assertEqual(ann.acl_root, "")
        self.assertEqual(ann.supersedes, "")

    def test_extra_field_name_must_be_non_empty_string(self):
        with pytest.raises(SecretAnnouncementError):
            _ann(**{"": "x"})

    def test_from_dict_requires_fields(self):
        with pytest.raises(SecretAnnouncementError):
            SecretAnnouncement.from_dict(
                {"secret_id": "sec_abc", "version": 1}
            )
        with pytest.raises(SecretAnnouncementError):
            SecretAnnouncement.from_dict([])

    def test_from_relationship_rejects_wrong_shape(self):
        with pytest.raises(SecretAnnouncementError):
            SecretAnnouncement.from_relationship({"file": {}})
        with pytest.raises(SecretAnnouncementError):
            SecretAnnouncement.from_relationship([])

    def test_repr(self):
        self.assertIn("SecretAnnouncement", repr(_ann()))


if __name__ == "__main__":
    unittest.main()
