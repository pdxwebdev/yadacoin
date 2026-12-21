"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import time
import unittest

import yadacoin.core.config
from yadacoin.core.chain import CHAIN
from yadacoin.core.config import Config
from yadacoin.core.dualrotation import (
    KELRotationElement,
    rotations_to_string,
    validate_rotations,
)
from yadacoin.core.keyrotation import derive_secure_path
from yadacoin.core.transaction import (
    InvalidTransactionException,
    InvalidTransactionSignatureException,
    Transaction,
)
from yadacoin.core.transactionutils import TU

from ..test_setup import AsyncTestCase


def _key_chain(count=4, seed=None):
    """Deterministic forward-derived KEL key chain Kn+1 .. Kn+count."""
    private_key = seed or bytes(range(1, 33))
    chain_code = bytes(range(33, 65))
    keys = []
    current = {"private_key": private_key, "chain_code": chain_code}
    for _ in range(count):
        current = derive_secure_path(
            current["private_key"], current["chain_code"], "dual-rotation-test"
        )
        keys.append(current)
    return keys


_TIP_PKH = "1TipPublicKeyHashTipPublicKeyHashTipPub"


def _elements(keys, reveals=True):
    from bitcoin.wallet import P2PKHBitcoinAddress
    from coincurve import PrivateKey as CcPrivateKey

    def _addr(index):
        pub = CcPrivateKey(keys[index]["private_key"]).public_key.format(
            compressed=True
        )
        return str(P2PKHBitcoinAddress.from_pubkey(pub)), pub.hex()

    elements = []
    previous_key_hash = _TIP_PKH
    for index in range(len(keys) - 2):
        public_key_hash, public_key = _addr(index)
        elements.append(
            KELRotationElement(
                public_key_hash=public_key_hash,
                prerotated_key_hash=_addr(index + 1)[0],
                twice_prerotated_key_hash=_addr(index + 2)[0],
                public_key=public_key if reveals else "",
                signature=f"sig{index}" if (index and reveals) else "",
                prev_public_key_hash=previous_key_hash,
            )
        )
        previous_key_hash = public_key_hash
    return elements


class MockTip:
    def __init__(self, public_key_hash, counter=5):
        self.public_key_hash = public_key_hash
        self.prerotated_key_hash = "1TipPrerotatedPrerotatedPrerotatedPrerota"
        self.twice_prerotated_key_hash = "1TipTwicePrerotatedTwicePrerotatedTwice"
        self.counter = counter
        self.inception_public_key_hash = "1InceptionPublicKeyHashInceptionPublic"


class TestKELRotationElement(unittest.TestCase):
    def test_to_dict_round_trip(self):
        element = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            public_key="02aa",
            signature="sig",
        )
        self.assertEqual(
            KELRotationElement.from_dict(element.to_dict()).to_dict(),
            element.to_dict(),
        )

    def test_to_dict_omits_empty_reveal_fields(self):
        element = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
        )
        self.assertEqual(
            element.to_dict(),
            {
                "prev_public_key_hash": "",
                "public_key_hash": "A",
                "prerotated_key_hash": "B",
                "twice_prerotated_key_hash": "C",
            },
        )

    def test_to_string_is_field_labelled(self):
        element = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
        )
        self.assertEqual(
            element.to_string(),
            "public_key_hash=A;prerotated_key_hash=B;twice_prerotated_key_hash=C",
        )

    def test_to_string_excludes_signature_for_hash_preimage(self):
        element = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            public_key="02aa",
            signature="sig",
        )
        self.assertNotIn("signature=", element.to_string(include_signature=False))
        self.assertIn("signature=sig", element.to_string())
        self.assertNotIn("signature=", rotations_to_string([element, element]))

    def test_from_list_accepts_dicts_and_instances(self):
        raw = {
            "public_key_hash": "A",
            "prerotated_key_hash": "B",
            "twice_prerotated_key_hash": "C",
        }
        element = KELRotationElement(**raw)
        self.assertEqual(len(KELRotationElement.from_list([raw, element])), 2)
        self.assertEqual(KELRotationElement.from_list(None), [])
        with self.assertRaises(ValueError):
            KELRotationElement.from_list("not-a-list")
        with self.assertRaises(ValueError):
            KELRotationElement.from_dict(["not", "a", "dict"])

    def test_element_zero_requires_public_key_and_no_signature(self):
        missing = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
        )
        with self.assertRaises(ValueError):
            missing.validate(0)
        signed = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            public_key="02aa",
            signature="sig",
        )
        with self.assertRaises(ValueError):
            signed.validate(0)
        valid = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            public_key="02aa",
        )
        self.assertIsNone(valid.validate(0))

    def test_later_element_requires_reveal_and_signature(self):
        element = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            public_key="02aa",
        )
        with self.assertRaises(ValueError):
            element.validate(1)
        element.prev_public_key_hash = "Z"
        element.signature = "sig"
        self.assertTrue(element.validate(1))
        element.prev_public_key_hash = ""
        with self.assertRaises(ValueError):
            element.validate(1)

    def test_to_dict_includes_prev_link_on_every_element(self):
        first = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            prev_public_key_hash="Z",
        )
        second = KELRotationElement(
            public_key_hash="B",
            prerotated_key_hash="C",
            twice_prerotated_key_hash="D",
            prev_public_key_hash="A",
        )
        self.assertEqual(first.to_dict()["prev_public_key_hash"], "Z")
        self.assertEqual(second.to_dict()["prev_public_key_hash"], "A")
        # prev_public_key_hash stays out of the hash preimage fragment
        self.assertNotIn("prev_public_key_hash", first.to_string())

    def test_missing_hash_field_rejected(self):
        element = KELRotationElement(public_key_hash="A", prerotated_key_hash="B")
        with self.assertRaises(ValueError):
            element.validate(0)

    def test_self_prerotation_rejected(self):
        element = KELRotationElement(
            public_key_hash="A",
            prerotated_key_hash="A",
            twice_prerotated_key_hash="C",
        )
        with self.assertRaises(ValueError):
            element.validate(0)

    def test_matches_public_key(self):
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CcPrivateKey

        keys = _key_chain(1)
        pub = CcPrivateKey(keys[0]["private_key"]).public_key.format(compressed=True)
        check = KELRotationElement(
            public_key_hash=str(P2PKHBitcoinAddress.from_pubkey(pub)),
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            public_key=pub.hex(),
        )
        self.assertTrue(check.matches_public_key())
        mismatch = KELRotationElement(
            public_key_hash="1MismatchMismatchMismatchMismatchMismat",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            public_key=pub.hex(),
        )
        self.assertFalse(mismatch.matches_public_key())
        self.assertFalse(KELRotationElement(public_key_hash="A").matches_public_key())


class TestValidateRotations(unittest.TestCase):
    def _linked(self, count=2):
        # Chain of real secp keys satisfying pre[i] == pkh[i+1],
        # twice[i] == pre[i+1], with matching key reveals.
        return _elements(_key_chain(count + 2))

    def test_valid_pair(self):
        self.assertTrue(validate_rotations(self._linked(2), max_rotations=4))

    def test_single_rotation_rejected(self):
        with self.assertRaises(ValueError):
            validate_rotations(self._linked(1), max_rotations=4)

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            validate_rotations([], max_rotations=4)

    def test_cap_enforced(self):
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(self._linked(5), max_rotations=4)
        self.assertIn("maximum", str(ctx.exception))

    def test_broken_prerotated_link_rejected(self):
        rotations = self._linked(2)
        rotations[1].public_key_hash = " unrelated"
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(rotations, max_rotations=4)
        self.assertIn("not linked", str(ctx.exception))

    def test_broken_twice_prerotated_link_rejected(self):
        rotations = self._linked(3)
        rotations[1].prerotated_key_hash = "wrong"
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(rotations, max_rotations=4)
        self.assertIn("not linked", str(ctx.exception))

    def test_non_string_hash_field_rejected(self):
        rotations = self._linked(2)
        rotations[0].public_key_hash = 123
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(rotations, max_rotations=4)
        self.assertIn("must be a string", str(ctx.exception))

    def test_same_hash_twice_rejected(self):
        rotations = self._linked(2)
        rotations[1].twice_prerotated_key_hash = rotations[1].public_key_hash
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(rotations, max_rotations=4)
        self.assertIn("same key hash twice", str(ctx.exception))

    def test_missing_public_key_reveal_rejected(self):
        rotations = self._linked(2)
        rotations[1].public_key = ""
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(rotations, max_rotations=4)
        self.assertIn("must reveal its public_key", str(ctx.exception))

    def test_no_reveal_mode_rejects_revealed_key(self):
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(self._linked(2), max_rotations=4, reveals_keys=False)
        self.assertIn("must not carry public_key", str(ctx.exception))

    def test_broken_prev_public_key_hash_link_rejected(self):
        rotations = self._linked(2)
        rotations[1].prev_public_key_hash = "wrong-tip"
        with self.assertRaises(ValueError) as ctx:
            validate_rotations(rotations, max_rotations=4)
        self.assertIn("prev_public_key_hash", str(ctx.exception))

    def test_single_rotation_allowed_with_explicit_minimum(self):
        self.assertTrue(
            validate_rotations(self._linked(1), max_rotations=4, min_rotations=1)
        )

    def test_repeated_key_hash_rejected(self):
        rotations = self._linked(3)
        rotations[2].public_key_hash = rotations[0].public_key_hash
        with self.assertRaises(ValueError):
            validate_rotations(rotations, max_rotations=4)


class TestMultiRotationChainConstants(unittest.TestCase):
    def test_fork_helper_boundaries(self):
        self.assertFalse(
            CHAIN.multi_rotation_fork_active(CHAIN.KEL_MULTI_ROTATION_FORK - 1)
        )
        self.assertTrue(CHAIN.multi_rotation_fork_active(CHAIN.KEL_MULTI_ROTATION_FORK))
        self.assertFalse(CHAIN.multi_rotation_fork_active(None))
        self.assertFalse(CHAIN.multi_rotation_fork_active("not-a-height"))

    def test_pair_removal_is_a_later_height(self):
        self.assertGreater(
            CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK, CHAIN.KEL_MULTI_ROTATION_FORK
        )
        self.assertFalse(
            CHAIN.rotation_pair_removal_active(CHAIN.KEL_MULTI_ROTATION_FORK)
        )
        self.assertTrue(
            CHAIN.rotation_pair_removal_active(CHAIN.KEL_ROTATION_PAIR_REMOVAL_FORK)
        )
        self.assertFalse(CHAIN.rotation_pair_removal_active("nope"))

    def test_version_and_cap_are_ints(self):
        self.assertEqual(CHAIN.MULTI_ROTATION_TXN_VERSION, 8)
        self.assertGreaterEqual(CHAIN.MAX_ROTATIONS_PER_TXN, 2)
        self.assertIsInstance(CHAIN.KEL_MULTI_ROTATION_FORK, int)


class TestTransactionRotations(AsyncTestCase):
    async def asyncSetUp(self):
        yadacoin.core.config.CONFIG = Config()
        yadacoin.core.config.CONFIG.network = "regnet"

    @staticmethod
    def _signer_pub(keys):
        from coincurve import PrivateKey as CcPrivateKey

        return (
            CcPrivateKey(keys[0]["private_key"])
            .public_key.format(compressed=True)
            .hex()
        )

    def _txn(self, keys=None, **kwargs):
        keys = keys or _key_chain(4)
        elements = _elements(keys)
        return elements, Transaction(
            txn_time=int(time.time()),
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key=self._signer_pub(keys),
            public_key_hash=elements[0].public_key_hash,
            prerotated_key_hash=elements[0].prerotated_key_hash,
            twice_prerotated_key_hash=elements[0].twice_prerotated_key_hash,
            prev_public_key_hash=_TIP_PKH,
            rotations=elements,
            **kwargs,
        )

    async def test_rotations_round_trip_through_dict(self):
        elements, txn = self._txn()
        serialized = txn.to_dict()
        self.assertNotIn("rotations", serialized)
        self.assertEqual(serialized["version"], CHAIN.MULTI_ROTATION_TXN_VERSION)
        self.assertEqual(serialized["public_key"], txn.public_key)
        self.assertEqual(serialized["public_key_hash"], elements[0].public_key_hash)
        self.assertEqual(
            serialized["confirming_public_key_hash"], elements[1].public_key_hash
        )
        self.assertEqual(
            serialized["confirming_public_key"], elements[1].public_key
        )
        self.assertEqual(serialized["confirming_signature"], elements[1].signature)
        self.assertEqual(
            serialized["confirming_prev_public_key_hash"],
            elements[0].public_key_hash,
        )
        restored = Transaction.from_dict(serialized)
        self.assertEqual(
            [e.to_dict() for e in restored.rotations],
            [e.to_dict() for e in elements],
        )
        self.assertEqual(restored.public_key_hash, elements[0].public_key_hash)
        self.assertEqual(
            restored.prev_public_key_hash, elements[0].prev_public_key_hash
        )
        self.assertEqual(await txn.generate_hash(), await restored.generate_hash())

    async def test_single_rotation_v8_omits_confirming_fields(self):
        keys = _key_chain(4)
        element = _elements(keys)[0]
        txn = Transaction(
            txn_time=int(time.time()),
            version=8,
            public_key=self._signer_pub(keys),
            public_key_hash=element.public_key_hash,
            prerotated_key_hash=element.prerotated_key_hash,
            twice_prerotated_key_hash=element.twice_prerotated_key_hash,
            prev_public_key_hash=_TIP_PKH,
        )
        serialized = txn.to_dict()
        self.assertNotIn("rotations", serialized)
        self.assertEqual(serialized["confirming_public_key_hash"], "")
        self.assertEqual(serialized["confirming_public_key"], "")
        self.assertEqual(serialized["confirming_signature"], "")
        restored = Transaction.from_dict(serialized)
        self.assertEqual(len(restored.rotations), 1)
        self.assertEqual(await txn.generate_hash(), await restored.generate_hash())

    async def test_v8_to_dict_keeps_flat_kel_fields_for_non_kel_txn(self):
        txn = Transaction(txn_time=int(time.time()), version=8)
        serialized = txn.to_dict()
        for field in (
            "public_key_hash",
            "prerotated_key_hash",
            "twice_prerotated_key_hash",
            "prev_public_key_hash",
        ):
            self.assertIn(field, serialized)
            self.assertEqual(serialized[field], "")
        self.assertEqual(Transaction.from_dict(serialized).rotations, [])

    async def test_legacy_rotations_array_form_is_accepted(self):
        elements, txn = self._txn()
        legacy = dict(txn.to_dict())
        for key in list(legacy):
            if key.startswith("confirming_"):
                legacy.pop(key)
        legacy["rotations"] = [e.to_dict() for e in elements]
        for element in legacy["rotations"]:
            element.pop("prev_public_key_hash", None)
        restored = Transaction.from_dict(legacy)
        self.assertEqual(
            restored.prev_public_key_hash, elements[0].prev_public_key_hash
        )
        self.assertEqual(
            restored.rotations[1].prev_public_key_hash,
            elements[0].public_key_hash,
        )
        self.assertEqual(await txn.generate_hash(), await restored.generate_hash())

    async def test_legacy_root_mismatch_is_rejected(self):
        elements, txn = self._txn()
        legacy = dict(txn.to_dict())
        legacy["rotations"] = [e.to_dict() for e in elements]
        legacy["public_key_hash"] = "1MismatchMismatchMismatchMismatchMismat"
        with self.assertRaises(InvalidTransactionException):
            Transaction.from_dict(legacy)

    async def test_legacy_root_only_single_step_is_migrated(self):
        txn = Transaction(
            txn_time=123,
            version=8,
            public_key=self._signer_pub(_key_chain(1)),
            public_key_hash="A",
            prerotated_key_hash="B",
            twice_prerotated_key_hash="C",
            prev_public_key_hash="Z",
        )
        legacy = {
            "time": 123,
            "version": 8,
            "public_key": txn.public_key,
            "public_key_hash": "A",
            "prerotated_key_hash": "B",
            "twice_prerotated_key_hash": "C",
            "prev_public_key_hash": "Z",
            "inputs": [],
            "outputs": [],
            "fee": 0,
            "masternode_fee": 0,
            "hash": "h",
        }
        restored = Transaction.from_dict(legacy)
        self.assertEqual(len(restored.rotations), 1)
        self.assertEqual(restored.rotations[0].prev_public_key_hash, "Z")
        self.assertEqual(
            restored.to_dict()["prev_public_key_hash"], "Z"
        )
        self.assertNotIn("rotations", restored.to_dict())
        self.assertEqual(restored.to_dict()["public_key_hash"], "A")

    async def test_legacy_transaction_has_no_rotations_key(self):
        txn = Transaction(txn_time=int(time.time()), version=7)
        self.assertNotIn("rotations", txn.to_dict())
        self.assertFalse(txn.rotations)
        self.assertFalse(txn.is_multi_rotation())

    async def test_are_kel_fields_populated_and_slot_scoped(self):
        _elements, txn = self._txn()
        self.assertTrue(txn.are_kel_fields_populated())
        self.assertTrue(txn.is_kel_slot_scoped())
        self.assertTrue(txn.is_multi_rotation())

    async def test_kel_rotation_slots_chains_through_elements(self):
        elements, txn = self._txn()
        slots = txn.kel_rotation_slots()
        self.assertEqual(len(slots), 2)
        self.assertEqual(
            slots[0], (txn.prev_public_key_hash, elements[0].public_key_hash)
        )
        self.assertEqual(
            slots[1], (elements[0].public_key_hash, elements[1].public_key_hash)
        )

    async def test_legacy_scalar_slot_behaviour_unchanged(self):
        txn = Transaction(
            version=7,
            public_key_hash="A",
            prerotated_key_hash="B",
            prev_public_key_hash="Z",
        )
        self.assertEqual(txn.kel_rotation_slots(), [("Z", "A")])

    async def test_slot_collision_detected_on_second_element(self):
        elements, txn = self._txn()
        rival = Transaction(
            version=CHAIN.MULTI_ROTATION_TXN_VERSION,
            public_key_hash=elements[1].public_key_hash,
            prerotated_key_hash=elements[1].prerotated_key_hash,
            twice_prerotated_key_hash=elements[1].twice_prerotated_key_hash,
            prev_public_key_hash=elements[0].public_key_hash,
            rotations=[elements[1]],
        )
        rival.transaction_signature = "other"
        self.assertTrue(txn.kel_slot_matches(rival))
        self.assertTrue(txn.kel_slot_in_batch([rival]))

    async def test_v8_hash_includes_rotations_and_is_stable(self):
        elements, txn = self._txn()
        txn.hash = await txn.generate_hash()
        self.assertEqual(txn.hash, await txn.generate_hash())
        txn.confirming_public_key = "ff" + txn.confirming_public_key[2:]
        self.assertNotEqual(txn.hash, await txn.generate_hash())

    async def test_v8_hash_differs_from_v7_with_same_scalars(self):
        elements, txn = self._txn()
        v8_hash = await txn.generate_hash()
        txn.version = 7
        self.assertNotEqual(v8_hash, await txn.generate_hash())

    async def test_element_signatures_are_not_in_hash_preimage(self):
        elements, txn = self._txn()
        txn.hash = await txn.generate_hash()
        for index, element in enumerate(elements):
            if index == 0:
                continue
            element.signature = f"signature-for-{index}"
        self.assertEqual(txn.hash, await txn.generate_hash())

    async def test_validate_rotations_structure_requires_scalar_mirror(self):
        elements, txn = self._txn()
        txn.public_key_hash = "1MismatchMismatchMismatchMismatchMismat"
        with self.assertRaises(ValueError):
            txn.validate_rotations_structure()

    async def test_expand_multi_rotation_events_matches_legacy_pair(self):
        elements, txn = self._txn()
        txn.counter = 5
        halves = txn.expand_multi_rotation_events()
        self.assertEqual(len(halves), 2)
        unconfirmed, confirming = halves
        self.assertEqual(unconfirmed.version, 7)
        self.assertEqual(unconfirmed.public_key_hash, elements[0].public_key_hash)
        self.assertEqual(
            unconfirmed.prerotated_key_hash, elements[0].prerotated_key_hash
        )
        self.assertEqual(unconfirmed.counter, 5)
        self.assertEqual(confirming.counter, 6)
        self.assertEqual(confirming.prev_public_key_hash, elements[0].public_key_hash)
        self.assertEqual(confirming.public_key_hash, elements[1].public_key_hash)
        self.assertEqual(confirming.public_key, elements[1].public_key)
        self.assertEqual(confirming.inputs, [])
        self.assertEqual(confirming.outputs, [])
        self.assertEqual(confirming.fee, 0.0)
        self.assertEqual(confirming.rotations, [])
        # The fused transaction itself is untouched by expansion.
        self.assertEqual(len(txn.rotations), 2)
        self.assertEqual(txn.version, CHAIN.MULTI_ROTATION_TXN_VERSION)

    async def test_expand_legacy_transaction_returns_itself(self):
        txn = Transaction(version=7, public_key_hash="A")
        self.assertEqual(txn.expand_multi_rotation_events(), [])

    async def test_verify_rotation_signatures_rejects_missing_signature(self):
        _elements, txn = self._txn()
        txn.hash = await txn.generate_hash()
        with self.assertRaises(InvalidTransactionSignatureException):
            txn.verify_rotation_signatures()

    async def test_verify_multi_rotation_rejects_before_fork(self):
        _elements, txn = self._txn()
        txn.hash = await txn.generate_hash()
        block = type("B", (), {"index": CHAIN.KEL_MULTI_ROTATION_FORK - 1})()
        with self.assertRaises(InvalidTransactionException) as ctx:
            await txn._verify_multi_rotation(txn.hash, block)
        self.assertIn("not allowed before fork", str(ctx.exception))

    async def test_verify_multi_rotation_rejects_bad_version(self):
        _elements, txn = self._txn()
        txn.version = 7
        block = type("B", (), {"index": CHAIN.KEL_MULTI_ROTATION_FORK})()
        with self.assertRaises(InvalidTransactionException):
            await txn._verify_multi_rotation(txn.hash, block)


class TestMultiRotationBuild(unittest.TestCase):
    def test_chain_constant_names_exist(self):
        self.assertTrue(hasattr(CHAIN, "KEL_MULTI_ROTATION_FORK"))
        self.assertTrue(hasattr(CHAIN, "MAX_ROTATIONS_PER_TXN"))


class TestBuildMultiRotationTxn(AsyncTestCase):
    async def asyncSetUp(self):
        yadacoin.core.config.CONFIG = Config()
        yadacoin.core.config.CONFIG.network = "regnet"

    async def test_builder_produces_verifiable_multi_rotation_txn(self):
        keys = _key_chain(4)
        tip_pkh = "1TipPublicKeyHashTipPublicKeyHashTipPub"
        tip = MockTip(tip_pkh, counter=3)
        txn = await TU.build_multi_rotation_txn(
            tip,
            keys,
            outputs=[
                {"to": "1RecipientRecipientRecipientRecipientRecip", "value": 1.5}
            ],
            fee=0.0,
        )
        self.assertEqual(txn.version, CHAIN.MULTI_ROTATION_TXN_VERSION)
        self.assertEqual(len(txn.rotations), 2)
        self.assertEqual(txn.prev_public_key_hash, tip_pkh)
        self.assertEqual(txn.counter, 4)
        self.assertEqual(txn.inception_public_key_hash, tip.inception_public_key_hash)
        self.assertTrue(txn.rotations[1].signature)
        self.assertEqual(txn.rotations[0].signature, "")
        from coincurve import PrivateKey as _CcPrivateKey

        self.assertEqual(
            txn.rotations[0].public_key,
            _CcPrivateKey(keys[0]["private_key"])
            .public_key.format(compressed=True)
            .hex(),
        )
        # Scalar KEL fields mirror element 0 so existing indexes keep working.
        self.assertEqual(txn.public_key_hash, txn.rotations[0].public_key_hash)
        self.assertEqual(txn.prerotated_key_hash, txn.rotations[0].prerotated_key_hash)
        self.assertEqual(
            txn.twice_prerotated_key_hash, txn.rotations[0].twice_prerotated_key_hash
        )
        txn.verify_rotation_signatures()
        txn.validate_rotations_structure()
        self.assertEqual(txn.hash, await txn.generate_hash())
        # The transaction-level signer is the revealed key of element 0.
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CcPrivateKey

        expected = str(
            P2PKHBitcoinAddress.from_pubkey(
                CcPrivateKey(keys[0]["private_key"]).public_key.format(compressed=True)
            )
        )
        self.assertEqual(expected, txn.public_key_hash)

    async def test_builder_supports_two_rotations(self):
        keys = _key_chain(4)
        tip = MockTip("1TipPublicKeyHashTipPublicKeyHashTipPub", counter=0)
        txn = await TU.build_multi_rotation_txn(
            tip, keys, outputs=[{"to": "1Recipient", "value": 0.5}]
        )
        self.assertEqual(len(txn.rotations), 2)
        self.assertTrue(validate_rotations(txn.rotations, CHAIN.MAX_ROTATIONS_PER_TXN))
        txn.verify_rotation_signatures()

    async def test_builder_rejects_too_few_keys(self):
        keys = _key_chain(3)
        tip = MockTip("1TipPublicKeyHashTipPublicKeyHashTipPub")
        with self.assertRaises(ValueError):
            await TU.build_multi_rotation_txn(
                tip, keys, outputs=[{"to": "1Recipient", "value": 1}]
            )

    async def test_builder_rejects_more_than_the_cap(self):
        keys = _key_chain(CHAIN.MAX_ROTATIONS_PER_TXN + 3)
        tip = MockTip("1Tip")
        with self.assertRaises(ValueError):
            await TU.build_multi_rotation_txn(
                tip, keys, outputs=[{"to": "1Recipient", "value": 1}]
            )


def _addr_of(private_key_bytes):
    from bitcoin.wallet import P2PKHBitcoinAddress
    from coincurve import PrivateKey as CcPrivateKey

    pub = CcPrivateKey(private_key_bytes).public_key.format(compressed=True)
    return str(P2PKHBitcoinAddress.from_pubkey(pub)), pub.hex()


def _tip_txn(tip_private_key, tip_pkh, next_pre_pkh, next_twice_pkh, prev_addr):
    """A legacy confirming-shaped tip transaction linking to the next KEL step."""
    from yadacoin.core.transaction import Output

    _, pub_hex = _addr_of(tip_private_key)
    tip = Transaction(
        txn_time=int(time.time()) - 600,
        public_key=pub_hex,
        prerotated_key_hash=next_pre_pkh,
        twice_prerotated_key_hash=next_twice_pkh,
        public_key_hash=tip_pkh,
        prev_public_key_hash=prev_addr,
        outputs=[Output(to=next_pre_pkh, value=0.0)],
        relationship="",
    )
    return tip


class TestMultiRotationVerification(AsyncTestCase):
    async def asyncSetUp(self):
        yadacoin.core.config.CONFIG = Config()
        Config().network = "regnet"
        from ..test_setup import ensure_test_mongo

        Config().mongo = ensure_test_mongo()

        class AppLog:
            def warning(self, *a, **k):
                pass

            def info(self, *a, **k):
                pass

            def debug(self, *a, **k):
                pass

            def error(self, *a, **k):
                pass

        Config().app_log = AppLog()

    async def _build_fused(self, outputs=None):
        keys = _key_chain(4)
        tip_keys = _key_chain(1, seed=bytes(range(201, 233)))
        tip_pkh, _ = _addr_of(tip_keys[0]["private_key"])
        tip = MockTip(tip_pkh, counter=3)
        txn = await TU.build_multi_rotation_txn(
            tip,
            keys,
            outputs=outputs
            or [{"to": "1RecipientRecipientRecipientRecipientRecip", "value": 1.5}],
            fee=0.0,
        )
        tip_prev_keys = _key_chain(1, seed=bytes(range(101, 133)))
        tip_prev_pkh, _ = _addr_of(tip_prev_keys[0]["private_key"])
        halves = txn.expand_multi_rotation_events()
        tip_tx = _tip_txn(
            tip_keys[0]["private_key"],
            tip_pkh,
            halves[0].public_key_hash,
            halves[0].prerotated_key_hash,
            tip_prev_pkh,
        )
        return txn, halves, tip_tx

    async def test_expand_marks_synthesized_halves(self):
        txn, halves, _ = await self._build_fused()
        self.assertEqual(len(halves), 2)
        self.assertEqual([h._rotation_index for h in halves], [0, 1])
        self.assertTrue(all(h._synthesized_from_rotation for h in halves))
        self.assertIs(halves[0]._rotation_siblings[1], halves[1])
        self.assertEqual(halves[1].prev_public_key_hash, halves[0].public_key_hash)
        self.assertEqual(halves[1].inputs, [])
        self.assertEqual(halves[1].outputs, [])
        self.assertEqual(halves[0].inputs, txn.inputs)

    async def test_iter_key_event_txns_legacy_passthrough(self):
        from yadacoin.core.keyeventlog import iter_key_event_txns

        txn, _, _ = await self._build_fused()
        legacy = Transaction.from_dict(txn.to_dict())
        legacy.version = 7
        legacy.rotations = []
        self.assertEqual(iter_key_event_txns(legacy), [legacy])

    async def test_halves_hash_link_and_classify(self):
        from yadacoin.core.keyeventlog import (
            KeyEventFlag,
            classify_key_event_flag,
            kel_hash_links_ok,
        )

        txn, halves, tip_tx = await self._build_fused()
        kel_hash_links_ok(tip_tx, halves[0])
        kel_hash_links_ok(halves[0], halves[1])
        self.assertEqual(classify_key_event_flag(halves[0]), KeyEventFlag.UNCONFIRMED)
        self.assertEqual(classify_key_event_flag(halves[1]), KeyEventFlag.CONFIRMING)

    async def test_verify_kel_step_accepts_fused_txn_and_list(self):
        from yadacoin.core.keyeventlog import verify_kel_step

        txn, halves, tip_tx = await self._build_fused()
        verify_kel_step(tip_tx, txn)
        verify_kel_step(tip_tx, halves)
        verify_kel_step(tip_tx, halves[0])

    async def test_mislinked_fused_txn_rejected(self):
        from yadacoin.core.keyeventlog import KELException, verify_kel_step

        txn, halves, tip_tx = await self._build_fused()
        other_keys = _key_chain(1, seed=bytes(range(55, 87)))
        other_pkh, _ = _addr_of(other_keys[0]["private_key"])
        txn.rotations = txn.rotations.__class__(
            [
                txn.rotations[0],
                txn.rotations[1].__class__(
                    public_key_hash=txn.rotations[1].public_key_hash,
                    prerotated_key_hash=other_pkh,
                    twice_prerotated_key_hash=txn.rotations[
                        1
                    ].twice_prerotated_key_hash,
                    public_key=txn.rotations[1].public_key,
                    signature=txn.rotations[1].signature,
                ),
            ]
        )
        tampered = txn.expand_multi_rotation_events()
        with self.assertRaises(KELException):
            verify_kel_step(tip_tx, tampered)
        with self.assertRaises(KELException):
            verify_kel_step(tip_tx, txn)

    async def test_halves_verify_through_key_event(self):
        from yadacoin.core.keyeventlog import (
            KeyEvent,
            KeyEventFlag,
            KeyEventChainStatus,
        )

        txn, halves, tip_tx = await self._build_fused()
        for half, flag in (
            (halves[0], KeyEventFlag.UNCONFIRMED),
            (halves[1], KeyEventFlag.CONFIRMING),
        ):
            ke = KeyEvent(half, flag=flag, status=KeyEventChainStatus.MEMPOOL)
            await ke.verify(batch_txns=[tip_tx])

    async def test_sibling_parent_lookup(self):
        from yadacoin.core.keyeventlog import (
            KeyEvent,
            KeyEventFlag,
            KeyEventChainStatus,
        )

        txn, halves, tip_tx = await self._build_fused()
        ke = KeyEvent(
            halves[1], flag=KeyEventFlag.CONFIRMING, status=KeyEventChainStatus.MEMPOOL
        )
        onchain = await ke.get_onchain_parent()
        mempool = await ke.get_mempool_parent()
        self.assertIs(onchain["key_event"].txn, halves[0])
        self.assertIs(mempool["key_event"].txn, halves[0])
        tip_ke = KeyEvent(
            halves[0], flag=KeyEventFlag.UNCONFIRMED, status=KeyEventChainStatus.MEMPOOL
        )
        sibling = await tip_ke.get_onchain_parent()
        self.assertTrue(
            sibling is None
            or sibling.get("key_event") is None
            or sibling["key_event"].txn is not halves[0]
        )

    async def test_verify_confirming_skips_single_output_rule_for_synthesized(self):
        from unittest.mock import MagicMock

        from yadacoin.core.keyeventlog import (
            KeyEvent,
            KeyEventChainStatus,
            KeyEventFlag,
            KeyEventSingleOutputException,
        )

        txn, halves, tip_tx = await self._build_fused()
        latest = MagicMock()
        latest.prerotated_key_hash = halves[0].prerotated_key_hash
        synthesized = KeyEvent(
            halves[1], flag=KeyEventFlag.CONFIRMING, status=KeyEventChainStatus.MEMPOOL
        )
        # No exception despite zero outputs on the synthesized half.
        synthesized.verify_confirming(latest)
        legacy = Transaction.from_dict(halves[1].to_dict())
        legacy._synthesized_from_rotation = False
        legacy._rotation_index = None
        legacy._rotation_siblings = None
        legacy.outputs = []
        legacy_ke = KeyEvent(
            legacy, flag=KeyEventFlag.CONFIRMING, status=KeyEventChainStatus.MEMPOOL
        )
        with self.assertRaises(KeyEventSingleOutputException):
            legacy_ke.verify_confirming(latest)

    async def test_init_async_accepts_linked_fused_txn(self):
        from yadacoin.core.keyeventlog import (
            KELHashCollection,
            KeyEvent,
            KeyEventFlag,
            KeyEventLog,
            KeyEventChainStatus,
        )

        txn, halves, tip_tx = await self._build_fused()
        collection = KELHashCollection()
        collection.add(txn)
        key_event = KeyEvent(
            txn, flag=KeyEventFlag.UNCONFIRMED, status=KeyEventChainStatus.MEMPOOL
        )
        try:
            kel = await KeyEventLog.init_async(
                key_event,
                collection,
                batch_txns=[tip_tx],
                use_mempool=False,
            )
        except Exception as exc:
            self.fail(f"fused txn rejected by init_async: {exc!r}")
        self.assertIsNotNone(kel)

    async def test_init_async_rejects_mislinked_fused_txn(self):
        from yadacoin.core.keyeventlog import (
            KELException,
            KELHashCollection,
            KeyEvent,
            KeyEventFlag,
            KeyEventLog,
            KeyEventChainStatus,
        )

        txn, halves, tip_tx = await self._build_fused()
        other_keys = _key_chain(1, seed=bytes(range(77, 109)))
        other_pkh, _ = _addr_of(other_keys[0]["private_key"])
        txn.rotations[1].prerotated_key_hash = other_pkh
        collection = KELHashCollection()
        collection.add(txn)
        key_event = KeyEvent(
            txn, flag=KeyEventFlag.UNCONFIRMED, status=KeyEventChainStatus.MEMPOOL
        )
        with self.assertRaises(KELException):
            await KeyEventLog.init_async(
                key_event,
                collection,
                batch_txns=[tip_tx],
                use_mempool=False,
            )

    async def test_pre_fork_v8_rejected_everywhere(self):
        txn, _, _ = await self._build_fused()
        with self.assertRaises(InvalidTransactionException):
            await txn.verify(mempool=True, check_multi_rotation=False)
        with self.assertRaises(InvalidTransactionException):
            await txn.verify(block=None, check_multi_rotation=False)
        # v8 with rotations but fork inactive via explicit False also blocks hashing path
        with self.assertRaises(InvalidTransactionException):
            await txn._verify_multi_rotation("00" * 32, None, False)

    async def test_fork_active_v8_passes_gate(self):
        txn, _, _ = await self._build_fused(
            outputs=[{"to": "1RecipientRecipientRecipientRecipientRecip", "value": 0.0}]
        )
        self.assertTrue(await txn._verify_multi_rotation(txn.hash, None, True))

    async def test_v8_without_rotations_rejected(self):
        txn, _, _ = await self._build_fused()
        stripped = Transaction.from_dict(txn.to_dict())
        stripped.version = CHAIN.MULTI_ROTATION_TXN_VERSION
        stripped.rotations = []
        with self.assertRaises(InvalidTransactionException):
            await stripped._verify_multi_rotation("00" * 32, None, True)

    async def test_rotations_on_legacy_version_rejected(self):
        txn, _, _ = await self._build_fused()
        txn.version = 7
        with self.assertRaises(InvalidTransactionException):
            await txn._verify_multi_rotation(txn.hash, None, True)

    async def test_augmenter_registers_synthesized_halves(self):
        from yadacoin.core.keyeventlog import (
            KELHashCollection,
            _augment_hash_collection,
            iter_key_event_txns,
        )

        txn, halves, _ = await self._build_fused()
        base = KELHashCollection()
        base.add(txn)
        merged = _augment_hash_collection(base, iter_key_event_txns(txn))
        self.assertIn(halves[1].public_key_hash, merged.public_key_hashes)
        self.assertIn(halves[1].prerotated_key_hash, merged.prerotated_key_hashes)
        self.assertIn(
            halves[1].twice_prerotated_key_hash, merged.twice_prerotated_key_hashes
        )


class TestBuildMultiRotationTxnWithInputs(AsyncTestCase):
    async def asyncSetUp(self):
        yadacoin.core.config.CONFIG = Config()
        Config().network = "regnet"

    async def test_builder_with_inputs_adds_change_output(self):
        from yadacoin.core.transaction import Input, Output

        keys = _key_chain(4)
        tip = MockTip("1TipPublicKeyHashTipPublicKeyHashTipPub", counter=3)
        funding = Transaction(
            outputs=[Output(to="1FunderFunderFunderFunderFunderFunderFun", value=2.0)]
        )
        txn = await TU.build_multi_rotation_txn(
            tip,
            keys,
            outputs=[
                {"to": "1RecipientRecipientRecipientRecipientRecip", "value": 1.0}
            ],
            inputs=[Input(signature="00" * 32, input_txn=funding)],
            fee=0.25,
        )
        self.assertEqual(txn.outputs[0].to, txn.rotations[0].prerotated_key_hash)
        self.assertAlmostEqual(txn.outputs[0].value, 0.75)
        self.assertEqual(
            txn.outputs[1].to, "1RecipientRecipientRecipientRecipientRecip"
        )
        self.assertTrue(txn.inputs)
        txn.validate_rotations_structure()


class TestLegacyBuilderProductionGuard(AsyncTestCase):
    async def asyncSetUp(self):
        yadacoin.core.config.CONFIG = Config()
        Config().network = "mainnet"

    async def test_legacy_builder_rejects_production_network(self):
        keys = _key_chain(4)
        tip = MockTip("1TipPublicKeyHashTipPublicKeyHashTipPub")
        with self.assertRaises(ValueError) as ctx:
            await TU.build_multi_rotation_txn(
                tip, keys, outputs=[{"to": "1Recipient", "value": 1.0}]
            )
        self.assertIn("build_pq_multi_rotation_txn", str(ctx.exception))


class TestRotationSchemaHelpers(unittest.TestCase):
    def test_validate_prev_type_and_later_signature_branch(self):
        element = KELRotationElement("A", "B", "C")
        element.prev_public_key_hash = 5
        with self.assertRaises(ValueError) as ctx:
            element.validate(0)
        self.assertIn("prev_public_key_hash", str(ctx.exception))

        later = KELRotationElement("A", "B", "C", "02aa", "", "Z")
        with self.assertRaises(ValueError) as ctx:
            later.validate(1)
        self.assertIn("signature", str(ctx.exception))

    def test_first_rotation_dict_branches(self):
        from types import SimpleNamespace

        from yadacoin.core.dualrotation import first_rotation_dict

        self.assertIsNone(first_rotation_dict({}))
        self.assertEqual(first_rotation_dict({"rotations": [{"a": 1}]}), {"a": 1})
        self.assertIsNone(first_rotation_dict({"rotations": [object()]}))
        element = KELRotationElement("A", "B", "C")
        self.assertEqual(
            first_rotation_dict(SimpleNamespace(rotations=[element])),
            element.to_dict(),
        )
        self.assertIsNone(first_rotation_dict(SimpleNamespace(rotations=[])))
        self.assertIsNone(first_rotation_dict(SimpleNamespace(rotations=[object()])))

    def test_document_kel_field_branches(self):
        from types import SimpleNamespace

        from yadacoin.core.dualrotation import document_kel_field

        canonical = {"rotations": [{"public_key_hash": "ROT"}]}
        self.assertEqual(document_kel_field(canonical, "public_key_hash"), "ROT")
        self.assertEqual(
            document_kel_field(
                {"rotations": [{"public_key_hash": None}], "public_key_hash": "ROOT"},
                "public_key_hash",
            ),
            "ROOT",
        )
        self.assertEqual(
            document_kel_field({"public_key_hash": None}, "public_key_hash"), ""
        )
        self.assertIsNone(document_kel_field({}, "public_key_hash", None))

        obj = SimpleNamespace(
            rotations=[KELRotationElement("A", "B", "C", prev_public_key_hash="TIP")],
            public_key_hash="ROOT",
        )
        self.assertEqual(document_kel_field(obj, "public_key_hash"), "A")
        self.assertEqual(document_kel_field(obj, "prev_public_key_hash"), "TIP")
        self.assertEqual(
            document_kel_field(SimpleNamespace(rotations=[{"a": 1}]), "missing", "d"),
            "d",
        )
        self.assertEqual(
            document_kel_field(
                SimpleNamespace(public_key_hash="ROOT"), "public_key_hash", "d"
            ),
            "ROOT",
        )
        self.assertEqual(
            document_kel_field(SimpleNamespace(), "public_key_hash", "d"), "d"
        )

    def test_all_rotation_hash_values_branches(self):
        from types import SimpleNamespace

        from yadacoin.core.dualrotation import all_rotation_hash_values

        doc = {
            "rotations": [
                {"public_key_hash": "A"},
                {"public_key_hash": ""},
                "ignored",
            ],
            "public_key_hash": "R",
            "confirming_public_key_hash": "C",
        }
        self.assertEqual(
            list(all_rotation_hash_values(doc, "public_key_hash")),
            ["R", "C", "A"],
        )
        self.assertEqual(
            list(all_rotation_hash_values({"public_key_hash": "R"}, "public_key_hash")),
            ["R"],
        )
        obj = SimpleNamespace(
            rotations=[{"public_key_hash": "D"}, KELRotationElement("E", "F", "G")],
            public_key_hash="OR",
            confirming_public_key_hash="OC",
        )
        self.assertEqual(
            list(all_rotation_hash_values(obj, "public_key_hash")),
            ["OR", "OC", "D", "E"],
        )

    def test_mongo_transaction_match_branches(self):
        from yadacoin.core.dualrotation import (
            mongo_field_clauses,
            mongo_transaction_match,
        )

        self.assertEqual(mongo_transaction_match("", {}), {})
        self.assertEqual(
            mongo_field_clauses("", "public_key_hash", "P"),
            [
                {"public_key_hash": "P"},
                {"confirming_public_key_hash": "P"},
                {"rotations.public_key_hash": "P"},
            ],
        )
        prefix = mongo_transaction_match(
            "transactions", {"public_key_hash": "P", "counter": 2}
        )
        elem = prefix["transactions"]["$elemMatch"]
        self.assertEqual(elem["counter"], 2)
        self.assertIn({"public_key_hash": "P"}, elem["$or"])
        self.assertIn({"confirming_public_key_hash": "P"}, elem["$or"])
        self.assertIn(
            {"rotations": {"$elemMatch": {"public_key_hash": "P"}}}, elem["$or"]
        )
        prefix_other = mongo_transaction_match("transactions", {"counter": 2})
        self.assertEqual(prefix_other, {"transactions": {"$elemMatch": {"counter": 2}}})
        self.assertEqual(mongo_transaction_match("", {"counter": 2}), {"counter": 2})
        combined = mongo_transaction_match("", {"public_key_hash": "P", "counter": 2})
        self.assertEqual(combined["$and"][0], {"counter": 2})
        self.assertIn({"public_key_hash": "P"}, combined["$and"][1]["$or"])
        root_match = mongo_transaction_match("", {"public_key_hash": "P"})
        self.assertEqual(
            root_match,
            {
                "$or": [
                    {"public_key_hash": "P"},
                    {"confirming_public_key_hash": "P"},
                    {"rotations": {"$elemMatch": {"public_key_hash": "P"}}},
                ]
            },
        )

    def test_document_kel_fields_branches(self):
        from types import SimpleNamespace

        from yadacoin.core.dualrotation import document_kel_fields

        doc = {
            "rotations": [
                {
                    "public_key_hash": "A",
                    "prerotated_key_hash": "B",
                    "twice_prerotated_key_hash": "C",
                    "prev_public_key_hash": "Z",
                },
                {
                    "public_key_hash": "B",
                    "prerotated_key_hash": "C",
                    "twice_prerotated_key_hash": "D",
                    "prev_public_key_hash": "A",
                },
            ]
        }
        self.assertEqual(document_kel_fields(doc)["public_key_hash"], "A")
        self.assertEqual(document_kel_fields(doc, "B")["prerotated_key_hash"], "C")
        self.assertIsNone(document_kel_fields(doc, "MISSING"))

        mixed = {"rotations": [KELRotationElement("A", "B", "C")]}
        self.assertEqual(document_kel_fields(mixed)["public_key_hash"], "A")
        self.assertEqual(document_kel_fields(mixed, "A")["public_key_hash"], "A")
        self.assertIsNone(document_kel_fields(mixed, "NOPE"))

        legacy = {
            "public_key_hash": "L",
            "prerotated_key_hash": "M",
            "twice_prerotated_key_hash": "N",
            "prev_public_key_hash": "K",
        }
        self.assertEqual(document_kel_fields(legacy, "L")["prerotated_key_hash"], "M")
        self.assertIsNone(document_kel_fields(legacy, "OTHER"))
        self.assertEqual(document_kel_fields(legacy)["prev_public_key_hash"], "K")
        self.assertEqual(document_kel_fields({})["public_key_hash"], "")

        obj = SimpleNamespace(
            rotations=[KELRotationElement("A", "B", "C", prev_public_key_hash="Z")],
            public_key_hash="ROOT",
            prerotated_key_hash="RP",
            twice_prerotated_key_hash="RT",
            prev_public_key_hash="RZ",
        )
        self.assertEqual(document_kel_fields(obj, "A")["prev_public_key_hash"], "Z")
        self.assertIsNone(document_kel_fields(obj, "NOPE"))

        root_obj = SimpleNamespace(
            public_key_hash="ROOT",
            prerotated_key_hash="RP",
            twice_prerotated_key_hash="RT",
            prev_public_key_hash="RZ",
        )
        self.assertEqual(
            document_kel_fields(root_obj, "ROOT")["public_key_hash"], "ROOT"
        )
        self.assertIsNone(document_kel_fields(root_obj, "NOPE"))
        self.assertEqual(document_kel_fields(root_obj)["prerotated_key_hash"], "RP")

    def test_constructor_normalizes_missing_rotation_prev_links(self):
        from yadacoin.core.transaction import Transaction

        elements = [
            KELRotationElement("A", "B", "C"),
            KELRotationElement("B", "C", "D", public_key="02bb", signature="s"),
        ]
        txn = Transaction(
            txn_time=1,
            version=8,
            prev_public_key_hash="TIP",
            rotations=elements,
        )
        self.assertEqual(txn.rotations[0].prev_public_key_hash, "TIP")
        self.assertEqual(txn.rotations[1].prev_public_key_hash, "A")
        self.assertEqual(txn.prev_public_key_hash, "TIP")

    def test_from_dict_invalid_version_string_is_tolerated(self):
        from yadacoin.core.transaction import Transaction

        txn = Transaction.from_dict(
            {
                "version": "not-a-number",
                "hash": "h",
                "inputs": [],
                "outputs": [],
            }
        )
        self.assertEqual(txn.version, "not-a-number")
