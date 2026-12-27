"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import unittest

from yadacoin.core.branchannouncement import BranchAnnouncement

_PRE = "1PrerotatedKeyHashAAAAAAAAAAAAAAA"
_TWICE = "1TwicePrerotatedKeyHashBBBBBBBBBB"


class TestBranchAnnouncementInit(unittest.TestCase):
    def test_valid_construction(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE, twice_prerotated_key_hash=_TWICE
        )
        self.assertEqual(ba.prerotated_key_hash, _PRE)
        self.assertEqual(ba.twice_prerotated_key_hash, _TWICE)

    def test_empty_pre_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(prerotated_key_hash="", twice_prerotated_key_hash=_TWICE)

    def test_empty_twice_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(prerotated_key_hash=_PRE, twice_prerotated_key_hash="")

    def test_none_pre_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(
                prerotated_key_hash=None, twice_prerotated_key_hash=_TWICE
            )

    def test_none_twice_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(prerotated_key_hash=_PRE, twice_prerotated_key_hash=None)

    def test_non_string_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(
                prerotated_key_hash=123, twice_prerotated_key_hash=_TWICE
            )
        with self.assertRaises(ValueError):
            BranchAnnouncement(prerotated_key_hash=_PRE, twice_prerotated_key_hash=123)

    def test_relationship_key_constant(self):
        self.assertEqual(BranchAnnouncement.RELATIONSHIP_KEY, "branch")

    def test_to_dict(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE, twice_prerotated_key_hash=_TWICE
        )
        self.assertEqual(
            ba.to_dict(),
            {
                "prerotated_key_hash": _PRE,
                "twice_prerotated_key_hash": _TWICE,
            },
        )

    def test_to_dict_includes_extra_fields(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            note="x",
        )
        d = ba.to_dict()
        self.assertEqual(d["note"], "x")
        self.assertEqual(d["prerotated_key_hash"], _PRE)

    def test_to_string_order(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE, twice_prerotated_key_hash=_TWICE
        )
        self.assertEqual(ba.to_string(), _PRE + _TWICE)
        self.assertEqual(ba.to_string(), ba.to_string())

    def test_get_string_none_returns_empty(self):
        self.assertEqual(BranchAnnouncement.get_string(None), "")
        self.assertEqual(BranchAnnouncement.get_string("x"), "x")

    def test_from_dict_valid(self):
        ba = BranchAnnouncement.from_dict(
            {"prerotated_key_hash": _PRE, "twice_prerotated_key_hash": _TWICE}
        )
        self.assertEqual(ba.prerotated_key_hash, _PRE)
        self.assertEqual(ba.twice_prerotated_key_hash, _TWICE)

    def test_from_dict_non_dict_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement.from_dict("bad")

    def test_from_dict_missing_pre_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement.from_dict({"twice_prerotated_key_hash": _TWICE})

    def test_from_dict_missing_twice_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement.from_dict({"prerotated_key_hash": _PRE})

    def test_from_relationship_valid(self):
        ba = BranchAnnouncement.from_relationship(
            {
                "branch": {
                    "prerotated_key_hash": _PRE,
                    "twice_prerotated_key_hash": _TWICE,
                }
            }
        )
        self.assertEqual(ba.prerotated_key_hash, _PRE)
        self.assertEqual(ba.twice_prerotated_key_hash, _TWICE)

    def test_from_relationship_missing_key_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement.from_relationship({"other": {}})

    def test_round_trip(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE, twice_prerotated_key_hash=_TWICE
        )
        ba2 = BranchAnnouncement.from_dict(ba.to_dict())
        self.assertEqual(ba.to_string(), ba2.to_string())

    def test_repr(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE, twice_prerotated_key_hash=_TWICE
        )
        self.assertIn("BranchAnnouncement", repr(ba))
        self.assertIn(_PRE, repr(ba))
        self.assertIn(_TWICE, repr(ba))


class TestBranchAnnouncementType(unittest.TestCase):
    def test_untyped_to_string_is_pre_plus_twice(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE, twice_prerotated_key_hash=_TWICE
        )
        self.assertEqual(ba.to_string(), _PRE + _TWICE)
        self.assertEqual(ba.branch_type, "")
        self.assertNotIn("type", ba.to_dict())

    def test_peer_type_omitted_from_hash_and_dict(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            type="peer",
        )
        self.assertEqual(ba.to_string(), _PRE + _TWICE)
        self.assertEqual(ba.branch_type, "")
        self.assertNotIn("type", ba.to_dict())

    def test_livestream_type_appended_to_hash(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            type="livestream",
        )
        self.assertEqual(ba.to_string(), _PRE + _TWICE + "livestream")
        self.assertTrue(ba.is_livestream())
        self.assertEqual(ba.to_dict()["type"], "livestream")

    def test_none_type_normalizes_to_untyped(self):
        from yadacoin.core.branchannouncement import normalize_branch_type

        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            type=None,
        )
        self.assertEqual(ba.branch_type, "")
        self.assertEqual(normalize_branch_type(None), "")

    def test_unknown_type_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(
                prerotated_key_hash=_PRE,
                twice_prerotated_key_hash=_TWICE,
                type="unknown",
            )

    def test_livestream_repr_includes_type(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            type="livestream",
        )
        self.assertIn("type='livestream'", repr(ba))

    def test_identity_announcement_omitted_keeps_historical_hash(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            identity_announcement="",
        )
        self.assertEqual(ba.to_string(), _PRE + _TWICE)
        self.assertNotIn("identity_announcement", ba.to_dict())

    def test_identity_announcement_appended_after_type(self):
        txn_id = "abc123identitytxn"
        bare = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            identity_announcement=txn_id,
        )
        typed = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            type="livestream",
            identity_announcement=txn_id,
        )
        self.assertEqual(bare.to_string(), _PRE + _TWICE + txn_id)
        self.assertEqual(bare.to_dict()["identity_announcement"], txn_id)
        self.assertEqual(typed.to_string(), _PRE + _TWICE + "livestream" + txn_id)
        again = BranchAnnouncement.from_dict(bare.to_dict())
        self.assertEqual(again.to_string(), bare.to_string())

    def test_none_identity_announcement_is_omitted(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            identity_announcement=None,
        )
        self.assertEqual(ba.identity_announcement, "")
        self.assertNotIn("identity_announcement", ba.to_dict())

    def test_repr_includes_identity_announcement(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            identity_announcement="identitytxn",
        )
        self.assertIn("identity_announcement='identitytxn'", repr(ba))

    def test_identity_announcement_non_string_raises(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(
                prerotated_key_hash=_PRE,
                twice_prerotated_key_hash=_TWICE,
                identity_announcement=12,
            )

    def test_to_dict_omits_type_when_empty(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE, twice_prerotated_key_hash=_TWICE
        )
        self.assertEqual(
            set(ba.to_dict()),
            {"prerotated_key_hash", "twice_prerotated_key_hash"},
        )


class TestDeviceBranchAnnouncement(unittest.TestCase):
    def test_device_type_appended_to_hash(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            type="device",
        )
        self.assertEqual(ba.to_string(), _PRE + _TWICE + "device")
        self.assertTrue(ba.is_device())
        self.assertFalse(ba.is_livestream())
        self.assertEqual(ba.to_dict()["type"], "device")

    def test_device_type_from_dict_roundtrip(self):
        ba = BranchAnnouncement(
            prerotated_key_hash=_PRE,
            twice_prerotated_key_hash=_TWICE,
            type="device",
        )
        again = BranchAnnouncement.from_dict(ba.to_dict())
        self.assertEqual(again.branch_type, "device")
        self.assertEqual(again.to_string(), ba.to_string())

    def test_unknown_type_rejected(self):
        with self.assertRaises(ValueError):
            BranchAnnouncement(
                prerotated_key_hash=_PRE,
                twice_prerotated_key_hash=_TWICE,
                type="bogus",
            )


if __name__ == "__main__":
    unittest.main(argv=["first-arg-is-ignored"], exit=False)


class TestBranchAnnouncementPQ(unittest.TestCase):
    def test_invalid_pq_hex(self):
        with self.assertRaises(ValueError) as ctx:
            BranchAnnouncement(
                prerotated_key_hash=_PRE,
                twice_prerotated_key_hash=_TWICE,
                public_key="zz",
            )
        self.assertIn("hex encoded", str(ctx.exception))

    def test_invalid_pq_length(self):
        with self.assertRaises(ValueError) as ctx:
            BranchAnnouncement(
                prerotated_key_hash=_PRE,
                twice_prerotated_key_hash=_TWICE,
                public_key="aa",
            )
        self.assertIn("1952-byte", str(ctx.exception))
