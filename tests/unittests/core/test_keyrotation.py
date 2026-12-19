"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import os
import unittest
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

from ..test_setup import AsyncTestCase

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(
    seed="",
    private_key="511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694",
    public_key="02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29",
    address="1ArsFNcc5fU3cfSUiNJCu6LhT8CeZgtEcC",
    kel_anchor_private_key=None,
    kel_anchor_public_key=None,
    kel_anchor_address=None,
    kel_anchor_chain_code=None,
    config_path=None,
    modes=None,
    username="testnode",
):
    cfg = MagicMock()
    cfg.seed = seed
    cfg.private_key = private_key
    cfg.public_key = public_key
    cfg.address = address
    cfg.kel_anchor_private_key = kel_anchor_private_key
    cfg.kel_anchor_public_key = kel_anchor_public_key
    cfg.kel_anchor_address = kel_anchor_address
    cfg.kel_anchor_chain_code = kel_anchor_chain_code
    cfg.config_path = config_path
    cfg.modes = modes or []
    cfg.username = username
    cfg.second_factor_file = ""
    cfg.app_log = MagicMock()
    cfg.mongo = MagicMock()
    cfg.kel_manager = None
    return cfg


_VALID_PRIV = bytes.fromhex(
    "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
)


def _k0_address(pub_hex):
    from bitcoin.wallet import P2PKHBitcoinAddress

    return str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(pub_hex)))


# ---------------------------------------------------------------------------
# Pure helper functions
# ---------------------------------------------------------------------------


class TestDerivePureFunctions(unittest.TestCase):
    """Tests for _bip32_hardened_child, _derive_index, derive_secure_path."""

    def test_read_second_factor_from_env(self):
        from yadacoin.core.keyrotation import _read_second_factor

        with patch.dict(os.environ, {"SECOND_FACTOR": "envsecret"}, clear=False):
            os.environ.pop("SECOND_FACTOR_FILE", None)
            self.assertEqual(_read_second_factor(), "envsecret")

    def test_read_second_factor_from_file(self):
        from yadacoin.core.keyrotation import _read_second_factor

        with patch.dict(os.environ, {"SECOND_FACTOR_FILE": "/fake/sf"}, clear=False):
            with patch("builtins.open", mock_open(read_data="filesecret\n")):
                self.assertEqual(_read_second_factor(), "filesecret")

    def test_read_second_factor_file_error_returns_empty(self):
        from yadacoin.core.keyrotation import _read_second_factor

        with patch.dict(os.environ, {"SECOND_FACTOR_FILE": "/bad/path"}, clear=False):
            with patch("builtins.open", side_effect=IOError("not found")):
                self.assertEqual(_read_second_factor(), "")

    def test_read_second_factor_file_takes_priority(self):
        from yadacoin.core.keyrotation import _read_second_factor

        with patch.dict(
            os.environ,
            {"SECOND_FACTOR": "envval", "SECOND_FACTOR_FILE": "/fake/sf"},
            clear=False,
        ):
            with patch("builtins.open", mock_open(read_data="fileval")):
                self.assertEqual(_read_second_factor(), "fileval")

    def test_derive_index_deterministic(self):
        from yadacoin.core.keyrotation import _derive_index

        idx1 = _derive_index("mysecret", 0)
        idx2 = _derive_index("mysecret", 0)
        self.assertEqual(idx1, idx2)
        self.assertGreaterEqual(idx1, 0)
        self.assertLess(idx1, 2147483647)

    def test_derive_index_different_levels(self):
        from yadacoin.core.keyrotation import _derive_index

        self.assertNotEqual(_derive_index("secret", 0), _derive_index("secret", 1))

    def test_derive_index_different_factors(self):
        from yadacoin.core.keyrotation import _derive_index

        self.assertNotEqual(_derive_index("aaa", 0), _derive_index("bbb", 0))

    def test_bip32_hardened_child_returns_dict(self):
        from yadacoin.core.keyrotation import _bip32_hardened_child

        priv = os.urandom(32)
        cc = os.urandom(32)
        result = _bip32_hardened_child(priv, cc, 0)
        self.assertIn("private_key", result)
        self.assertIn("chain_code", result)
        self.assertEqual(len(result["private_key"]), 32)
        self.assertEqual(len(result["chain_code"]), 32)

    def test_derive_secure_path_deterministic(self):
        from yadacoin.core.keyrotation import derive_secure_path

        priv = bytes.fromhex(
            "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        )
        cc = os.urandom(32)
        r1 = derive_secure_path(priv, cc, "factor")
        r2 = derive_secure_path(priv, cc, "factor")
        self.assertEqual(r1["private_key"], r2["private_key"])

    def test_derive_secure_path_different_factors_differ(self):
        from yadacoin.core.keyrotation import derive_secure_path

        priv = bytes.fromhex(
            "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        )
        cc = os.urandom(32)
        r1 = derive_secure_path(priv, cc, "factorA")
        r2 = derive_secure_path(priv, cc, "factorB")
        self.assertNotEqual(r1["private_key"], r2["private_key"])


# ---------------------------------------------------------------------------
# _fatal
# ---------------------------------------------------------------------------


class TestFatal(unittest.TestCase):
    def test_exits_with_code_1(self):
        from yadacoin.core.keyrotation import _fatal

        with self.assertRaises(SystemExit) as cm:
            _fatal("boom")
        self.assertEqual(cm.exception.code, 1)


# ---------------------------------------------------------------------------
# NodeKeyRotationManager.__init__
# ---------------------------------------------------------------------------


class TestManagerInit(unittest.TestCase):
    def test_initial_state(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        self.assertIsNone(mgr._inception_txn_id)
        self.assertFalse(mgr._inception_complete)
        self.assertEqual(mgr._kel_balance_cache, {})
        self.assertIsNone(mgr._k0)
        self.assertEqual(mgr._second_factor, "")
        self.assertIsNone(mgr._auth_ratchet_key)
        self.assertEqual(mgr._auth_ratchet_pub, "")
        self.assertEqual(mgr._auth_counter, 0)
        self.assertEqual(mgr.OFFCHAIN_ANCHOR_INTERVAL, 100)


# ---------------------------------------------------------------------------
# startup_check — failure paths
# ---------------------------------------------------------------------------


class TestStartupCheckFailures(AsyncTestCase):
    async def test_missing_seed_calls_fatal(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(seed="")
        mgr = NodeKeyRotationManager(cfg)
        with patch("yadacoin.core.keyrotation._fatal") as mock_fatal:
            mock_fatal.side_effect = SystemExit(1)
            with self.assertRaises(SystemExit):
                await mgr.startup_check()
        mock_fatal.assert_called_once()
        self.assertIn("seed", mock_fatal.call_args[0][0])

    async def test_missing_username_returns(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        cfg.username = ""
        cfg.app_log = MagicMock()
        mgr = NodeKeyRotationManager(cfg)
        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            await mgr.startup_check()
        cfg.app_log.warning.assert_called()
        self.assertFalse(cfg.kel_ready)

    async def test_missing_second_factor_returns(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(seed="word " * 24, username="testnode")
        cfg.app_log = MagicMock()
        mgr = NodeKeyRotationManager(cfg)
        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("SECOND_FACTOR", None)
            os.environ.pop("SECOND_FACTOR_FILE", None)
            await mgr.startup_check()
        cfg.app_log.warning.assert_called()
        self.assertFalse(cfg.kel_ready)

    async def test_second_factor_file_read_success(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        mgr = NodeKeyRotationManager(cfg)

        mock_root = MagicMock()
        mock_root.PrivateKey.return_value = bytes(range(1, 33))
        mock_root.ChainCode.return_value = bytes(range(1, 33))
        mock_bip32 = MagicMock()
        mock_bip32.fromEntropy.return_value = mock_root

        with patch.dict(os.environ, {"SECOND_FACTOR_FILE": "/fake/sf"}, clear=False):
            os.environ.pop("SECOND_FACTOR", None)
            with patch("builtins.open", mock_open(read_data="mysecretfromfile\n")):
                with patch("bip32utils.BIP32Key", mock_bip32):
                    with patch("mnemonic.Mnemonic") as mock_mn_cls:
                        mock_mn = MagicMock()
                        mock_mn.to_entropy.return_value = b"\x00" * 16
                        mock_mn_cls.return_value = mock_mn
                        with patch(
                            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                            new=AsyncMock(return_value=None),
                        ):
                            with patch.object(
                                mgr, "_create_inception", new=AsyncMock()
                            ):
                                await mgr.startup_check()
        self.assertEqual(mgr._second_factor, "mysecretfromfile")

    async def test_second_factor_file_read_error_calls_fatal(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {"SECOND_FACTOR_FILE": "/fake/sf"}, clear=False):
            os.environ.pop("SECOND_FACTOR", None)
            with patch("builtins.open", side_effect=IOError("no such file")):
                with patch("yadacoin.core.keyrotation._fatal") as mock_fatal:
                    mock_fatal.side_effect = SystemExit(1)
                    with self.assertRaises(SystemExit):
                        await mgr.startup_check()
        mock_fatal.assert_called_once()
        self.assertIn("SECOND_FACTOR_FILE", mock_fatal.call_args[0][0])

    async def test_bip32_exception_calls_fatal(self):
        import bip32utils

        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(seed="bad seed phrase here")
        mgr = NodeKeyRotationManager(cfg)
        with patch.dict(os.environ, {"SECOND_FACTOR": "sf"}):
            with patch("yadacoin.core.keyrotation._fatal") as mock_fatal:
                mock_fatal.side_effect = SystemExit(1)
                # Use patch.object on the already-imported class rather than a
                # dotted string target. On Python 3.12+, unittest.mock resolves
                # dotted-string targets via pkgutil.resolve_name, which
                # eagerly re-imports "bip32utils.BIP32Key" as a submodule and
                # permanently overwrites the `BIP32Key` class attribute on the
                # `bip32utils` package namespace (bip32utils/__init__.py binds
                # the class under the same name as its containing submodule).
                # patch.object avoids that string-based re-import entirely.
                with patch.object(
                    bip32utils.BIP32Key, "fromEntropy", side_effect=Exception("bad")
                ):
                    with self.assertRaises(SystemExit):
                        await mgr.startup_check()
        mock_fatal.assert_called_once()


# ---------------------------------------------------------------------------
# startup_check — success paths
# ---------------------------------------------------------------------------


class TestStartupCheckSuccess(AsyncTestCase):
    def _make_bip32_mock(self):
        mock_root = MagicMock()
        mock_root.PrivateKey.return_value = bytes(32)
        mock_root.ChainCode.return_value = bytes(32)
        mock_bip32 = MagicMock()
        mock_bip32.fromEntropy.return_value = mock_root
        return mock_bip32

    async def test_no_existing_kel_creates_inception(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    with patch(
                        "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                        new=AsyncMock(return_value=None),
                    ):
                        with patch.object(
                            mgr, "_create_inception", new=AsyncMock()
                        ) as mock_create:
                            await mgr.startup_check()
        mock_create.assert_awaited_once()

    async def test_valid_username_signature_is_kept(self):
        import base64

        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path

        cfg = _make_config(
            seed="able able able able able able able able able able able able",
            username="mynode",
        )
        mgr = NodeKeyRotationManager(cfg)
        k0 = derive_secure_path(bytes(32), bytes(32), "mysecret")
        usig = base64.b64encode(CK(k0["private_key"]).sign(b"mynode")).decode("utf-8")
        mock_entry = MagicMock()
        mock_entry.transaction_signature = "TXNID"
        mock_entry.mempool = True
        mock_entry.counter = 0
        mock_entry.relationship.username = "mynode"
        mock_entry.relationship.username_signature = usig

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}, clear=True):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    with patch(
                        "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                        new=AsyncMock(return_value=mock_entry),
                    ):
                        with patch(
                            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
                            new=AsyncMock(return_value=mock_entry),
                        ):
                            with patch.object(mgr, "_update_active_kel_key"):
                                await mgr.startup_check()
        self.assertEqual(cfg.username_signature, usig)

    async def test_mempool_only_kel_calls_update_active(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.transaction_signature = "TXNID"
        mock_entry.mempool = True
        mock_entry.counter = 0

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    with patch(
                        "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                        new=AsyncMock(return_value=mock_entry),
                    ):
                        with patch(
                            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
                            new=AsyncMock(return_value=mock_entry),
                        ):
                            with patch.object(
                                mgr, "_update_active_kel_key"
                            ) as mock_update:
                                await mgr.startup_check()
        mock_update.assert_called_once()
        self.assertEqual(mgr._inception_txn_id, "TXNID")

    async def test_onchain_kel_calls_try_finalise(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.transaction_signature = "TXNID"
        mock_entry.mempool = False
        mock_entry.counter = 0

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    with patch(
                        "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                        new=AsyncMock(return_value=mock_entry),
                    ):
                        with patch(
                            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
                            new=AsyncMock(return_value=mock_entry),
                        ):
                            with patch.object(
                                mgr, "_try_finalise", new=AsyncMock()
                            ) as mock_fin:
                                await mgr.startup_check()
        mock_fin.assert_awaited_once()

    async def test_kel_build_exception_treated_as_empty(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    with patch(
                        "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                        new=AsyncMock(side_effect=Exception("db error")),
                    ):
                        with patch.object(
                            mgr, "_create_inception", new=AsyncMock()
                        ) as mock_create:
                            await mgr.startup_check()
        mock_create.assert_awaited_once()

    async def test_identity_mismatch_calls_fatal(self):
        from yadacoin.core.identityannouncement import IdentityAnnouncement
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able"
        )
        cfg.username = "mynode"
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    # On-chain identity has WRONG public key
                    with patch.object(
                        IdentityAnnouncement,
                        "get_by_username",
                        new=AsyncMock(return_value={"public_key": "02WRONG"}),
                    ):
                        with patch("yadacoin.core.keyrotation._fatal") as mock_fatal:
                            mock_fatal.side_effect = SystemExit(1)
                            with self.assertRaises(SystemExit):
                                await mgr.startup_check()
        mock_fatal.assert_called_once()

    async def test_identity_match_logs_and_continues(self):
        """When on-chain identity exists and K0 matches, log info and continue."""
        from yadacoin.core.identityannouncement import IdentityAnnouncement
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able",
            username="mynode",
        )
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn

                    # Compute the actual derived K0 pub key to return as identity
                    from coincurve import PrivateKey as CK

                    from yadacoin.core.keyrotation import derive_secure_path

                    k0 = derive_secure_path(bytes(32), bytes(32), "mysecret")
                    k0_pub_hex = (
                        CK(k0["private_key"]).public_key.format(compressed=True).hex()
                    )

                    with patch.object(
                        IdentityAnnouncement,
                        "get_by_username",
                        new=AsyncMock(return_value={"public_key": k0_pub_hex}),
                    ):
                        with patch(
                            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                            new=AsyncMock(return_value=None),
                        ):
                            with patch.object(
                                mgr, "_create_inception", new=AsyncMock()
                            ):
                                await mgr.startup_check()
        cfg.app_log.info.assert_called()

    async def test_existing_identity_used_as_inception(self):
        from yadacoin.core.identityannouncement import IdentityAnnouncement
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able",
            username="mynode",
        )
        mgr = NodeKeyRotationManager(cfg)
        mock_inception = MagicMock()
        mock_inception.transaction_signature = "IDTXN"
        mock_inception.public_key_hash = "1abc"
        mock_inception.mempool = False
        mock_inception.relationship.username = "mynode"
        mock_inception.relationship.username_signature = "usig"

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    from coincurve import PrivateKey as CK

                    from yadacoin.core.keyrotation import derive_secure_path

                    k0 = derive_secure_path(bytes(32), bytes(32), "mysecret")
                    k0_pub_hex = (
                        CK(k0["private_key"]).public_key.format(compressed=True).hex()
                    )
                    with patch.object(
                        IdentityAnnouncement,
                        "get_by_username",
                        new=AsyncMock(
                            return_value={
                                "public_key": k0_pub_hex,
                                "txn": {"id": "raw"},
                            }
                        ),
                    ):
                        with patch(
                            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                            new=AsyncMock(return_value=None),
                        ):
                            with patch(
                                "yadacoin.core.transaction.Transaction.from_dict",
                                return_value=mock_inception,
                            ):
                                with patch.object(
                                    mgr, "_try_finalise", new=AsyncMock()
                                ) as mock_fin:
                                    await mgr.startup_check()
        mock_fin.assert_awaited_once()

    async def test_existing_identity_txn_load_error(self):
        from yadacoin.core.identityannouncement import IdentityAnnouncement
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            seed="able able able able able able able able able able able able",
            username="mynode",
        )
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {"SECOND_FACTOR": "mysecret"}):
            with patch("bip32utils.BIP32Key", self._make_bip32_mock()):
                with patch("mnemonic.Mnemonic") as mock_mn_cls:
                    mock_mn = MagicMock()
                    mock_mn.to_entropy.return_value = b"\x00" * 16
                    mock_mn_cls.return_value = mock_mn
                    from coincurve import PrivateKey as CK

                    from yadacoin.core.keyrotation import derive_secure_path

                    k0 = derive_secure_path(bytes(32), bytes(32), "mysecret")
                    k0_pub_hex = (
                        CK(k0["private_key"]).public_key.format(compressed=True).hex()
                    )
                    with patch.object(
                        IdentityAnnouncement,
                        "get_by_username",
                        new=AsyncMock(
                            return_value={
                                "public_key": k0_pub_hex,
                                "txn": {"id": "raw"},
                            }
                        ),
                    ):
                        with patch(
                            "yadacoin.core.keyeventlog.KeyEventLog.get_inception",
                            new=AsyncMock(return_value=None),
                        ):
                            with patch(
                                "yadacoin.core.transaction.Transaction.from_dict",
                                side_effect=Exception("bad txn"),
                            ):
                                with patch.object(
                                    mgr, "_create_inception", new=AsyncMock()
                                ) as mock_create:
                                    await mgr.startup_check()
        mock_create.assert_awaited_once()
        cfg.app_log.error.assert_called()


# ---------------------------------------------------------------------------
# background_kel_checker
# ---------------------------------------------------------------------------


class TestBackgroundKelChecker(AsyncTestCase):
    async def test_no_k0_returns_early(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        # _k0 is None by default — should return without error
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=None),
        ):
            await mgr.background_kel_checker()  # must not raise

    async def test_no_kel_returns_early(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"
        # _inception_complete is False — takes the not-complete branch
        mgr._inception_complete = False

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=None),
        ):
            with patch.object(mgr, "_try_finalise", new=AsyncMock()) as mock_fin:
                await mgr.background_kel_checker()
        mock_fin.assert_not_awaited()

    async def test_kel_found_calls_finalise_and_sweep(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"
        mgr._inception_complete = False  # not yet complete → finalise path

        mock_entry = MagicMock()
        mock_entry.counter = 0
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=mock_entry),
        ):
            with patch.object(mgr, "_try_finalise", new=AsyncMock()) as mock_fin:
                with patch.object(
                    mgr, "_check_and_sweep_legacy_funds", new=AsyncMock()
                ) as mock_sweep:
                    await mgr.background_kel_checker()
        mock_fin.assert_awaited_once()
        mock_sweep.assert_awaited_once()

    async def test_inception_complete_skips_finalise_still_sweeps(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"
        mgr._inception_complete = True  # already done — skip finalise

        mock_entry = MagicMock()
        mock_entry.counter = 0
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=mock_entry),
        ):
            with patch.object(mgr, "_try_finalise", new=AsyncMock()) as mock_fin:
                with patch.object(
                    mgr, "_check_and_sweep_legacy_funds", new=AsyncMock()
                ) as mock_sweep:
                    await mgr.background_kel_checker()
        mock_fin.assert_not_awaited()
        mock_sweep.assert_awaited_once()

    async def test_inception_complete_no_kel_skips_sweep(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"
        mgr._inception_complete = True

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=None),
        ):
            with patch.object(
                mgr, "_check_and_sweep_legacy_funds", new=AsyncMock()
            ) as mock_sweep:
                await mgr.background_kel_checker()
        mock_sweep.assert_not_awaited()

    async def test_inception_complete_kel_exception_returns_early(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"
        mgr._inception_complete = True

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(side_effect=Exception("db error")),
        ):
            with patch.object(
                mgr, "_check_and_sweep_legacy_funds", new=AsyncMock()
            ) as mock_sweep:
                await mgr.background_kel_checker()
        mock_sweep.assert_not_awaited()

    async def test_kel_build_exception_returns_early(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"
        mgr._inception_complete = False

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(side_effect=Exception("err")),
        ):
            with patch.object(mgr, "_try_finalise", new=AsyncMock()) as mock_fin:
                await mgr.background_kel_checker()
        mock_fin.assert_not_awaited()


# ---------------------------------------------------------------------------
# (TestVerifyAdminKelMatchesK0 removed — verification now uses
#  IdentityAnnouncement.get_by_username)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# _update_active_kel_key
# ---------------------------------------------------------------------------


class TestUpdateActiveKelKey(unittest.TestCase):
    def test_sets_kel_keys_on_config(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)

        priv_bytes = bytes.fromhex(
            "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        )
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}
        mock_entry = MagicMock()

        mgr._update_active_kel_key(1, mock_entry.public_key_hash, k0, "factor")

        # After 1 derive step, kel_anchor_private_key/public_key/address must be set
        self.assertIsNotNone(cfg.kel_anchor_private_key)
        self.assertIsNotNone(cfg.kel_anchor_public_key)
        self.assertIsNotNone(cfg.kel_anchor_address)
        self.assertIsInstance(cfg.kel_anchor_private_key, str)
        self.assertEqual(len(cfg.kel_anchor_private_key), 64)  # 32-byte hex

    def test_depth_zero_sets_k0_derived(self):
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)

        k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        # depth 0 — loop runs 0 times, cur stays k0

        mgr._update_active_kel_key(0, None, k0, "factor")

        # With depth=0, no derivation — kel key IS k0
        expected_pub = CK(_VALID_PRIV).public_key.format(compressed=True).hex()
        self.assertEqual(cfg.kel_anchor_public_key, expected_pub)

    def test_generate_deterministic_signature_exception_logged_not_raised(self):
        """Lines 1005-1006: when generate_deterministic_signature raises, the
        exception is caught and logged via app_log.debug — should not propagate."""
        from unittest.mock import patch

        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(username="testnode")
        mgr = NodeKeyRotationManager(cfg)

        priv_bytes = bytes.fromhex(
            "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        )
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}

        with patch(
            "yadacoin.core.keyrotation.NodeKeyRotationManager.generate_deterministic_signature",
            side_effect=Exception("sig error"),
        ):
            # Must not raise
            mgr._update_active_kel_key(0, None, k0, "factor")

        cfg.app_log.debug.assert_called()


# ---------------------------------------------------------------------------
# _try_finalise
# ---------------------------------------------------------------------------


class TestTryFinalise(AsyncTestCase):
    async def test_sets_inception_complete_and_updates_key(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.transaction_signature = "INCEPTION_ID"

        with patch.object(mgr, "_update_active_kel_key") as mock_update:
            await mgr._try_finalise(1, mock_entry.public_key_hash, {}, "sf")

        mock_update.assert_called_once()
        self.assertTrue(mgr._inception_complete)


# ---------------------------------------------------------------------------
# advance_auth_ratchet
# ---------------------------------------------------------------------------


class TestAdvanceAuthRatchet(AsyncTestCase):
    async def test_no_kel_key_calls_fatal(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                await mgr.advance_auth_ratchet()

    async def test_no_second_factor_calls_fatal(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            kel_anchor_private_key="511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694",
            kel_anchor_public_key="02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29",
        )
        mgr = NodeKeyRotationManager(cfg)

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("SECOND_FACTOR", None)
            with self.assertRaises(SystemExit):
                await mgr.advance_auth_ratchet()

    async def test_derives_next_key_and_logs(self):
        import hashlib
        import hmac as _hmac

        from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        # Use derive_secure_path to get a proper BIP32 chain code for the test key.
        _cc = _hmac.new(bytes.fromhex(priv_hex), b"test-cc", hashlib.sha256).digest()
        _kn = derive_secure_path(bytes.fromhex(priv_hex), _cc, "mysecret")
        cc_hex = _kn["chain_code"].hex()
        cfg = _make_config(
            kel_anchor_private_key=priv_hex,
            kel_anchor_public_key=pub_hex,
            kel_anchor_chain_code=cc_hex,
        )
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(return_value=None)
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"

        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            (
                priv_out,
                pub_out,
                conf_priv,
                conf_pub,
                tpkh,
            ) = await mgr.advance_auth_ratchet()

        # Current key (priv_out) is the anchor kel key — it signs the challenge
        self.assertEqual(priv_out, priv_hex)
        self.assertEqual(pub_out, pub_hex)
        # Confirming key is the NEXT derived key — must differ from the anchor
        self.assertIsNotNone(conf_priv)
        self.assertNotEqual(conf_priv, priv_hex)
        self.assertNotEqual(conf_pub, pub_hex)
        # Counter incremented
        self.assertEqual(mgr._auth_counter, 1)
        cfg.mongo.async_db.key_event_log.replace_one.assert_awaited_once()

    async def test_db_error_does_not_raise(self):
        import hashlib
        import hmac as _hmac

        from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        _cc = _hmac.new(bytes.fromhex(priv_hex), b"test-cc", hashlib.sha256).digest()
        _kn = derive_secure_path(bytes.fromhex(priv_hex), _cc, "mysecret")
        cc_hex = _kn["chain_code"].hex()
        cfg = _make_config(
            kel_anchor_private_key=priv_hex,
            kel_anchor_public_key=pub_hex,
            kel_anchor_chain_code=cc_hex,
        )
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(return_value=None)
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock(
            side_effect=Exception("db error")
        )
        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"

        # Should not raise
        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            priv_out, pub_out, *_ = await mgr.advance_auth_ratchet()
        self.assertIsNotNone(priv_out)

    async def test_auth_ratchet_does_not_queue_reanchor(self):
        """Auth advances key_event_log only; no mempool re-anchor package."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        cfg = _make_config(
            kel_anchor_private_key=priv_hex, kel_anchor_public_key=pub_hex
        )
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"
        mgr._auth_counter = mgr.OFFCHAIN_ANCHOR_INTERVAL - 1
        mgr._auth_ratchet_key = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._auth_ratchet_pub = pub_hex

        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            with patch.object(mgr, "_queue_reanchor", new=AsyncMock()) as mock_anchor:
                await mgr.advance_auth_ratchet()

        mock_anchor.assert_not_awaited()

    async def test_init_restores_from_tip(self):
        """When key_event_log has a prior tip, ratchet is fast-forwarded to it."""
        import hashlib
        import hmac as _hmac

        from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        _cc = _hmac.new(bytes.fromhex(priv_hex), b"test-cc", hashlib.sha256).digest()
        _base = derive_secure_path(bytes.fromhex(priv_hex), _cc, "mysecret")
        cc_hex = _base["chain_code"].hex()

        # Simulate 2 prior steps stored in key_event_log
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as _CK

        _step1 = derive_secure_path(
            _base["private_key"], _base["chain_code"], "mysecret"
        )
        _step2 = derive_secure_path(
            _step1["private_key"], _step1["chain_code"], "mysecret"
        )
        _step2_pub = _CK(_step2["private_key"]).public_key.format(compressed=True)
        _step2_addr = str(P2PKHBitcoinAddress.from_pubkey(_step2_pub))

        cfg = _make_config(
            kel_anchor_private_key=priv_hex,
            kel_anchor_public_key=pub_hex,
            kel_anchor_chain_code=cc_hex,
        )
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(
            return_value={
                "counter": 2,
                "public_key_hash": _step2_addr,
            }
        )
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"

        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            await mgr.advance_auth_ratchet()

        # Counter should start from restored tip (2) + 1 advance = 3
        self.assertEqual(mgr._auth_counter, 3)
        # Ratchet key must have been initialized (not None)
        self.assertIsNotNone(mgr._auth_ratchet_key)

    async def test_init_legacy_no_chain_code_uses_k0(self):
        """Without kel_anchor_chain_code, ratchet is derived from _k0."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        # kel_anchor_chain_code NOT set → _fatal is called
        cfg = _make_config(
            kel_anchor_private_key=priv_hex, kel_anchor_public_key=pub_hex
        )
        cfg.kel_anchor_chain_code = None
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(return_value=None)
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock()

        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        # Enable test mode so _fatal raises RuntimeError instead of sys.exit
        NodeKeyRotationManager._TEST_MODE = True
        try:
            with self.assertRaises(RuntimeError) as ctx:
                await mgr.advance_auth_ratchet()
            self.assertIn("kel_anchor_chain_code missing", str(ctx.exception))
        finally:
            NodeKeyRotationManager._TEST_MODE = False

    async def test_init_no_chain_code_no_k0_calls_fatal(self):
        """Without kel_anchor_chain_code and without _k0, _fatal is called."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        cfg = _make_config(
            kel_anchor_private_key=priv_hex, kel_anchor_public_key=pub_hex
        )
        cfg.kel_anchor_chain_code = None
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(return_value=None)

        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"
        # _k0 is None → can't derive chain code → fatal

        with self.assertRaises(SystemExit):
            await mgr.advance_auth_ratchet()


class TestAdvanceBlockRatchet(AsyncTestCase):
    async def test_sets_block_keys_calls_reanchor_and_returns_triplet(self):
        import hashlib
        import hmac as _hmac

        from yadacoin.core.keyrotation import (
            NodeKeyRotationManager,
            ReanchorTriplet,
            derive_secure_path,
        )

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        _cc = _hmac.new(bytes.fromhex(priv_hex), b"test-cc", hashlib.sha256).digest()
        _kn = derive_secure_path(bytes.fromhex(priv_hex), _cc, "mysecret")
        cc_hex = _kn["chain_code"].hex()
        cfg = _make_config(
            kel_anchor_private_key=priv_hex,
            kel_anchor_public_key=pub_hex,
            kel_anchor_chain_code=cc_hex,
        )
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(return_value=None)
        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"

        block = MagicMock()
        fake_cc = MagicMock()
        fake_triplet = ReanchorTriplet(
            coinbase_confirming=fake_cc,
            signer_private_key=priv_hex,
            signer_public_key=pub_hex,
            coinbase_prerotated="1next",
            coinbase_twice_prerotated="1twoahead",
            coinbase_public_key_hash="1prev",
            coinbase_prev_public_key_hash="",
        )
        with patch.object(
            mgr, "_queue_reanchor", new=AsyncMock(return_value=fake_triplet)
        ), patch("yadacoin.core.transaction.Config", return_value=cfg):
            result = await mgr.advance_block_ratchet(block=block)

        self.assertIsInstance(result, ReanchorTriplet)
        self.assertEqual(result.coinbase_confirming, fake_cc)
        self.assertEqual(result.signer_private_key, priv_hex)
        self.assertEqual(result.signer_public_key, pub_hex)
        self.assertEqual(result.coinbase_prerotated, "1next")
        self.assertEqual(result.coinbase_twice_prerotated, "1twoahead")
        self.assertEqual(result.coinbase_public_key_hash, "1prev")
        self.assertEqual(result.coinbase_prev_public_key_hash, "")

    async def test_no_kel_key_calls_fatal(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        block = MagicMock()

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                await mgr.advance_block_ratchet(block=block)

    async def test_no_second_factor_calls_fatal(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(
            kel_anchor_private_key="511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694",
            kel_anchor_public_key="02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29",
        )
        mgr = NodeKeyRotationManager(cfg)
        block = MagicMock()

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("SECOND_FACTOR", None)
            with self.assertRaises(SystemExit):
                await mgr.advance_block_ratchet(block=block)


# ---------------------------------------------------------------------------
# _queue_reanchor
# ---------------------------------------------------------------------------


class TestQueueReanchor(AsyncTestCase):
    async def test_no_block_returns_none(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        self.assertIsNone(await mgr._queue_reanchor())
        self.assertIsNone(await mgr._queue_reanchor(block=None))

    async def test_no_k0_raises_not_ready(self):
        from yadacoin.core.keyrotation import (
            KelMiningRatchetNotReady,
            NodeKeyRotationManager,
        )

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)
        block = MagicMock()
        with self.assertRaises(KelMiningRatchetNotReady) as ctx:
            await mgr._queue_reanchor(block=block)
        self.assertIn("K0", str(ctx.exception))

    async def test_no_kel_pub_raises_not_ready(self):
        from yadacoin.core.keyrotation import (
            KelMiningRatchetNotReady,
            NodeKeyRotationManager,
        )

        cfg = _make_config()  # kel_anchor_public_key is None
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes(32), "chain_code": bytes(32)}
        mgr._second_factor = "sf"
        with self.assertRaises(KelMiningRatchetNotReady) as ctx:
            await mgr._queue_reanchor(block=MagicMock())
        self.assertIn("kel_anchor_public_key", str(ctx.exception))

    async def test_no_kel_tip_raises_not_ready(self):
        from yadacoin.core.keyrotation import (
            KelMiningRatchetNotReady,
            NodeKeyRotationManager,
        )

        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=None),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=None),
        ):
            with self.assertRaises(KelMiningRatchetNotReady) as ctx:
                await mgr._queue_reanchor(block=MagicMock())
        self.assertIn("no main-KEL tip", str(ctx.exception))

    async def test_live_tip_lookup_exception_raises_not_ready(self):
        from yadacoin.core.keyrotation import (
            KelMiningRatchetNotReady,
            NodeKeyRotationManager,
        )

        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=None),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(side_effect=RuntimeError("mongo down")),
        ):
            with self.assertRaises(KelMiningRatchetNotReady) as ctx:
                await mgr._queue_reanchor(block=MagicMock())
        self.assertIn("main-KEL tip lookup failed", str(ctx.exception))

    async def test_tip_empty_prerotated_raises_not_ready(self):
        from yadacoin.core.keyrotation import (
            KelMiningRatchetNotReady,
            NodeKeyRotationManager,
        )

        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": _VALID_PRIV, "chain_code": _VALID_PRIV}
        mgr._second_factor = "sf"

        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1Tip"
        mock_entry.prerotated_key_hash = ""
        mock_entry.counter = 0

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=mock_entry),
        ):
            with self.assertRaises(KelMiningRatchetNotReady) as ctx:
                await mgr._queue_reanchor(block=MagicMock())
        self.assertIn("empty prerotated_key_hash", str(ctx.exception))

    async def test_hashlink_error_falls_back_to_live_tip(self):
        """On-chain hashlink failure must not empty-triplet; use live tip."""
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import (
            NodeKeyRotationManager,
            ReanchorTriplet,
            derive_secure_path,
        )

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        _k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        step1 = derive_secure_path(_k0["private_key"], _k0["chain_code"], "mysecret")
        step1_pub = CK(step1["private_key"]).public_key.format(compressed=True)
        step1_addr = str(P2PKHBitcoinAddress.from_pubkey(step1_pub))

        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1SomeAddress"
        mock_entry.prerotated_key_hash = step1_addr
        mock_entry.counter = 0
        mock_entry.inception_public_key_hash = "1Inc"

        block = MagicMock()
        block.time = 1_700_000_000
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(side_effect=Exception("db error")),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=mock_entry),
        ):
            result = await mgr._queue_reanchor(block=block)

        self.assertIsInstance(result, ReanchorTriplet)
        self.assertIsNotNone(result.coinbase_prerotated)
        self.assertIsNotNone(result.coinbase_confirming)

    async def test_live_mempool_tip_builds_full_triplet(self):
        """Mempool-only inception tip must still produce a complete triplet."""
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import (
            NodeKeyRotationManager,
            ReanchorTriplet,
            derive_secure_path,
        )

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        _k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        step1 = derive_secure_path(_k0["private_key"], _k0["chain_code"], "mysecret")
        step1_pub = CK(step1["private_key"]).public_key.format(compressed=True)
        step1_addr = str(P2PKHBitcoinAddress.from_pubkey(step1_pub))

        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1MempoolInception"
        mock_entry.prerotated_key_hash = step1_addr
        mock_entry.counter = 0
        mock_entry.inception_public_key_hash = "1MempoolInception"

        block = MagicMock()
        block.time = 1_700_000_000
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=None),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=mock_entry),
        ):
            result = await mgr._queue_reanchor(block=block)

        self.assertIsInstance(result, ReanchorTriplet)
        self.assertTrue(result.coinbase_prerotated)
        self.assertTrue(result.signer_public_key)
        self.assertIsNotNone(result.coinbase_confirming)

    async def test_resolve_mining_tip_follows_mempool_extension(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        onchain = MagicMock()
        onchain.public_key_hash = "onchain"
        onchain.counter = 2
        extended = MagicMock()
        extended.public_key_hash = "extended"
        extended.counter = 4
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=onchain),
        ), patch(
            "yadacoin.core.keyeventlog.mempool_confirming_extension",
            new=AsyncMock(return_value=extended),
        ):
            tip, source = await mgr._resolve_mining_kel_tip("02ab")
        self.assertIs(tip, extended)
        self.assertEqual(source, "onchain_hashlink+mempool_extension")

    async def test_resolve_mining_tip_ignores_extension_lookup_failure(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        onchain = MagicMock()
        onchain.public_key_hash = "onchain"
        onchain.counter = 2
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=onchain),
        ), patch(
            "yadacoin.core.keyeventlog.mempool_confirming_extension",
            new=AsyncMock(side_effect=RuntimeError("mongo down")),
        ):
            tip, source = await mgr._resolve_mining_kel_tip("02ab")
        self.assertIs(tip, onchain)
        self.assertEqual(source, "onchain_hashlink")

    async def test_block_path_returns_coinbase_confirming_only(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager, ReanchorTriplet

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        cfg.mongo.async_db.key_event_log = MagicMock()
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(return_value=None)
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        block = MagicMock()
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import derive_secure_path

        _k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        step1 = derive_secure_path(_k0["private_key"], _k0["chain_code"], "mysecret")
        step1_pub = CK(step1["private_key"]).public_key.format(compressed=True)
        step1_addr = str(P2PKHBitcoinAddress.from_pubkey(step1_pub))

        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1SomeAddress"
        mock_entry.prerotated_key_hash = step1_addr
        mock_entry.counter = 0

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=mock_entry),
        ):
            result = await mgr._queue_reanchor(block=block)

        self.assertIsInstance(result, ReanchorTriplet)
        self.assertIsNotNone(result.coinbase_confirming)
        self.assertEqual(result.coinbase_public_key_hash, step1_addr)
        cfg.mongo.async_db.miner_transactions.replace_one.assert_not_called()

    async def test_block_path_walks_multiple_derivation_steps(self):
        """When latest.prerotated is past the first derivation from K0, the
        while-loop body that walks forward must run (coverage 1377-1384)."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager, ReanchorTriplet

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        cfg.mongo.async_db.key_event_log = MagicMock()
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(return_value=None)
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import derive_secure_path

        _k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        step1 = derive_secure_path(_k0["private_key"], _k0["chain_code"], "mysecret")
        step2 = derive_secure_path(
            step1["private_key"], step1["chain_code"], "mysecret"
        )
        step2_pub = CK(step2["private_key"]).public_key.format(compressed=True)
        step2_addr = str(P2PKHBitcoinAddress.from_pubkey(step2_pub))

        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1SomeAddress"
        # Requires TWO derivation steps from K0 — first step before the while
        # loop won't match, so the loop body must iterate.
        mock_entry.prerotated_key_hash = step2_addr
        mock_entry.counter = 1

        block = MagicMock()
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=mock_entry),
        ):
            result = await mgr._queue_reanchor(block=block)

        self.assertIsInstance(result, ReanchorTriplet)
        self.assertIsNotNone(result.coinbase_confirming)
        self.assertEqual(result.coinbase_public_key_hash, step2_addr)
        cfg.mongo.async_db.miner_transactions.replace_one.assert_not_called()

    async def test_block_path_ignores_key_event_log_tip(self):
        """Mining path parents coinbase off the on-chain tip only — a newer
        key_event_log auth tip must not advance the block ratchet."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager, ReanchorTriplet

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import derive_secure_path

        _k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        step1 = derive_secure_path(_k0["private_key"], _k0["chain_code"], "mysecret")
        step2 = derive_secure_path(
            step1["private_key"], step1["chain_code"], "mysecret"
        )
        step3 = derive_secure_path(
            step2["private_key"], step2["chain_code"], "mysecret"
        )

        step1_pub = CK(step1["private_key"]).public_key.format(compressed=True)
        step1_addr = str(P2PKHBitcoinAddress.from_pubkey(step1_pub))
        step2_pub = CK(step2["private_key"]).public_key.format(compressed=True)
        step2_addr = str(P2PKHBitcoinAddress.from_pubkey(step2_pub))
        step3_pub = CK(step3["private_key"]).public_key.format(compressed=True)
        step3_addr = str(P2PKHBitcoinAddress.from_pubkey(step3_pub))

        # On-chain tip is at step1; key_event_log claims a later tip at step3.
        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1OnChainTip"
        mock_entry.prerotated_key_hash = step1_addr
        mock_entry.counter = 0

        cfg.mongo.async_db.key_event_log = MagicMock()
        cfg.mongo.async_db.key_event_log.find_one = AsyncMock(
            return_value={
                "prerotated_key_hash": step3_addr,
                "public_key_hash": step2_addr,
                "counter": 5,
                "anchor_public_key": "02pub",
            }
        )

        block = MagicMock()
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=mock_entry),
        ) as mock_get_latest:
            result = await mgr._queue_reanchor(block=block)

        self.assertIsInstance(result, ReanchorTriplet)
        self.assertIsNotNone(result.coinbase_confirming)
        # Coinbase must parent the on-chain tip (step1), not the off-chain tip.
        self.assertEqual(result.coinbase_public_key_hash, step1_addr)
        self.assertEqual(result.coinbase_prev_public_key_hash, "1OnChainTip")
        cfg.mongo.async_db.miner_transactions.replace_one.assert_not_called()
        # Mining tip must use hash-link walk (not max-counter get_latest)
        mock_get_latest.assert_awaited()
        # key_event_log must not be consulted for the mining ratchet
        cfg.mongo.async_db.key_event_log.find_one.assert_not_called()


# ---------------------------------------------------------------------------
# _create_inception
# ---------------------------------------------------------------------------


class TestCreateInception(AsyncTestCase):
    async def test_creates_and_stores_txn(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config()
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)

        priv_bytes = bytes.fromhex(priv_hex)
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}

        from coincurve import PrivateKey as CK

        k0_pub_hex = CK(priv_bytes).public_key.format(compressed=True).hex()

        from yadacoin.core.transaction import Transaction

        with patch.object(Transaction, "verify", new=AsyncMock()):
            await mgr._create_inception(k0, "mysecret", k0_pub_hex)

        cfg.mongo.async_db.miner_transactions.replace_one.assert_awaited_once()
        self.assertIsNotNone(mgr._inception_txn_id)

    async def test_creates_with_identity_announcement(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config()
        cfg.username = "testnode"
        cfg.peer_host = "1.2.3.4"
        cfg.peer_port = 8000
        cfg.serve_port = 8005
        cfg.peer_type = "service_provider"
        cfg.ssl = MagicMock()
        cfg.ssl.port = None
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)

        priv_bytes = bytes.fromhex(priv_hex)
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}

        from coincurve import PrivateKey as CK

        k0_pub_hex = CK(priv_bytes).public_key.format(compressed=True).hex()

        from yadacoin.core.transaction import Transaction

        with patch.object(Transaction, "verify", new=AsyncMock()):
            await mgr._create_inception(k0, "mysecret", k0_pub_hex)

        cfg.mongo.async_db.miner_transactions.replace_one.assert_awaited_once()
        self.assertIsNotNone(mgr._inception_txn_id)

    async def test_broadcasts_in_node_mode(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(modes=["node"])
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()

        peer_stream = MagicMock()
        peer_stream.peer.protocol_version = 2
        peer_stream.peer.rid = "rid1"

        async def _get_peers():
            yield peer_stream

        cfg.peer = MagicMock()
        cfg.peer.get_sync_peers = _get_peers
        cfg.nodeShared = MagicMock()
        cfg.nodeShared.write_params = AsyncMock()
        cfg.nodeClient = MagicMock()
        cfg.nodeClient.retry_messages = {}

        mgr = NodeKeyRotationManager(cfg)
        priv_bytes = bytes.fromhex(priv_hex)
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}
        from coincurve import PrivateKey as CK

        k0_pub_hex = CK(priv_bytes).public_key.format(compressed=True).hex()

        from yadacoin.core.transaction import Transaction

        with patch.object(Transaction, "verify", new=AsyncMock()):
            await mgr._create_inception(k0, "mysecret", k0_pub_hex)

        cfg.nodeShared.write_params.assert_awaited()

    async def test_broadcast_exception_logged(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(modes=["node"])
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        cfg.peer = MagicMock()
        cfg.peer.get_sync_peers = MagicMock(side_effect=Exception("peer err"))

        mgr = NodeKeyRotationManager(cfg)
        priv_bytes = bytes.fromhex(priv_hex)
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}
        from coincurve import PrivateKey as CK

        k0_pub_hex = CK(priv_bytes).public_key.format(compressed=True).hex()

        from yadacoin.core.transaction import Transaction

        with patch.object(Transaction, "verify", new=AsyncMock()):
            await mgr._create_inception(k0, "mysecret", k0_pub_hex)

        cfg.app_log.warning.assert_called()

    async def test_identity_announcement_exception_logged_and_continues(self):
        """When IdentityAnnouncement construction raises, warning is logged and inception still created."""
        from yadacoin.core.identityannouncement import IdentityAnnouncement
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(username="testnode")
        cfg.peer_host = "1.2.3.4"
        cfg.peer_port = 8000
        cfg.serve_port = 8005
        cfg.peer_type = "service_provider"
        cfg.ssl = None
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)

        priv_bytes = bytes.fromhex(priv_hex)
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}
        from coincurve import PrivateKey as CK

        k0_pub_hex = CK(priv_bytes).public_key.format(compressed=True).hex()

        from yadacoin.core.transaction import Transaction

        with patch.object(
            IdentityAnnouncement, "__init__", side_effect=Exception("boom")
        ):
            with patch.object(Transaction, "verify", new=AsyncMock()):
                await mgr._create_inception(k0, "mysecret", k0_pub_hex)

        cfg.app_log.warning.assert_called()
        # Inception txn is still created despite the announcement failure
        cfg.mongo.async_db.miner_transactions.replace_one.assert_awaited_once()

    async def test_identity_announcement_success_builds_real_hash(self):
        """When a valid ``kel_anchor_private_key`` is available on the real
        Config() singleton, ``generate_deterministic_signature`` returns a
        real signature and the IdentityAnnouncement is built and hashed
        successfully (the non-exception path through the try block)."""
        from yadacoin.core.config import Config
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(username="testnode")
        cfg.ssl = None
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)

        priv_bytes = bytes.fromhex(priv_hex)
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}
        from coincurve import PrivateKey as CK

        k0_pub_hex = CK(priv_bytes).public_key.format(compressed=True).hex()

        # generate_deterministic_signature() reads from the real Config()
        # singleton (not self.config), so a real kel_anchor_private_key
        # must be present there for it to sign successfully instead of
        # short-circuiting to "".
        from yadacoin.core.transaction import Transaction

        real_config = Config()
        with patch.object(real_config, "kel_anchor_private_key", priv_hex, create=True):
            with patch.object(Transaction, "verify", new=AsyncMock()):
                await mgr._create_inception(k0, "mysecret", k0_pub_hex)

        cfg.app_log.warning.assert_not_called()
        cfg.mongo.async_db.miner_transactions.replace_one.assert_awaited_once()
        (
            stored_filter,
            stored_doc,
            *_,
        ) = cfg.mongo.async_db.miner_transactions.replace_one.call_args.args
        self.assertNotEqual(stored_doc["relationship_hash"], "")
        self.assertEqual(stored_doc["relationship"]["identity"]["username"], "testnode")

    async def test_verify_failure_does_not_insert(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager
        from yadacoin.core.transaction import Transaction

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config()
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        priv_bytes = bytes.fromhex(priv_hex)
        k0 = {"private_key": priv_bytes, "chain_code": priv_bytes}
        from coincurve import PrivateKey as CK

        k0_pub_hex = CK(priv_bytes).public_key.format(compressed=True).hex()
        with patch.object(
            Transaction, "verify", new=AsyncMock(side_effect=Exception("dup"))
        ):
            with self.assertRaises(Exception):
                await mgr._create_inception(k0, "mysecret", k0_pub_hex)
        cfg.mongo.async_db.miner_transactions.replace_one.assert_not_awaited()


# ---------------------------------------------------------------------------
# _check_and_sweep_legacy_funds
# ---------------------------------------------------------------------------


class TestCheckAndSweepLegacyFunds(AsyncTestCase):
    async def test_same_address_skips(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1SAME")
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1SAME"  # same as config.address

        with patch.object(mgr, "_sweep_legacy_to_kel", new=AsyncMock()) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_not_awaited()

    async def test_no_utxos_skips_sweep(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        async def _empty_gen(addr, **kwargs):
            return
            yield  # pragma: no cover

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _empty_gen

        with patch.object(mgr, "_sweep_legacy_to_kel", new=AsyncMock()) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_not_awaited()

    async def test_below_max_inputs_skips_sweep(self):
        """Funds below CHAIN.MAX_INPUTS stay on the legacy address."""
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        fetch_kwargs = []

        async def _gen(addr, **kwargs):
            fetch_kwargs.append(kwargs)
            for i in range(CHAIN.MAX_INPUTS - 1):
                yield {
                    "id": f"utxo{i}",
                    "outputs": [{"to": "1LEGACY", "value": 1.0}],
                }

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _gen

        with patch.object(mgr, "_sweep_legacy_to_kel", new=AsyncMock()) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_not_awaited()
        self.assertEqual(fetch_kwargs, [{"inc_mempool": True}])

    async def test_at_max_inputs_calls_sweep(self):
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        async def _gen(addr, **kwargs):
            for i in range(CHAIN.MAX_INPUTS):
                yield {
                    "id": f"utxo{i}",
                    "outputs": [{"to": "1LEGACY", "value": 1.0}],
                }

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _gen

        with patch.object(
            mgr, "_sweep_legacy_to_kel", new=AsyncMock(return_value=True)
        ) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_awaited_once()
        self.assertEqual(mock_sweep.call_args.kwargs["total"], float(CHAIN.MAX_INPUTS))
        self.assertEqual(
            mgr._kel_balance_cache["1LEGACY"],
            {"utxos": [], "block_height": 100, "block_hash": "abc"},
        )

    async def test_second_poll_same_tip_skips_resweep(self):
        """After a successful consolidation, the same tip must not build another txn."""
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        async def _gen(addr, **kwargs):
            for i in range(CHAIN.MAX_INPUTS):
                yield {
                    "id": f"utxo{i}",
                    "outputs": [{"to": "1LEGACY", "value": 1.0}],
                }

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _gen

        with patch.object(
            mgr, "_sweep_legacy_to_kel", new=AsyncMock(return_value=True)
        ) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_awaited_once()

    async def test_utxo_fetch_exception_skips_sweep(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        async def _bad_gen(addr, **kwargs):
            raise Exception("fetch error")
            yield  # pragma: no cover

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _bad_gen

        with patch.object(mgr, "_sweep_legacy_to_kel", new=AsyncMock()) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_not_awaited()

    async def test_uses_cache_on_same_block(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        # Pre-populate cache
        mgr._kel_balance_cache["1LEGACY"] = {
            "utxos": [],
            "block_height": 100,
            "block_hash": "abc",
        }

        fetch_called = []

        async def _gen(addr, **kwargs):
            fetch_called.append(addr)
            yield {"id": "x", "outputs": [{"to": "1LEGACY", "value": 1.0}]}

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _gen

        with patch.object(mgr, "_sweep_legacy_to_kel", new=AsyncMock()):
            await mgr._check_and_sweep_legacy_funds(mock_entry)

        # Cache hit — should not have called the generator
        self.assertEqual(fetch_called, [])

    async def test_latest_block_unavailable_returns_early(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        # Make block.index raise when accessed as a property
        mock_block = MagicMock()
        type(mock_block).index = property(
            lambda self: (_ for _ in ()).throw(Exception("not ready"))
        )
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block = mock_block
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        with patch.object(mgr, "_sweep_legacy_to_kel", new=AsyncMock()) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_not_awaited()

    async def test_utxo_fetch_stops_at_chain_input_limit(self):
        """When more than MAX_INPUTS UTXOs are available, fetch stops at the
        limit and consolidates that batch."""
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config(address="1LEGACY")
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"
        mgr = NodeKeyRotationManager(cfg)

        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        yielded = []

        async def _gen(addr, **kwargs):
            for i in range(CHAIN.MAX_INPUTS + 50):
                utxo = {
                    "id": f"utxo{i}",
                    "outputs": [{"to": "1LEGACY", "value": 1.0}],
                }
                yielded.append(utxo)
                yield utxo

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _gen

        with patch.object(
            mgr, "_sweep_legacy_to_kel", new=AsyncMock(return_value=True)
        ) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)

        mock_sweep.assert_awaited_once()
        self.assertEqual(len(yielded), CHAIN.MAX_INPUTS)
        self.assertEqual(mock_sweep.call_args.kwargs["total"], float(CHAIN.MAX_INPUTS))

    async def test_pool_peer_type_skips_legacy_sweep(self):
        """Pool nodes log and return without consolidating at MAX_INPUTS."""
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.keyrotation import NodeKeyRotationManager
        from yadacoin.enums.peertypes import PEER_TYPES

        cfg = _make_config(address="1LEGACY")
        cfg.peer_type = PEER_TYPES.POOL.value
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 100
        cfg.LatestBlock.block.hash = "abc"

        async def _gen(addr, **kwargs):
            for i in range(CHAIN.MAX_INPUTS):
                yield {
                    "id": f"u{i}",
                    "outputs": [{"to": "1LEGACY", "value": 1.0}],
                }

        cfg.BU = MagicMock()
        cfg.BU.get_wallet_unspent_transactions_for_spending = _gen
        mgr = NodeKeyRotationManager(cfg)
        mock_entry = MagicMock()
        mock_entry.prerotated_key_hash = "1KEL"

        with patch.object(mgr, "_sweep_legacy_to_kel", new=AsyncMock()) as mock_sweep:
            await mgr._check_and_sweep_legacy_funds(mock_entry)
        mock_sweep.assert_not_awaited()
        cfg.app_log.info.assert_any_call(
            "NodeKeyRotationManager: skipping legacy sweep for pool node."
        )


# ---------------------------------------------------------------------------
# _sweep_legacy_to_kel
# ---------------------------------------------------------------------------


class TestSweepLegacyToKel(AsyncTestCase):
    async def test_submits_txn_to_mempool(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        cfg = _make_config(private_key=priv_hex, public_key=pub_hex)
        cfg.address = _k0_address(cfg.public_key)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(priv_hex)}

        async def _do_money(self):
            self.inputs = [MagicMock()]

        with patch(
            "yadacoin.core.transaction.Transaction.do_money",
            new=_do_money,
        ):
            with patch(
                "yadacoin.core.transaction.Transaction.generate_hash",
                new=AsyncMock(return_value="HASH"),
            ):
                ok = await mgr._sweep_legacy_to_kel(
                    sweep_target="1KELTarget", total=5.0
                )

        self.assertTrue(ok)
        cfg.mongo.async_db.miner_transactions.replace_one.assert_awaited_once()

    async def test_sweep_fails_without_k0(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        cfg.address = _k0_address(cfg.public_key)
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {}

        self.assertFalse(await mgr._sweep_legacy_to_kel("1KEL", 1.0))

    async def test_sweep_refuses_when_config_address_does_not_match_k0(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        cfg.address = "1NotTheDerivedK0Address"
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(cfg.private_key)}

        self.assertFalse(await mgr._sweep_legacy_to_kel("1KEL", 1.0))

    async def test_sweep_refuses_invalid_signature_before_submit(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        cfg.address = _k0_address(cfg.public_key)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(cfg.private_key)}

        async def _do_money(self):
            self.inputs = [MagicMock()]

        with patch(
            "yadacoin.core.transaction.Transaction.do_money", new=_do_money
        ), patch(
            "yadacoin.core.transaction.Transaction.generate_hash",
            new=AsyncMock(return_value="HASH"),
        ), patch(
            "yadacoin.core.transaction.Transaction.verify_signature",
            side_effect=Exception("bad signature"),
        ):
            self.assertFalse(await mgr._sweep_legacy_to_kel("1KEL", 1.0))

        cfg.mongo.async_db.miner_transactions.replace_one.assert_not_awaited()

    async def test_signs_with_k0_when_config_private_key_is_stale(self):
        import base64

        from coincurve import verify_signature as _vs

        from yadacoin.core.keyrotation import NodeKeyRotationManager

        k0_priv = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        k0_pub = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        stale_priv = "11" * 32
        cfg = _make_config(private_key=stale_priv, public_key=k0_pub)
        cfg.address = _k0_address(cfg.public_key)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(k0_priv)}

        async def _do_money(self):
            self.inputs = [MagicMock()]

        with patch("yadacoin.core.transaction.Transaction.do_money", new=_do_money):
            with patch(
                "yadacoin.core.transaction.Transaction.generate_hash",
                new=AsyncMock(return_value="HASH"),
            ):
                ok = await mgr._sweep_legacy_to_kel(
                    sweep_target="1KELTarget", total=5.0
                )

        self.assertTrue(ok)
        doc = cfg.mongo.async_db.miner_transactions.replace_one.call_args[0][1]
        self.assertEqual(doc["public_key"], k0_pub)
        self.assertTrue(
            _vs(
                base64.b64decode(doc["id"]),
                b"HASH",
                bytes.fromhex(k0_pub),
            )
        )

    async def test_empty_inputs_skips_mempool_write(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        cfg.address = _k0_address(cfg.public_key)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(cfg.private_key)}

        async def _do_money(self):
            self.inputs = []

        with patch("yadacoin.core.transaction.Transaction.do_money", new=_do_money):
            ok = await mgr._sweep_legacy_to_kel(sweep_target="1KEL", total=1.0)

        self.assertFalse(ok)
        cfg.mongo.async_db.miner_transactions.replace_one.assert_not_awaited()

    async def test_exception_is_logged_not_raised(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        cfg.address = _k0_address(cfg.public_key)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock(
            side_effect=Exception("db error")
        )
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(cfg.private_key)}

        async def _do_money(self):
            self.inputs = [MagicMock()]

        with patch("yadacoin.core.transaction.Transaction.do_money", new=_do_money):
            with patch(
                "yadacoin.core.transaction.Transaction.generate_hash",
                new=AsyncMock(return_value="HASH"),
            ):
                # Should not raise
                ok = await mgr._sweep_legacy_to_kel(sweep_target="1KEL", total=1.0)
        self.assertFalse(ok)
        cfg.app_log.error.assert_called()

    async def test_broadcasts_when_node_mode(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        cfg = _make_config(private_key=priv_hex, public_key=pub_hex, modes=["node"])
        cfg.address = _k0_address(cfg.public_key)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()

        peer_stream = MagicMock()
        peer_stream.peer.protocol_version = 2
        peer_stream.peer.rid = "rid1"

        async def _get_peers():
            yield peer_stream

        cfg.peer = MagicMock()
        cfg.peer.get_sync_peers = _get_peers
        cfg.nodeShared = MagicMock()
        cfg.nodeShared.write_params = AsyncMock()
        cfg.nodeClient = MagicMock()
        cfg.nodeClient.retry_messages = {}

        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(priv_hex)}

        async def _do_money(self):
            self.inputs = [MagicMock()]

        with patch("yadacoin.core.transaction.Transaction.do_money", new=_do_money):
            with patch(
                "yadacoin.core.transaction.Transaction.generate_hash",
                new=AsyncMock(return_value="HASH"),
            ):
                await mgr._sweep_legacy_to_kel(sweep_target="1KEL", total=1.0)

        cfg.nodeShared.write_params.assert_awaited()

    async def test_broadcast_exception_logged_not_raised(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        cfg = _make_config(private_key=priv_hex, public_key=pub_hex, modes=["node"])
        cfg.address = _k0_address(cfg.public_key)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        cfg.peer = MagicMock()
        cfg.peer.get_sync_peers = MagicMock(side_effect=Exception("peer error"))

        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {"private_key": bytes.fromhex(priv_hex)}

        async def _do_money(self):
            self.inputs = [MagicMock()]

        with patch("yadacoin.core.transaction.Transaction.do_money", new=_do_money):
            with patch(
                "yadacoin.core.transaction.Transaction.generate_hash",
                new=AsyncMock(return_value="HASH"),
            ):
                ok = await mgr._sweep_legacy_to_kel(sweep_target="1KEL", total=1.0)

        self.assertTrue(ok)
        cfg.app_log.warning.assert_called()


# ---------------------------------------------------------------------------
# generate_deterministic_signature
# ---------------------------------------------------------------------------


class TestGenerateDeterministicSignature(unittest.TestCase):
    def test_returns_signature_when_kel_anchor_key_present(self):
        """generate_deterministic_signature() reads from the real Config()
        singleton (not self.config). When a valid kel_anchor_private_key
        is present there, it must actually sign and return a non-empty
        base64 string (lines ~1308-1310) instead of short-circuiting to
        "" via the missing-attribute guard."""
        from yadacoin.core.config import Config
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        real_config = Config()
        with patch.object(real_config, "kel_anchor_private_key", priv_hex, create=True):
            sig = NodeKeyRotationManager.generate_deterministic_signature("hello")

        self.assertIsInstance(sig, str)
        self.assertGreater(len(sig), 0)

        # Deterministic: same message + same key => same signature.
        with patch.object(real_config, "kel_anchor_private_key", priv_hex, create=True):
            sig2 = NodeKeyRotationManager.generate_deterministic_signature("hello")
        self.assertEqual(sig, sig2)

    def test_returns_empty_string_when_no_kel_anchor_key(self):
        from yadacoin.core.config import Config
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        real_config = Config()
        # Ensure the attribute genuinely does not exist on the singleton.
        if hasattr(real_config, "kel_anchor_private_key"):
            delattr(real_config, "kel_anchor_private_key")
        sig = NodeKeyRotationManager.generate_deterministic_signature("hello")
        self.assertEqual(sig, "")


# ---------------------------------------------------------------------------
# generate_signature
# ---------------------------------------------------------------------------


class TestGenerateSignature(AsyncTestCase):
    async def test_returns_pub_and_signature(self):
        """generate_signature() delegates to advance_auth_ratchet() for the
        current KEL tip key and signs with it via _sign() (lines
        ~1336-1337)."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_config()
        mgr = NodeKeyRotationManager(cfg)

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        pub_hex = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
        fake_ratchet_result = (priv_hex, pub_hex, "confpriv", "confpub", "1twoahead")

        with patch.object(
            mgr,
            "advance_auth_ratchet",
            new=AsyncMock(return_value=fake_ratchet_result),
        ):
            result_pub, result_sig = await mgr.generate_signature("hello world")

        self.assertEqual(result_pub, pub_hex)
        self.assertIsInstance(result_sig, str)


# ---------------------------------------------------------------------------
# Per-peer KEL branches (advance_peer_auth_ratchet / peer_branch_anchor_pub)
# ---------------------------------------------------------------------------


class _FakeFindCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    async def to_list(self, length=None):
        return list(self._docs)


class _FakeKeyEventLogCollection:
    """Minimal in-memory stand-in for the ``key_event_log`` Mongo collection,
    sufficient for exercising the peer-branch upsert/tip-lookup logic without
    a real database."""

    def __init__(self):
        self.docs = []

    async def find_one(self, filt, sort=None, projection=None):
        matches = [d for d in self.docs if self._matches(d, filt)]
        if not matches:
            return None
        if sort:
            # Support multi-key sort [(k, dir), ...]
            def _sort_key(d):
                vals = []
                for key, direction in sort:
                    vals.append(d.get(key, 0) if direction != -1 else d.get(key, 0))
                return tuple(
                    d.get(key, 0) * (1 if direction != -1 else 1)
                    for key, direction in sort
                )

            # Stable multi-key: apply sorts reversed
            for key, direction in reversed(list(sort)):
                matches.sort(
                    key=lambda d, k=key: d.get(k, 0) if d.get(k, 0) is not None else 0,
                    reverse=(direction == -1),
                )
        return matches[0]

    def find(self, filt=None, projection=None):
        filt = filt or {}
        matches = [d for d in self.docs if self._matches(d, filt)]
        return _FakeFindCursor(matches)

    async def replace_one(self, filt, doc, upsert=False):
        for i, d in enumerate(self.docs):
            if self._matches(d, filt):
                self.docs[i] = doc
                return
        if upsert:
            self.docs.append(doc)

    async def update_one(self, filt, update, upsert=False):
        for i, d in enumerate(self.docs):
            if self._matches(d, filt):
                if "$set" in update:
                    d = dict(d)
                    d.update(update["$set"])
                    self.docs[i] = d
                return
        if upsert and "$set" in update:
            self.docs.append(dict(update["$set"]))

    async def delete_many(self, filt):
        self.docs = [d for d in self.docs if not self._matches(d, filt)]

    async def update_many(self, filt, update, upsert=False):
        for i, d in enumerate(self.docs):
            if self._matches(d, filt):
                if "$set" in update:
                    nd = dict(d)
                    nd.update(update["$set"])
                    self.docs[i] = nd

    async def count_documents(self, filt=None):
        filt = filt or {}
        return sum(1 for d in self.docs if self._matches(d, filt))

    def aggregate(self, pipeline):
        """Minimal $match/$group/$sort/$limit for peer_branch_monitor_snapshot."""
        docs = list(self.docs)
        for stage in pipeline or []:
            if "$match" in stage:
                docs = [d for d in docs if self._matches(d, stage["$match"])]
            elif "$group" in stage:
                g = stage["$group"]
                key = g.get("_id")
                buckets = {}
                for d in docs:
                    if isinstance(key, str) and key.startswith("$"):
                        k = d.get(key[1:])
                    else:
                        k = key
                    b = buckets.setdefault(
                        k,
                        {
                            "_id": k,
                            "n": 0,
                            "peer": d.get("branch_peer"),
                        },
                    )
                    b["n"] += 1
                docs = list(buckets.values())
            elif "$sort" in stage:
                sk = stage["$sort"]
                for field, direction in reversed(list(sk.items())):
                    docs.sort(
                        key=lambda d, f=field: d.get(f, 0) or 0,
                        reverse=(direction == -1),
                    )
            elif "$limit" in stage:
                docs = docs[: int(stage["$limit"])]
        return _FakeFindCursor(docs)

    @classmethod
    def _match_value(cls, doc_val, filt_val):
        if isinstance(filt_val, dict):
            if "$gt" in filt_val:
                try:
                    return (doc_val if doc_val is not None else 0) > filt_val["$gt"]
                except TypeError:
                    return False
            if "$lt" in filt_val:
                try:
                    return (doc_val if doc_val is not None else 0) < filt_val["$lt"]
                except TypeError:
                    return False
            if "$exists" in filt_val:
                exists = doc_val is not None
                return exists if filt_val["$exists"] else not exists
            if "$ne" in filt_val:
                return doc_val != filt_val["$ne"]
            return False
        return doc_val == filt_val

    @classmethod
    def _matches(cls, doc, filt):
        # Support simple equality, ``$or``, and comparison ops used by prune.
        if not isinstance(filt, dict):
            return False
        if "$or" in filt:
            rest = {k: v for k, v in filt.items() if k != "$or"}
            if rest and not cls._matches(doc, rest):
                return False
            return any(cls._matches(doc, clause) for clause in filt["$or"])
        return all(cls._match_value(doc.get(k), v) for k, v in filt.items())


class _FakeMinerTransactionsCollection(_FakeKeyEventLogCollection):
    """In-memory miner_transactions for BranchAnnouncement mempool mint."""


def _make_branch_config(priv_hex, pub_hex, cc_hex):
    cfg = _make_config(
        kel_anchor_private_key=priv_hex,
        kel_anchor_public_key=pub_hex,
        kel_anchor_chain_code=cc_hex,
    )
    cfg.mongo.async_db.key_event_log = _FakeKeyEventLogCollection()
    cfg.mongo.async_db.miner_transactions = _FakeMinerTransactionsCollection()
    # bridge minting calls get_latest(self.config.inception.public_key, ...)
    cfg.inception = MagicMock()
    cfg.inception.public_key = pub_hex
    # get_latest fake returns counter; inception_public_key_hash optional
    cfg.modes = []
    cfg.peer = MagicMock()
    return cfg


class TestPeerBranchAuthRatchet(AsyncTestCase):
    # These represent K0 (the genesis/inception key), not K_n — peer
    # branches now root at the *current on-chain/mempool anchor*, which
    # _resolve_latest_kel_anchor derives fresh by walking `KEL_DEPTH` steps
    # forward from K0 (simulating however many rotations have already been
    # confirmed on-chain or sit in the mempool).
    PRIV_HEX = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
    PUB_HEX = "02610faeab27d8a467c637848a6d581b9d9df9d6e7266096467e15427db698cc29"
    KEL_DEPTH = 2  # pretend 2 rotations already exist on-chain/in mempool

    def _cc_hex(self):
        import hashlib
        import hmac as _hmac

        return (
            _hmac.new(bytes.fromhex(self.PRIV_HEX), b"test-cc", hashlib.sha256)
            .digest()
            .hex()
        )

    def _make_mgr(self, cfg, kel_depth=None):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"
        mgr._k0 = {
            "private_key": bytes.fromhex(self.PRIV_HEX),
            "chain_code": bytes.fromhex(self._cc_hex()),
        }
        mgr._test_kel_depth = self.KEL_DEPTH if kel_depth is None else kel_depth
        # Tests often advance many times in one second; keep rate guard off
        # unless a test tightens it deliberately.
        mgr.PEER_BRANCH_MAX_ADVANCES_PER_WINDOW = 100000
        return mgr

    def _patch_kel_depth(self, mgr):
        """Patch KeyEventLog.get_latest so
        _resolve_latest_kel_anchor sees a KEL entry with counter=depth-1.
        public_key_hash is required when minting the peer bridge entry."""
        fake_entry = MagicMock()
        fake_entry.counter = mgr._test_kel_depth - 1
        fake_entry.public_key_hash = "1LatestKelTipAddress"
        # Main-chain inception tag when present on tip
        from bitcoin.wallet import P2PKHBitcoinAddress

        fake_entry.inception_public_key_hash = str(
            P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(self.PUB_HEX))
        )
        return patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=fake_entry),
        )

    async def test_peer_branch_announcement_rejects_mismatched_tip(self):
        from yadacoin.core.keyrotation import KelMiningRatchetNotReady

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        cfg.LatestBlock = MagicMock()
        cfg.LatestBlock.block.index = 0
        mgr = self._make_mgr(cfg)
        latest = MagicMock()
        latest.public_key_hash = "1MismatchedTip"
        latest.prerotated_key_hash = "1WrongTipTarget"
        latest.counter = 7
        latest.inception_public_key_hash = "1MainInception"

        with patch.object(
            mgr,
            "_resolve_latest_kel_anchor",
            new=AsyncMock(return_value=(mgr._k0, 0)),
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=latest),
        ), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            with self.assertRaises(KelMiningRatchetNotReady):
                await mgr.advance_peer_auth_ratchet("peerA_username_signature")

        self.assertEqual(cfg.mongo.async_db.miner_transactions.docs, [])

    async def test_peer_branch_anchor_first_use_creates_branch(self):
        """peer_branch_anchor_pub is read-only, but once
        advance_peer_auth_ratchet has established a branch, it must return
        that branch's stable anchor — unique per peer, and different from
        raw K0."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)

        # No branch yet → read-only lookup returns ""
        self.assertEqual(await mgr.peer_branch_anchor_pub("peerA_sig"), "")

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr.advance_peer_auth_ratchet("peerA_username_signature")
            await mgr.advance_peer_auth_ratchet("peerB_username_signature")

        anchor_a = await mgr.peer_branch_inception_public_key_hash(
            "peerA_username_signature"
        )
        anchor_b = await mgr.peer_branch_inception_public_key_hash(
            "peerB_username_signature"
        )

        self.assertTrue(anchor_a)
        self.assertTrue(anchor_b)
        self.assertNotEqual(anchor_a, anchor_b)
        # Returns address (pkh), not full public key
        self.assertNotEqual(anchor_a, self.PUB_HEX)
        self.assertFalse(anchor_a.startswith("02") or anchor_a.startswith("03"))

    async def test_peer_branch_anchor_no_branch_returns_empty(self):
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        self.assertEqual(await mgr.peer_branch_anchor_pub("peerA_sig"), "")
        self.assertEqual(await mgr.peer_branch_anchor_pub(""), "")

    async def test_first_contact_creates_signed_bridge_entry(self):
        """First advance for a new peer must:
        - submit BranchAnnouncement unconfirmed + confirming to mempool
          with dual peer commits (pre=Kp0, twice=Kp1)
        - persist a Kp0-rooted off-chain branch entry (counter=0)
        - return Kp0 as the first public branch signing key
        """
        from yadacoin.core.branchannouncement import BranchAnnouncement
        from yadacoin.core.transaction import Transaction

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            (
                cur_priv,
                cur_pub,
                next_priv,
                next_pub,
                two_ahead_pkh,
                is_new_branch,
            ) = await mgr.advance_peer_auth_ratchet("peerA_username_signature")

        from bitcoin.wallet import P2PKHBitcoinAddress

        # First call signs with Kp0 itself (counter 0 → position 0 → position 1)
        self.assertTrue(is_new_branch)
        cur_pkh = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(cur_pub)))
        self.assertEqual(
            cur_pkh,
            await mgr.peer_branch_inception_public_key_hash("peerA_username_signature"),
        )
        # alias still works and returns the same pkh
        self.assertEqual(
            cur_pkh, await mgr.peer_branch_anchor_pub("peerA_username_signature")
        )
        self.assertNotEqual(cur_pub, self.PUB_HEX)
        self.assertNotEqual(next_pub, cur_pub)

        docs = cfg.mongo.async_db.key_event_log.docs
        # root (counter 0 at Kp0) + first advance (counter 1)
        self.assertEqual(len(docs), 2)

        bridge = next(d for d in docs if d["counter"] == 0)
        # branch inception is Kp0 address, not full pub / not raw K0
        self.assertEqual(bridge["branch_inception_public_key_hash"], cur_pkh)
        self.assertEqual(bridge["public_key"], cur_pub)
        self.assertEqual(bridge["public_key_hash"], cur_pkh)
        self.assertEqual(bridge["branch_peer"], "peerA_username_signature")
        self.assertEqual(bridge["root_depth"], self.KEL_DEPTH)
        self.assertTrue(bridge.get("branch_commit"))
        self.assertTrue(bridge.get("branch_commit_next"))
        # main-chain inception pkh is persisted for back-reference
        self.assertTrue(bridge.get("inception_public_key_hash"))
        # first off-chain entry prev = confirming main pkh
        root_txn = Transaction.from_dict(bridge["txn"])
        self.assertEqual(root_txn.public_key, cur_pub)
        self.assertEqual(root_txn.public_key_hash, bridge["branch_commit"])
        self.assertEqual(root_txn.prerotated_key_hash, bridge["branch_commit_next"])
        self.assertTrue(root_txn.prev_public_key_hash)
        self.assertEqual(
            root_txn.prev_public_key_hash, bridge["confirming_public_key_hash"]
        )
        self.assertTrue(root_txn.transaction_signature)
        self.assertTrue(root_txn.hash)
        recomputed_hash = await root_txn.generate_hash()
        self.assertEqual(recomputed_hash, root_txn.hash)

        # Mempool must retain BOTH announce and confirming (not collapse via
        # pkh/pre $or upsert). BranchAnnouncement is the on-chain commit.
        mempool = cfg.mongo.async_db.miner_transactions.docs
        self.assertEqual(len(mempool), 2)
        announce = next(
            t
            for t in mempool
            if isinstance(t.get("relationship"), dict)
            and "branch" in t.get("relationship", {})
        )
        confirming = next(
            t
            for t in mempool
            if t.get("id") != announce.get("id")
            and (not t.get("relationship") or t.get("relationship") == "")
        )
        self.assertNotEqual(announce.get("id"), confirming.get("id"))
        self.assertTrue(announce.get("id"))
        self.assertTrue(confirming.get("id"))
        # KEL bookkeeping tags required for get_latest tip selection
        self.assertEqual(
            announce.get("inception_public_key_hash"),
            bridge.get("inception_public_key_hash"),
        )
        self.assertEqual(
            confirming.get("inception_public_key_hash"),
            bridge.get("inception_public_key_hash"),
        )
        self.assertIsInstance(announce.get("counter"), int)
        self.assertIsInstance(confirming.get("counter"), int)
        self.assertEqual(confirming["counter"], announce["counter"] + 1)
        # tip was counter=KEL_DEPTH-1 → unconfirmed = KEL_DEPTH
        self.assertEqual(announce["counter"], self.KEL_DEPTH)
        announce_txn = Transaction.from_dict(announce)
        confirming_txn = Transaction.from_dict(confirming)
        self.assertIsInstance(announce_txn.relationship, BranchAnnouncement)
        # Dual commit continuity
        self.assertEqual(
            announce_txn.relationship.prerotated_key_hash,
            root_txn.public_key_hash,
        )
        self.assertEqual(
            announce_txn.relationship.twice_prerotated_key_hash,
            root_txn.prerotated_key_hash,
        )
        self.assertEqual(
            announce_txn.relationship.prerotated_key_hash,
            bridge["branch_commit"],
        )
        self.assertEqual(
            announce_txn.relationship.twice_prerotated_key_hash,
            bridge["branch_commit_next"],
        )
        self.assertEqual(root_txn.prev_public_key_hash, confirming_txn.public_key_hash)

    async def test_advance_signs_ratchet_txn(self):
        """Regression test for the missing-signature bug: every entry written
        by advance_peer_auth_ratchet must have a valid hash + signature."""
        from yadacoin.core.transaction import Transaction

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr.advance_peer_auth_ratchet("peerA_username_signature")
            await mgr.advance_peer_auth_ratchet("peerA_username_signature")

        docs = cfg.mongo.async_db.key_event_log.docs
        self.assertEqual(len(docs), 3)  # Kp0 root + 2 advances
        root = next(d for d in docs if d["counter"] == 0)
        main_inception = root["inception_public_key_hash"]
        branch_inception = root["branch_inception_public_key_hash"]
        for doc in docs:
            self.assertEqual(doc.get("inception_public_key_hash"), main_inception)
            self.assertEqual(
                doc.get("branch_inception_public_key_hash"), branch_inception
            )
            txn = Transaction.from_dict(doc["txn"])
            if doc["counter"] == 0:
                continue  # root already checked above
            self.assertTrue(txn.transaction_signature, "entry missing signature")
            self.assertTrue(txn.hash, "entry missing hash")
            recomputed = await txn.generate_hash()
            self.assertEqual(recomputed, txn.hash)

    async def test_global_advance_auth_ratchet_signs_txn(self):
        """Same signature-bug regression, but for the global (non-branched)
        advance_auth_ratchet path used by generate_signature()/node
        announcements."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager
        from yadacoin.core.transaction import Transaction

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"

        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            await mgr.advance_auth_ratchet()

        docs = cfg.mongo.async_db.key_event_log.docs
        self.assertEqual(len(docs), 1)
        txn = Transaction.from_dict(docs[0]["txn"])
        self.assertTrue(txn.transaction_signature)
        self.assertTrue(txn.hash)
        recomputed = await txn.generate_hash()
        self.assertEqual(recomputed, txn.hash)

    async def test_peer_branch_advance_rate_limit_blocks_spam(self):
        """Rate guard refuses minting keys when advances exceed the window cap."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        mgr.PEER_BRANCH_MAX_ADVANCES_PER_WINDOW = 3
        mgr.PEER_BRANCH_ADVANCE_WINDOW_S = 3600
        mgr.PEER_BRANCH_ALERT_COOLDOWN_S = 0
        peer = "peer_rate_limit"

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            for _ in range(3):
                await mgr.advance_peer_auth_ratchet(peer)
            with self.assertRaises(NodeKeyRotationManager.PeerBranchAdvanceRateLimited):
                await mgr.advance_peer_auth_ratchet(peer)
            # Cooldown suppresses duplicate alert log
            mgr.PEER_BRANCH_ALERT_COOLDOWN_S = 9999
            with self.assertRaises(NodeKeyRotationManager.PeerBranchAdvanceRateLimited):
                await mgr.advance_peer_auth_ratchet(peer)
        self.assertGreaterEqual(
            mgr._peer_branch_monitor_stats.get("advances_blocked", 0), 1
        )
        snap = await mgr.peer_branch_monitor_snapshot(refresh=True)
        self.assertIn("limits", snap)
        self.assertGreaterEqual(snap.get("total_peer_branch_docs", 0), 1)

    async def test_peer_branch_size_limits(self):
        """Doc cap signals reroot (NeedsReroot) instead of permanent lockout."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        mgr.PEER_BRANCH_ALERT_COOLDOWN_S = 0
        peer = "peer_size_cap"
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr.advance_peer_auth_ratchet(peer)
        branch = await mgr.peer_branch_inception_public_key_hash(peer)
        # Inflate doc count past max
        kel = cfg.mongo.async_db.key_event_log
        for i in range(mgr.PEER_BRANCH_MAX_DOCS_PER_PEER + 2):
            kel.docs.append(
                {
                    "counter": 100 + i,
                    "branch_inception_public_key_hash": branch,
                    "branch_peer": peer,
                    "public_key_hash": f"pkh{i}",
                }
            )
        with self.assertRaises(NodeKeyRotationManager.PeerBranchNeedsReroot):
            await mgr._peer_branch_advance_guard(peer)

        # Alert list trim when > 50
        mgr.PEER_BRANCH_ALERT_COOLDOWN_S = 0
        for i in range(55):
            mgr._peer_branch_alert(f"p{i}", f"msg{i}")
        self.assertLessEqual(len(mgr._peer_branch_monitor_stats["alerts"]), 50)

        # Snapshot oversize_peers + aggregate path
        mgr.PEER_BRANCH_MAX_DOCS_PER_PEER = 1
        snap = await mgr.peer_branch_monitor_snapshot(refresh=True)
        self.assertTrue(snap.get("oversize_peers") or snap.get("max_docs_peer", 0) >= 1)
        self.assertIn("epoch_steps", snap.get("limits") or {})

        # Aggregate failure fallback (count still works)
        def boom_agg(pipeline):
            raise RuntimeError("no agg")

        kel.aggregate = boom_agg
        snap2 = await mgr.peer_branch_monitor_snapshot(refresh=True)
        self.assertIn("error", snap2)

        # Aggregate failure and count also fails
        async def boom_count(filt=None):
            raise RuntimeError("count fail")

        orig_count = kel.count_documents
        kel.count_documents = boom_count
        snap2b = await mgr.peer_branch_monitor_snapshot(refresh=True)
        self.assertIn("error", snap2b)
        kel.count_documents = orig_count

        # Aggregate ok but global count fails
        def ok_agg(pipeline):
            return _FakeFindCursor(
                [
                    {
                        "_id": branch,
                        "n": 5,
                        "peer": peer,
                    }
                ]
            )

        kel.aggregate = ok_agg
        kel.count_documents = boom_count
        snap3 = await mgr.peer_branch_monitor_snapshot(refresh=True)
        self.assertEqual(snap3.get("max_docs_peer"), 5)
        kel.count_documents = orig_count

    async def test_multiple_advances_increment_epoch_len_and_counters(self):
        """Resume must not stick on bridge tip and overwrite counter=1 forever."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        # Avoid rate-limit interaction with multi-advance tests.
        mgr.PEER_BRANCH_MAX_ADVANCES_PER_WINDOW = 10000
        peer = "peer_multi_advance"

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            for _ in range(5):
                await mgr.advance_peer_auth_ratchet(peer)

        state = mgr._peer_branches[peer]
        self.assertEqual(state["epoch_len"], 5)
        self.assertEqual(state["counter"], 5)
        advances = [
            d for d in cfg.mongo.async_db.key_event_log.docs if d.get("counter", 0) > 0
        ]
        counters = sorted(d["counter"] for d in advances)
        self.assertEqual(counters, [1, 2, 3, 4, 5])

        # Cold resume (clear memory) still sees tip counter 5.
        mgr2 = self._make_mgr(cfg)
        with self._patch_kel_depth(mgr2), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            st2, _ = await mgr2._ensure_peer_branch_ready(peer)
        self.assertEqual(st2["counter"], 5)
        self.assertEqual(st2["epoch_len"], 5)

    async def test_prune_epoch_opens_after_interval_and_drops_old(self):
        """Epoch full → on-chain BranchAnnouncement reroot; old advances GC'd."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        # Tiny interval so the test does not mint 100 entries.
        mgr.PEER_BRANCH_EPOCH_STEPS = 3
        mgr.PEER_BRANCH_MAX_ADVANCES_PER_WINDOW = 10000
        peer = "peer_prune_sig"

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            # interval=3: after 3 advances epoch_len==3 → 4th reroots then steps
            for _ in range(8):
                await mgr.advance_peer_auth_ratchet(peer)

        docs = cfg.mongo.async_db.key_event_log.docs
        active_bridges = [
            d
            for d in docs
            if d.get("counter") == 0
            and d.get("branch_peer") == peer
            and d.get("superseded") is not True
        ]
        self.assertEqual(len(active_bridges), 1)
        bridge = active_bridges[0]
        self.assertGreaterEqual(int(bridge.get("branch_generation") or 0), 1)
        self.assertTrue(bridge.get("supersedes_branch_inception_pkh"))
        self.assertTrue(bridge.get("announcement_txn"))
        self.assertTrue(bridge.get("confirming_txn"))
        # Active epoch should be a short tail (bridge + recent advances only).
        active_inception = bridge.get("branch_inception_public_key_hash")
        active_docs = [
            d
            for d in docs
            if d.get("branch_inception_public_key_hash") == active_inception
            and d.get("superseded") is not True
        ]
        self.assertLessEqual(len(active_docs), mgr.PEER_BRANCH_EPOCH_STEPS + 2)
        # Prior epoch advances dropped; old bridge may remain superseded.
        self.assertTrue(
            any(
                d.get("counter") == 0
                and d.get("branch_peer") == peer
                and d.get("superseded") is True
                for d in docs
            )
        )
        bundle = await mgr.peer_branch_wire_bundle(peer)
        self.assertEqual(bundle["branch_inception_pkh"], active_inception)
        self.assertTrue(bundle.get("announcement_txn"))
        self.assertTrue(
            await mgr.peer_branch_contains_pkh(active_inception, active_inception)
        )

    async def test_get_peer_auth_keys_rotate_and_tip_paths(self):
        """get_peer_auth_keys rotate=True and read-only tip paths."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        peer = "peer_auth_keys"

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            # rotate=True delegates to advance
            r1 = await mgr.get_peer_auth_keys(peer, rotate=True)
            self.assertEqual(len(r1), 6)
            self.assertTrue(r1[0])  # priv hex

            # read-only after tip exists (counter>0)
            await mgr.advance_peer_auth_ratchet(peer)
            r2 = await mgr.get_peer_auth_keys(peer, rotate=False)
            self.assertEqual(len(r2), 6)
            self.assertFalse(r2[5])  # not new branch

            # root-only: clear advances, leave bridge; force tip counter 0 path
            kel = cfg.mongo.async_db.key_event_log
            kel.docs = [d for d in kel.docs if d.get("counter") == 0]
            mgr._peer_branches.pop(peer, None)
            r3 = await mgr.get_peer_auth_keys(peer, rotate=False)
            self.assertEqual(len(r3), 6)

            # bad epoch_len on state → coerces to 0
            st, _ = await mgr._ensure_peer_branch_ready(peer)
            st["epoch_len"] = "y"
            await mgr.advance_peer_auth_ratchet(peer)

            # unmatched tip → fallback advance
            async def fake_tip_unmatch(b):
                return {
                    "counter": 3,
                    "public_key_hash": "1UnmatchableTipPkhXXXXXXXXXXXXXX",
                    "prerotated_key_hash": "1Pre",
                    "branch_inception_public_key_hash": b,
                    "txn": {
                        "public_key_hash": "1UnmatchableTipPkhXXXXXXXXXXXXXX",
                        "prerotated_key_hash": "1Pre",
                    },
                }

            mgr._peer_branch_tip_by_hash_link = fake_tip_unmatch
            with self._patch_kel_depth(mgr), patch(
                "yadacoin.core.transaction.Config", return_value=cfg
            ):
                r4 = await mgr.get_peer_auth_keys(peer, rotate=False)
            self.assertEqual(len(r4), 6)

            # tip_pre mismatch warning: match tip pkh but wrong prerotated
            mgr2 = self._make_mgr(cfg)
            with self._patch_kel_depth(mgr2), patch(
                "yadacoin.core.transaction.Config", return_value=cfg
            ):
                await mgr2.advance_peer_auth_ratchet(peer + "_pre")
                await mgr2.advance_peer_auth_ratchet(peer + "_pre")

            real_tip_fn = mgr2._peer_branch_tip_by_hash_link

            async def tip_bad_pre(b):
                real = await real_tip_fn(b)
                if real:
                    real = dict(real)
                    real["prerotated_key_hash"] = "1WrongPreRotatedXXXXXXXXXXXXXX"
                    if real.get("txn"):
                        real["txn"] = dict(real["txn"])
                        real["txn"][
                            "prerotated_key_hash"
                        ] = "1WrongPreRotatedXXXXXXXXXXXXXX"
                return real

            mgr2._peer_branch_tip_by_hash_link = tip_bad_pre
            r5 = await mgr2.get_peer_auth_keys(peer + "_pre", rotate=False)
            self.assertEqual(len(r5), 6)

    async def test_remaining_auth_edge_coverage(self):
        """Hit tip reachability, kp0 errors, and epoch reroot edges."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        kel = cfg.mongo.async_db.key_event_log
        branch = "1EdgeBranch"

        # reachability growth: bridge + same-pkh later advance
        kel.docs = [
            {
                "id": "br",
                "counter": 0,
                "branch_inception_public_key_hash": branch,
                "public_key_hash": branch,
                "prerotated_key_hash": "N1",
                "txn": {
                    "public_key_hash": branch,
                    "prerotated_key_hash": "N1",
                    "prev_public_key_hash": "",
                },
            },
            {
                "id": "a1",
                "counter": 1,
                "branch_inception_public_key_hash": branch,
                "public_key_hash": branch,  # same pkh as bridge
                "prerotated_key_hash": "N2",
                "txn": {
                    "public_key_hash": branch,
                    "prerotated_key_hash": "N2",
                    "prev_public_key_hash": "other",
                },
            },
            {
                "id": "a2",
                "counter": 2,
                "branch_inception_public_key_hash": branch,
                "public_key_hash": branch,
                "prerotated_key_hash": "N3",
                "txn": {
                    "public_key_hash": branch,
                    "prerotated_key_hash": "N3",
                    "prev_public_key_hash": "other2",
                },
            },
        ]
        tip = await mgr._peer_branch_tip_by_hash_link(branch)
        self.assertEqual(tip["id"], "a2")

        # _peer_branch_kp0_key when _k0 missing
        mgr._k0 = None
        with self.assertRaises(RuntimeError):
            await mgr._peer_branch_kp0_key("edge_peer", {})
        mgr._k0 = {
            "private_key": bytes.fromhex(self.PRIV_HEX),
            "chain_code": bytes.fromhex(self._cc_hex()),
        }

        # get_peer_auth_keys: bad tip counter + tip_pkh mismatch
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr.advance_peer_auth_ratchet("edge_auth")
        st = mgr._peer_branches["edge_auth"]
        real_tip = await mgr._peer_branch_tip_by_hash_link(
            st["branch_inception_public_key_hash"]
        )

        async def tip_weird(b):
            t = dict(real_tip) if real_tip else {"public_key_hash": "Z", "counter": 0}
            t["counter"] = object()  # int() fails
            t["public_key_hash"] = "1NotMatchingSignKeyXXXXXXXXXXXX"
            return t

        mgr._peer_branch_tip_by_hash_link = tip_weird
        r = await mgr.get_peer_auth_keys("edge_auth", rotate=False)
        self.assertEqual(len(r), 6)

        # advance: epoch reroot path with PEER_BRANCH_EPOCH_STEPS=1
        mgr3 = self._make_mgr(cfg)
        with self._patch_kel_depth(mgr3), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr3.advance_peer_auth_ratchet("edge_epoch")
        mgr3.PEER_BRANCH_EPOCH_STEPS = 1
        st3 = mgr3._peer_branches["edge_epoch"]
        st3["epoch_len"] = 1  # next advance reroots
        with self._patch_kel_depth(mgr3), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            _, _, _, _, _, is_new = await mgr3.advance_peer_auth_ratchet("edge_epoch")
        self.assertTrue(is_new)
        self.assertEqual(mgr3._peer_branches["edge_epoch"]["epoch_len"], 1)
        self.assertGreaterEqual(
            int(mgr3._peer_branches["edge_epoch"].get("branch_generation") or 0), 1
        )
        bundle = await mgr3.peer_branch_wire_bundle("edge_epoch")
        self.assertTrue(bundle.get("announcement_txn"))
        self.assertTrue(bundle.get("confirming_txn"))

    async def test_tip_by_hash_link_orphan_advances(self):
        """Cover hash-link tip and orphan-advance last resort."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        kel = cfg.mongo.async_db.key_event_log
        kel.docs = [
            {
                "id": "bridge",
                "counter": 0,
                "branch_inception_public_key_hash": "br2",
                "public_key_hash": "br2",
                "prerotated_key_hash": "P",
                "txn": {
                    "public_key_hash": "br2",
                    "prerotated_key_hash": "P",
                    "prev_public_key_hash": "",
                },
            },
            {
                "id": "adv",
                "counter": 1,
                "branch_inception_public_key_hash": "br2",
                "public_key_hash": "P",
                "prerotated_key_hash": "Q",
                "txn": {
                    "public_key_hash": "P",
                    "prerotated_key_hash": "Q",
                    "prev_public_key_hash": "br2",
                },
            },
        ]
        tip = await mgr._peer_branch_tip_by_hash_link("br2")
        self.assertIsNotNone(tip)
        self.assertEqual(tip["id"], "adv")

        # orphan advances (no bridge, prev not linking) → last-resort max
        kel.docs = [
            {
                "id": "o1",
                "counter": 1,
                "branch_inception_public_key_hash": "br3",
                "public_key_hash": "O1",
                "prerotated_key_hash": "O2",
                "txn": {
                    "public_key_hash": "O1",
                    "prerotated_key_hash": "O2",
                    "prev_public_key_hash": "ZZZ",
                },
            },
            {
                "id": "o2",
                "counter": 5,
                "branch_inception_public_key_hash": "br3",
                "public_key_hash": "O9",
                "prerotated_key_hash": "O0",
                "txn": {
                    "public_key_hash": "O9",
                    "prerotated_key_hash": "O0",
                    "prev_public_key_hash": "YYY",
                },
            },
        ]
        tip2 = await mgr._peer_branch_tip_by_hash_link("br3")
        self.assertEqual(tip2["id"], "o2")

        # resume with tip that may not match Kp0 walk
        kel.docs = [
            {
                "counter": 0,
                "branch_peer": "peer_resume_bad",
                "branch_inception_public_key_hash": "br4",
                "public_key_hash": "br4",
                "root_depth": 0,
            },
            {
                "counter": 2,
                "branch_inception_public_key_hash": "br4",
                "public_key_hash": "T2",
                "prerotated_key_hash": "T3",
                "txn": {
                    "public_key_hash": "T2",
                    "prerotated_key_hash": "T3",
                    "prev_public_key_hash": "br4",
                },
            },
        ]
        with self._patch_kel_depth(mgr):
            st, is_new = await mgr._ensure_peer_branch_ready("peer_resume_bad")
        self.assertFalse(is_new)
        self.assertIn("epoch_len", st)

    async def test_peer_branches_are_isolated(self):
        """Entries written for peer A must never appear in peer B's branch
        (and vice versa) — the core scalability fix."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            # Peer A reconnects 3 times, peer B reconnects once.
            for _ in range(3):
                await mgr.advance_peer_auth_ratchet("peerA_sig")
            await mgr.advance_peer_auth_ratchet("peerB_sig")

        anchor_a = await mgr.peer_branch_inception_public_key_hash("peerA_sig")
        anchor_b = await mgr.peer_branch_inception_public_key_hash("peerB_sig")
        docs = cfg.mongo.async_db.key_event_log.docs

        a_docs = [
            d for d in docs if d.get("branch_inception_public_key_hash") == anchor_a
        ]
        b_docs = [
            d for d in docs if d.get("branch_inception_public_key_hash") == anchor_b
        ]

        self.assertEqual(len(a_docs), 4)  # Kp0 root + 3 advances
        self.assertEqual(len(b_docs), 2)  # Kp0 root + 1 advance
        # No overlap between the two peers' entries at all.
        a_ids = {d["id"] for d in a_docs}
        b_ids = {d["id"] for d in b_docs}
        self.assertEqual(a_ids & b_ids, set())

    async def test_resumes_branch_tip_across_calls(self):
        """A brand new manager instance (simulating a restart) must resume
        the peer's branch from its persisted tip rather than re-minting a
        bridge entry — even though the "current" on-chain/mempool anchor may
        have moved on by the time of the restart."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())

        mgr1 = self._make_mgr(cfg, kel_depth=2)
        with self._patch_kel_depth(mgr1), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr1.advance_peer_auth_ratchet("peerA_sig")
            (
                _,
                _,
                expected_next_priv,
                expected_next_pub,
                _,
                _,
            ) = await mgr1.advance_peer_auth_ratchet("peerA_sig")

        # Simulate a process restart *and* that 3 more on-chain/mempool
        # rotations have happened since (kel_depth moved from 2 → 5). The
        # resumed branch must still use the ORIGINAL root (depth 2, recorded
        # on the bridge entry), not blindly re-root at the new "latest".
        mgr2 = self._make_mgr(cfg, kel_depth=5)
        with self._patch_kel_depth(mgr2), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            cur_priv, cur_pub, *_ = await mgr2.advance_peer_auth_ratchet("peerA_sig")

        # mgr2 must resume from the tip mgr1 left behind, not restart at Kp0
        # and not re-root against the now-advanced "latest" anchor.
        self.assertEqual(cur_priv, expected_next_priv)
        self.assertEqual(cur_pub, expected_next_pub)

        docs = cfg.mongo.async_db.key_event_log.docs
        anchor = await mgr2.peer_branch_inception_public_key_hash("peerA_sig")
        branch_docs = [
            d for d in docs if d.get("branch_inception_public_key_hash") == anchor
        ]
        # root(0) + mgr1's 2 advances(1,2) + mgr2's 1 advance(3) = 4 entries
        self.assertEqual(len(branch_docs), 4)
        self.assertEqual(max(d["counter"] for d in branch_docs), 3)
        # Still exactly one Kp0 root entry for this peer — no re-minting.
        self.assertEqual(len([d for d in branch_docs if d["counter"] == 0]), 1)

    async def test_missing_peer_username_signature_is_fatal(self):
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)

        NodeKeyRotationManager._TEST_MODE = True
        try:
            with self.assertRaises(RuntimeError) as ctx:
                await mgr.advance_peer_auth_ratchet("")
            self.assertIn("username_signature", str(ctx.exception))
        finally:
            NodeKeyRotationManager._TEST_MODE = False

    async def test_missing_k0_is_fatal(self):
        """If K0 hasn't been derived yet (startup_check hasn't run), minting
        a new peer branch must fail loudly rather than silently rooting at
        garbage."""
        from yadacoin.core.keyrotation import NodeKeyRotationManager

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = NodeKeyRotationManager(cfg)
        mgr._second_factor = "mysecret"
        mgr._k0 = None  # never derived

        NodeKeyRotationManager._TEST_MODE = True
        try:
            with self.assertRaises(RuntimeError) as ctx:
                await mgr.advance_peer_auth_ratchet("peerA_sig")
            self.assertIn("KEL signing key is", str(ctx.exception))
        finally:
            NodeKeyRotationManager._TEST_MODE = False

    async def test_resolve_latest_kel_anchor_missing_second_factor_returns_none(self):
        """_resolve_latest_kel_anchor must bail out cleanly (not raise) when
        K0 is available but SECOND_FACTOR cannot be resolved at all."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        mgr._second_factor = ""

        with patch("yadacoin.core.keyrotation._read_second_factor", return_value=""):
            kn, depth = await mgr._resolve_latest_kel_anchor()

        self.assertIsNone(kn)
        self.assertEqual(depth, 0)

    async def test_resolve_latest_kel_anchor_build_error_falls_back_to_k0(self):
        """A KeyEventLog.get_latest error must be swallowed and
        treated as "no KEL yet" (depth 0) rather than propagating."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(side_effect=RuntimeError("mongo down")),
        ):
            kn, depth = await mgr._resolve_latest_kel_anchor()

        self.assertIsNotNone(kn)
        self.assertEqual(depth, 0)
        # depth 0 → 0 derivation steps applied → kn is just K0 itself.
        self.assertEqual(kn["private_key"], mgr._k0["private_key"])

    async def test_resolve_latest_kel_anchor_uses_prerotated_target(self):
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey

        from yadacoin.core.keyrotation import derive_secure_path

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        cur = mgr._k0
        for _ in range(2):
            cur = derive_secure_path(cur["private_key"], cur["chain_code"], "mysecret")
        target = str(
            P2PKHBitcoinAddress.from_pubkey(
                PrivateKey(cur["private_key"]).public_key.format(compressed=True)
            )
        )
        latest = MagicMock()
        latest.prerotated_key_hash = target
        latest.counter = 1
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=latest),
        ):
            resolved, depth = await mgr._resolve_latest_kel_anchor()

        self.assertEqual(depth, 2)
        self.assertEqual(resolved["private_key"], cur["private_key"])

    async def test_resolve_latest_kel_anchor_raises_when_target_unreachable(self):
        from yadacoin.core import keyrotation as kr

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        latest = MagicMock()
        latest.prerotated_key_hash = "1NotADerivableKELTipKey"
        latest.counter = 1
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=latest),
        ), patch.object(kr, "DERIVE_TIP_SIGNER_MAX_STEPS", 2):
            with self.assertRaises(kr.KelMiningRatchetNotReady):
                await mgr._resolve_latest_kel_anchor()

    async def test_resolve_latest_kel_anchor_non_string_target_uses_counter(self):
        from yadacoin.core.keyrotation import derive_secure_path

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        latest = MagicMock()
        latest.prerotated_key_hash = None
        latest.counter = 0
        expected = derive_secure_path(
            mgr._k0["private_key"], mgr._k0["chain_code"], "mysecret"
        )
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=latest),
        ):
            resolved, depth = await mgr._resolve_latest_kel_anchor()

        self.assertEqual(depth, 1)
        self.assertEqual(resolved["private_key"], expected["private_key"])

    def _seed_peer_branch(self, mgr, peer_key="peerA_username_signature"):
        """Pre-load an existing counter-0 branch so advance only does the tip write."""
        mgr._peer_branches[peer_key] = {
            "ratchet_key": {
                "private_key": bytes.fromhex(self.PRIV_HEX),
                "chain_code": bytes.fromhex(self._cc_hex()),
            },
            "ratchet_pub": self.PUB_HEX,
            "counter": 0,
            "prev_pkh": "1LatestKelTipAddress",
            "branch_inception_public_key_hash": "1Kp0Address",
            "inception_public_key_hash": "1Inception",
        }

    async def test_key_event_log_advance_write_errors_raise(self):
        """Advance must not bump in-memory tip if the durable log write fails —
        otherwise ratchet_chain deltas omit the step peers need to verify."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        self._seed_peer_branch(mgr)
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock(
            side_effect=RuntimeError("write failed")
        )

        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            with self.assertRaises(RuntimeError) as ctx:
                await mgr.advance_peer_auth_ratchet("peerA_username_signature")
        self.assertIn("write failed", str(ctx.exception))
        self.assertEqual(mgr._peer_branches["peerA_username_signature"]["counter"], 0)

    async def test_kel_pkh_unique_violation_is_repaired_and_retried(self):
        """Legacy unique __kel_pkh is dropped so counter 0+1 can share Kp0."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        self._seed_peer_branch(mgr)
        dup = Exception(
            "E11000 duplicate key error collection: yadacoin.key_event_log "
            'index: __kel_pkh dup key: { public_key_hash: "1PKH" }'
        )
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock(
            side_effect=[dup, None]  # fail once, succeed after repair
        )
        cfg.mongo.async_db.key_event_log.drop_index = AsyncMock()
        cfg.mongo.async_db.key_event_log.create_index = AsyncMock()

        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            result = await mgr.advance_peer_auth_ratchet("peerA_username_signature")

        self.assertTrue(result[0])
        cfg.mongo.async_db.key_event_log.drop_index.assert_awaited_with("__kel_pkh")
        cfg.mongo.async_db.key_event_log.create_index.assert_awaited()
        self.assertEqual(cfg.mongo.async_db.key_event_log.replace_one.await_count, 2)
        self.assertEqual(mgr._peer_branches["peerA_username_signature"]["counter"], 1)

    async def test_repair_kel_pkh_drop_and_create_failures_are_logged(self):
        """_repair_kel_pkh_unique_index swallows drop/create errors."""
        from yadacoin.core.keyrotation import _repair_kel_pkh_unique_index

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        cfg.mongo.async_db.key_event_log.drop_index = AsyncMock(
            side_effect=Exception("index missing")
        )
        cfg.mongo.async_db.key_event_log.create_index = AsyncMock(
            side_effect=Exception("create failed")
        )
        cfg.app_log = MagicMock()

        await _repair_kel_pkh_unique_index(cfg)

        cfg.app_log.debug.assert_called()
        cfg.app_log.warning.assert_called()
        self.assertTrue(
            any(
                "failed to recreate" in str(c)
                for c in cfg.app_log.warning.call_args_list
            )
        )

    async def test_kel_pkh_repair_retry_still_fails_raises(self):
        """After __kel_pkh repair, a second write failure still raises."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        self._seed_peer_branch(mgr)
        dup = Exception(
            "E11000 duplicate key error collection: yadacoin.key_event_log "
            'index: __kel_pkh dup key: { public_key_hash: "1PKH" }'
        )
        cfg.mongo.async_db.key_event_log.replace_one = AsyncMock(
            side_effect=[dup, RuntimeError("still broken")]
        )
        cfg.mongo.async_db.key_event_log.drop_index = AsyncMock()
        cfg.mongo.async_db.key_event_log.create_index = AsyncMock()
        cfg.app_log = MagicMock()

        with patch("yadacoin.core.transaction.Config", return_value=cfg):
            with self.assertRaises(RuntimeError) as ctx:
                await mgr.advance_peer_auth_ratchet("peerA_username_signature")
        self.assertIn("still broken", str(ctx.exception))
        self.assertEqual(mgr._peer_branches["peerA_username_signature"]["counter"], 0)
        self.assertTrue(
            any(
                "after __kel_pkh repair" in str(c)
                for c in cfg.app_log.warning.call_args_list
            )
        )

    async def test_peer_branch_root_write_error_is_swallowed(self):
        """First-contact branch root write failures are logged, not fatal."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        cfg.app_log = MagicMock()

        root_calls = {"n": 0}
        real_replace = cfg.mongo.async_db.key_event_log.replace_one

        async def flaky_replace(filt, doc, upsert=False):
            # Fail only the counter-0 branch_peer root upsert
            if filt.get("counter") == 0 and "branch_peer" in filt:
                root_calls["n"] += 1
                raise RuntimeError("root write failed")
            return await real_replace(filt, doc, upsert=upsert)

        cfg.mongo.async_db.key_event_log.replace_one = flaky_replace

        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            result = await mgr.advance_peer_auth_ratchet("peerRootFail_sig")

        self.assertTrue(result[0])
        self.assertEqual(root_calls["n"], 1)
        self.assertTrue(
            any(
                "peer branch root write error" in str(c)
                for c in cfg.app_log.debug.call_args_list
            )
        )

    async def test_peer_branch_inception_from_mongo_without_cache(self):
        """Read path returns branch_inception_public_key_hash from bridge doc."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        cfg.mongo.async_db.key_event_log.docs.append(
            {
                "branch_peer": "peerX",
                "counter": 0,
                "branch_inception_public_key_hash": "1BranchInceptionPKH",
                "public_key_hash": "1LegacyPKH",
            }
        )
        self.assertEqual(
            await mgr.peer_branch_inception_public_key_hash("peerX"),
            "1BranchInceptionPKH",
        )
        # fallback to public_key_hash when branch_inception missing
        cfg.mongo.async_db.key_event_log.docs.clear()
        cfg.mongo.async_db.key_event_log.docs.append(
            {
                "branch_peer": "peerY",
                "counter": 0,
                "public_key_hash": "1LegacyOnlyPKH",
            }
        )
        self.assertEqual(
            await mgr.peer_branch_inception_public_key_hash("peerY"),
            "1LegacyOnlyPKH",
        )

    async def test_main_inception_fallback_when_latest_kel_missing_tag(self):
        """When tip has no inception_public_key_hash, derive from inception pub."""
        from bitcoin.wallet import P2PKHBitcoinAddress

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        expected = str(P2PKHBitcoinAddress.from_pubkey(bytes.fromhex(self.PUB_HEX)))

        fake_entry = MagicMock()
        fake_entry.counter = mgr._test_kel_depth - 1
        fake_entry.public_key_hash = "1LatestKelTipAddress"
        fake_entry.inception_public_key_hash = None

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=fake_entry),
        ), patch("yadacoin.core.transaction.Config", return_value=cfg):
            await mgr.advance_peer_auth_ratchet("peerFallback_sig")

        bridge = next(
            d
            for d in cfg.mongo.async_db.key_event_log.docs
            if d.get("branch_peer") == "peerFallback_sig" and d.get("counter") == 0
        )
        self.assertEqual(bridge["inception_public_key_hash"], expected)

    async def test_main_inception_falls_back_to_kn_address_on_bad_inception(self):
        """Broken inception public_key uses kn_address as main inception tag."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        cfg.inception.public_key = "not-valid-hex"
        mgr = self._make_mgr(cfg)

        fake_entry = MagicMock()
        fake_entry.counter = mgr._test_kel_depth - 1
        fake_entry.public_key_hash = "1LatestKelTipAddress"
        fake_entry.inception_public_key_hash = None

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(return_value=fake_entry),
        ), patch("yadacoin.core.transaction.Config", return_value=cfg):
            await mgr.advance_peer_auth_ratchet("peerBadInception_sig")

        bridge = next(
            d
            for d in cfg.mongo.async_db.key_event_log.docs
            if d.get("branch_peer") == "peerBadInception_sig" and d.get("counter") == 0
        )
        # kn_address is a real P2PKH derived from kn at root depth
        self.assertTrue(bridge["inception_public_key_hash"])
        self.assertNotEqual(bridge["inception_public_key_hash"], "not-valid-hex")

    async def test_mempool_write_error_is_logged(self):
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock(
            side_effect=RuntimeError("mempool down")
        )
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr.advance_peer_auth_ratchet("peerMempoolErr_sig")
        self.assertTrue(cfg.app_log.warning.called)
        self.assertTrue(
            any(
                "branch announcement mempool" in str(c)
                for c in cfg.app_log.warning.call_args_list
            )
        )

    async def test_node_mode_broadcasts_branch_announcement(self):
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        cfg.modes = ["node"]
        cfg.nodeShared = MagicMock()
        cfg.nodeShared.write_params = AsyncMock()

        async def _peers():
            yield MagicMock(name="stream1")

        cfg.peer.get_sync_peers = _peers
        mgr = self._make_mgr(cfg)
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr.advance_peer_auth_ratchet("peerBroadcast_sig")
        # unconfirmed + confirming
        self.assertEqual(cfg.nodeShared.write_params.await_count, 2)

    async def test_node_mode_broadcast_error_is_swallowed(self):
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        cfg.modes = ["node"]
        cfg.nodeShared = MagicMock()
        cfg.nodeShared.write_params = AsyncMock(side_effect=RuntimeError("net"))

        async def _peers():
            yield MagicMock(name="stream1")

        cfg.peer.get_sync_peers = _peers
        mgr = self._make_mgr(cfg)
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            # should not raise
            await mgr.advance_peer_auth_ratchet("peerBroadcastErr_sig")
        self.assertTrue(cfg.app_log.debug.called)

    async def test_resume_legacy_anchor_public_key_and_missing_branch_inception(self):
        """Resume path: empty branch_inception → kp0_address; legacy tip lookup;
        tip supplies main_inception_public_key_hash when bridge lacks it."""
        from bitcoin.wallet import P2PKHBitcoinAddress

        from yadacoin.core.keyrotation import _CoincurvePrivateKey, derive_secure_path

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        second_factor = "mysecret"
        peer_sig = "legacyPeer_sig"
        peer_factor = mgr.peer_branch_factor(peer_sig)
        root_depth = self.KEL_DEPTH
        cur_root = {
            "private_key": bytes.fromhex(self.PRIV_HEX),
            "chain_code": bytes.fromhex(self._cc_hex()),
        }
        for _ in range(root_depth):
            cur_root = derive_secure_path(
                cur_root["private_key"], cur_root["chain_code"], second_factor
            )
        kp0 = derive_secure_path(
            cur_root["private_key"], cur_root["chain_code"], peer_factor
        )
        kp0_pub = (
            _CoincurvePrivateKey(kp0["private_key"])
            .public_key.format(compressed=True)
            .hex()
        )
        kp0_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(kp0["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )
        # Real tip after two advances: pkh=addr(Kp1), pre=addr(Kp2)
        kp1 = derive_secure_path(kp0["private_key"], kp0["chain_code"], peer_factor)
        kp1_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(kp1["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )
        kp2 = derive_secure_path(kp1["private_key"], kp1["chain_code"], peer_factor)
        kp2_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(kp2["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )
        tip_main_inception = "1TipMainInceptionXXXXXXXXXXXXXXX"
        # Bridge without branch_inception / inception tags (legacy shape)
        cfg.mongo.async_db.key_event_log.docs.append(
            {
                "branch_peer": peer_sig,
                "counter": 0,
                "root_depth": root_depth,
                "anchor_public_key": kp0_pub,
                "public_key": kp0_pub,
                # deliberately omit branch_inception_public_key_hash, public_key_hash,
                # branch_commit, inception_public_key_hash
            }
        )
        # Tip only matchable via legacy anchor_public_key (no branch field)
        cfg.mongo.async_db.key_event_log.docs.append(
            {
                "anchor_public_key": kp0_pub,
                "counter": 2,
                "public_key_hash": kp1_address,
                "prerotated_key_hash": kp2_address,
                "inception_public_key_hash": tip_main_inception,
            }
        )

        state, is_new = await mgr._ensure_peer_branch_ready(peer_sig)
        self.assertFalse(is_new)
        self.assertEqual(state["branch_inception_public_key_hash"], kp0_address)
        self.assertEqual(state["inception_public_key_hash"], tip_main_inception)
        self.assertEqual(state["counter"], 2)
        self.assertEqual(state["prev_pkh"], kp1_address)
        self.assertEqual(
            str(
                P2PKHBitcoinAddress.from_pubkey(
                    _CoincurvePrivateKey(
                        state["ratchet_key"]["private_key"]
                    ).public_key.format(compressed=True)
                )
            ),
            kp2_address,
        )

    async def test_peer_branch_tip_by_hash_link_empty_and_walk(self):
        """Hash-link tip: empty branch, empty docs, walk, cycle, no-roots."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        kel = cfg.mongo.async_db.key_event_log

        self.assertIsNone(await mgr._peer_branch_tip_by_hash_link(""))
        self.assertIsNone(await mgr._peer_branch_tip_by_hash_link("branchX"))

        # Linear chain A→B→C via prerotated
        kel.docs = [
            {
                "id": "a",
                "counter": 0,
                "public_key_hash": "A",
                "prerotated_key_hash": "B",
                "txn": {
                    "public_key_hash": "A",
                    "prerotated_key_hash": "B",
                    "prev_public_key_hash": "",
                },
            },
            {
                "id": "b",
                "counter": 1,
                "public_key_hash": "B",
                "prerotated_key_hash": "C",
                "txn": {
                    "public_key_hash": "B",
                    "prerotated_key_hash": "C",
                    "prev_public_key_hash": "A",
                },
            },
            {
                "id": "c",
                "counter": 2,
                "public_key_hash": "C",
                "prerotated_key_hash": "D",
                "txn": {
                    "public_key_hash": "C",
                    "prerotated_key_hash": "D",
                    "prev_public_key_hash": "B",
                },
            },
            # junk high counter — must not win tip
            {
                "id": "junk",
                "counter": 9999,
                "public_key_hash": "Z",
                "prerotated_key_hash": "Y",
                "txn": {
                    "public_key_hash": "Z",
                    "prerotated_key_hash": "Y",
                    "prev_public_key_hash": "X",
                },
            },
        ]
        # Restrict filter: only docs with matching branch field
        for d in kel.docs:
            d["branch_inception_public_key_hash"] = "br"
        tip = await mgr._peer_branch_tip_by_hash_link("br")
        self.assertEqual(tip["id"], "c")

        # Cycle: A→B→A
        kel.docs = [
            {
                "id": "a",
                "counter": 0,
                "branch_inception_public_key_hash": "cyc",
                "public_key_hash": "A",
                "prerotated_key_hash": "B",
                "txn": {"prev_public_key_hash": ""},
            },
            {
                "id": "b",
                "counter": 1,
                "branch_inception_public_key_hash": "cyc",
                "public_key_hash": "B",
                "prerotated_key_hash": "A",
                "txn": {"prev_public_key_hash": "A"},
            },
        ]
        tip = await mgr._peer_branch_tip_by_hash_link("cyc")
        self.assertIn(tip["id"], ("a", "b"))

        # No empty-prev roots — orphan cluster prefers max counter (resume tip)
        kel.docs = [
            {
                "id": "m1",
                "counter": 5,
                "branch_inception_public_key_hash": "nr",
                "public_key_hash": "M1",
                "prerotated_key_hash": "",
                "txn": {"prev_public_key_hash": "P"},
            },
            {
                "id": "m0",
                "counter": 3,
                "branch_inception_public_key_hash": "nr",
                "public_key_hash": "M0",
                "prerotated_key_hash": "",
                "txn": {"prev_public_key_hash": "P"},
            },
        ]
        tip = await mgr._peer_branch_tip_by_hash_link("nr")
        self.assertEqual(tip["id"], "m1")

        # Bad counter field exercises _ctr except path (prev set so
        # short-circuit does not skip _ctr in the roots filter).
        kel.docs = [
            {
                "id": "badc",
                "counter": "not-an-int",
                "branch_inception_public_key_hash": "bc",
                "public_key_hash": "BC",
                "prerotated_key_hash": "",
                "txn": {"prev_public_key_hash": "PARENT"},
            },
            {
                "id": "badc2",
                "counter": "also-bad",
                "branch_inception_public_key_hash": "bc",
                "public_key_hash": "BD",
                "prerotated_key_hash": "",
                "txn": {"prev_public_key_hash": "PARENT2"},
            },
        ]
        tip = await mgr._peer_branch_tip_by_hash_link("bc")
        self.assertIsNotNone(tip)

        # Same-id / self-skip + others fallback when prev does not match
        kel.docs = [
            {
                "id": "r",
                "counter": 0,
                "branch_inception_public_key_hash": "fb",
                "public_key_hash": "R",
                "prerotated_key_hash": "N",
                "txn": {"prev_public_key_hash": ""},
            },
            {
                "id": "n1",
                "counter": 1,
                "branch_inception_public_key_hash": "fb",
                "public_key_hash": "N",
                "prerotated_key_hash": "",
                "txn": {"prev_public_key_hash": "OTHER"},
            },
            {
                "id": "n2",
                "counter": 5,
                "branch_inception_public_key_hash": "fb",
                "public_key_hash": "N",
                "prerotated_key_hash": "",
                "txn": {"prev_public_key_hash": "ALSO"},
            },
        ]
        tip = await mgr._peer_branch_tip_by_hash_link("fb")
        self.assertEqual(tip["id"], "n2")

        # Duplicate id on same pkh exercises continue-self branches
        kel.docs = [
            {
                "id": "dup",
                "counter": 0,
                "branch_inception_public_key_hash": "dupb",
                "public_key_hash": "D",
                "prerotated_key_hash": "D",
                "txn": {"prev_public_key_hash": ""},
            },
            {
                "id": "dup",
                "counter": 1,
                "branch_inception_public_key_hash": "dupb",
                "public_key_hash": "D",
                "prerotated_key_hash": "",
                "txn": {"prev_public_key_hash": "D"},
            },
        ]
        tip = await mgr._peer_branch_tip_by_hash_link("dupb")
        self.assertIsNotNone(tip)

    async def test_resume_root_only_sets_prev_to_tip_pkh(self):
        """Counter-0 tip with pkh==kp0 sets prev_pkh to tip pkh."""
        from bitcoin.wallet import P2PKHBitcoinAddress

        from yadacoin.core.keyrotation import _CoincurvePrivateKey, derive_secure_path

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        second_factor = "mysecret"
        peer_sig = "rootOnly_sig"
        peer_factor = mgr.peer_branch_factor(peer_sig)
        root_depth = self.KEL_DEPTH
        cur_root = {
            "private_key": bytes.fromhex(self.PRIV_HEX),
            "chain_code": bytes.fromhex(self._cc_hex()),
        }
        for _ in range(root_depth):
            cur_root = derive_secure_path(
                cur_root["private_key"], cur_root["chain_code"], second_factor
            )
        kp0 = derive_secure_path(
            cur_root["private_key"], cur_root["chain_code"], peer_factor
        )
        kp0_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(kp0["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )
        cfg.mongo.async_db.key_event_log.docs.append(
            {
                "branch_peer": peer_sig,
                "counter": 0,
                "root_depth": root_depth,
                "branch_inception_public_key_hash": kp0_address,
                "public_key_hash": kp0_address,
                "prerotated_key_hash": "1NextOnly",
                "txn": {
                    "public_key_hash": kp0_address,
                    "prerotated_key_hash": "1NextOnly",
                    "prev_public_key_hash": "1SomeParent",
                },
            }
        )
        state, is_new = await mgr._ensure_peer_branch_ready(peer_sig)
        self.assertFalse(is_new)
        self.assertEqual(state["counter"], 0)
        self.assertEqual(state["prev_pkh"], kp0_address)

    async def test_resume_unmatched_tip_pkh_falls_back_to_kp0(self):
        """If tip.public_key_hash is not on the derived path, resume at Kp0."""
        from bitcoin.wallet import P2PKHBitcoinAddress

        from yadacoin.core.keyrotation import _CoincurvePrivateKey, derive_secure_path

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        second_factor = "mysecret"
        peer_sig = "unmatchedTip_sig"
        peer_factor = mgr.peer_branch_factor(peer_sig)
        root_depth = self.KEL_DEPTH
        cur_root = {
            "private_key": bytes.fromhex(self.PRIV_HEX),
            "chain_code": bytes.fromhex(self._cc_hex()),
        }
        for _ in range(root_depth):
            cur_root = derive_secure_path(
                cur_root["private_key"], cur_root["chain_code"], second_factor
            )
        kp0 = derive_secure_path(
            cur_root["private_key"], cur_root["chain_code"], peer_factor
        )
        kp0_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(kp0["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )
        foreign = "1NotOnPathXXXXXXXXXXXXXXXXXXXXXX"
        cfg.mongo.async_db.key_event_log.docs.extend(
            [
                {
                    "branch_peer": peer_sig,
                    "counter": 0,
                    "root_depth": root_depth,
                    "branch_inception_public_key_hash": kp0_address,
                    "public_key_hash": kp0_address,
                    "prerotated_key_hash": foreign,
                    "txn": {
                        "public_key_hash": kp0_address,
                        "prerotated_key_hash": foreign,
                        "prev_public_key_hash": "",
                    },
                },
                {
                    "branch_inception_public_key_hash": kp0_address,
                    "counter": 3,
                    "public_key_hash": foreign,
                    "prerotated_key_hash": "1AlsoNotOnPathXXXXXXXXXXXXXXXXX",
                    "txn": {
                        "public_key_hash": foreign,
                        "prerotated_key_hash": "1AlsoNotOnPathXXXXXXXXXXXXXXXXX",
                        "prev_public_key_hash": kp0_address,
                    },
                },
            ]
        )
        state, is_new = await mgr._ensure_peer_branch_ready(peer_sig)
        self.assertFalse(is_new)
        self.assertEqual(state["counter"], 0)
        self.assertEqual(state["prev_pkh"], kp0_address)
        self.assertTrue(
            any(
                "could not match tip pkh" in str(c)
                for c in cfg.app_log.warning.call_args_list
            )
        )

    async def test_resume_tip_pre_mismatch_logs_warning(self):
        """When derived next hop != tip.prerotated, warn but still resume."""
        from bitcoin.wallet import P2PKHBitcoinAddress

        from yadacoin.core.keyrotation import _CoincurvePrivateKey, derive_secure_path

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        second_factor = "mysecret"
        peer_sig = "preMismatch_sig"
        peer_factor = mgr.peer_branch_factor(peer_sig)
        root_depth = self.KEL_DEPTH
        cur_root = {
            "private_key": bytes.fromhex(self.PRIV_HEX),
            "chain_code": bytes.fromhex(self._cc_hex()),
        }
        for _ in range(root_depth):
            cur_root = derive_secure_path(
                cur_root["private_key"], cur_root["chain_code"], second_factor
            )
        kp0 = derive_secure_path(
            cur_root["private_key"], cur_root["chain_code"], peer_factor
        )
        kp0_address = str(
            P2PKHBitcoinAddress.from_pubkey(
                _CoincurvePrivateKey(kp0["private_key"]).public_key.format(
                    compressed=True
                )
            )
        )
        wrong_pre = "1WrongPreXXXXXXXXXXXXXXXXXXXXXX"
        cfg.mongo.async_db.key_event_log.docs.extend(
            [
                {
                    "branch_peer": peer_sig,
                    "counter": 0,
                    "root_depth": root_depth,
                    "branch_inception_public_key_hash": kp0_address,
                    "public_key_hash": kp0_address,
                    "prerotated_key_hash": kp0_address,
                    "id": "root",
                    "txn": {
                        "public_key_hash": kp0_address,
                        "prerotated_key_hash": kp0_address,
                        "prev_public_key_hash": "",
                    },
                },
                {
                    "branch_inception_public_key_hash": kp0_address,
                    "counter": 1,
                    "public_key_hash": kp0_address,
                    "prerotated_key_hash": wrong_pre,
                    "id": "adv1",
                    "txn": {
                        "public_key_hash": kp0_address,
                        "prerotated_key_hash": wrong_pre,
                        "prev_public_key_hash": kp0_address,
                    },
                },
            ]
        )
        state, is_new = await mgr._ensure_peer_branch_ready(peer_sig)
        self.assertFalse(is_new)
        self.assertEqual(state["counter"], 1)
        self.assertTrue(
            any(
                "tip.prerotated" in str(c) or "next-hop" in str(c)
                for c in cfg.app_log.warning.call_args_list
            )
        )

    async def test_reroot_helpers_edge_paths(self):
        """Cover empty-id, wire-bundle, supersede errors, NeedsReroot advance."""

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        kel = cfg.mongo.async_db.key_event_log

        self.assertIsNone(await mgr._active_peer_branch_bridge(""))
        self.assertFalse(await mgr.peer_branch_contains_pkh("", "x"))
        self.assertFalse(await mgr.peer_branch_contains_pkh("b", ""))
        empty = await mgr.peer_branch_wire_bundle("")
        self.assertEqual(empty["branch_inception_pkh"], "")

        # cache-only wire bundle (no bridge doc)
        mgr._peer_branches["ghost"] = {
            "branch_inception_public_key_hash": "1GhostInceptionXXXXXXXXXXXXXXX"
        }
        wb = await mgr.peer_branch_wire_bundle("ghost")
        self.assertEqual(wb["branch_inception_pkh"], "1GhostInceptionXXXXXXXXXXXXXXX")

        # bad generation on bridge
        kel.docs = [
            {
                "counter": 0,
                "branch_peer": "badgen",
                "branch_inception_public_key_hash": "1BadGen",
                "public_key_hash": "1BadGen",
                "branch_generation": object(),
                "txn": {"id": "t"},
                "announcement_txn": {"id": "a"},
                "confirming_txn": {"id": "c"},
            }
        ]
        wb2 = await mgr.peer_branch_wire_bundle("badgen")
        self.assertEqual(wb2["branch_generation"], 0)
        self.assertEqual(wb2["announcement_txn"]["id"], "a")

        with self.assertRaises(ValueError):
            await mgr.reroot_peer_branch("")

        # supersede exception paths
        async def boom_del(filt):
            raise RuntimeError("del")

        async def boom_upd(filt, update, upsert=False):
            raise RuntimeError("upd")

        kel.delete_many = boom_del
        kel.update_many = boom_upd
        await mgr._supersede_peer_branch("p", "1OldInception")
        await mgr._supersede_peer_branch("p2", "")  # identity-only update fails soft

        # restore collection methods
        kel2 = _FakeKeyEventLogCollection()
        cfg.mongo.async_db.key_event_log = kel2
        mgr = self._make_mgr(cfg)

        # reroot with bad generation on existing bridge
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr.advance_peer_auth_ratchet("reroot_peer")
        br = await mgr._active_peer_branch_bridge("reroot_peer")
        br["branch_generation"] = "nope"
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            st, is_new = await mgr.reroot_peer_branch("reroot_peer")
        self.assertTrue(is_new)
        self.assertEqual(int(st.get("branch_generation") or 0), 1)

        # size → NeedsReroot inside advance (not just guard)
        mgr2 = self._make_mgr(cfg)
        mgr2.PEER_BRANCH_MAX_DOCS_PER_PEER = 2
        mgr2.PEER_BRANCH_ALERT_COOLDOWN_S = 0
        with self._patch_kel_depth(mgr2), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr2.advance_peer_auth_ratchet("size_reroot")
            # inflate past max
            branch = await mgr2.peer_branch_inception_public_key_hash("size_reroot")
            for i in range(5):
                cfg.mongo.async_db.key_event_log.docs.append(
                    {
                        "counter": 50 + i,
                        "branch_inception_public_key_hash": branch,
                        "public_key_hash": f"x{i}",
                    }
                )
            # next advance should reroot rather than raise
            _, _, _, _, _, is_new2 = await mgr2.advance_peer_auth_ratchet("size_reroot")
        self.assertTrue(is_new2)

        # epoch_len trigger with EPOCH_STEPS=1
        mgr3 = self._make_mgr(cfg)
        mgr3.PEER_BRANCH_EPOCH_STEPS = 1
        with self._patch_kel_depth(mgr3), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr3.advance_peer_auth_ratchet("epoch1")
            await mgr3.advance_peer_auth_ratchet("epoch1")
        self.assertGreaterEqual(
            int(mgr3._peer_branches["epoch1"].get("branch_generation") or 0), 1
        )

        # monitor oversize path with low max
        mgr4 = self._make_mgr(cfg)
        mgr4.PEER_BRANCH_MAX_DOCS_PER_PEER = 1
        with self._patch_kel_depth(mgr4), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr4.advance_peer_auth_ratchet("mon_peer")
            await mgr4.advance_peer_auth_ratchet("mon_peer")
        snap = await mgr4.peer_branch_monitor_snapshot(refresh=True)
        self.assertTrue(snap.get("oversize_peers") or snap.get("max_docs_peer", 0) >= 1)

        # After reroot, bad epoch_len on returned state (except path 1928-1929)
        mgr5 = self._make_mgr(cfg)
        mgr5.PEER_BRANCH_EPOCH_STEPS = 1
        with self._patch_kel_depth(mgr5), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr5.advance_peer_auth_ratchet("bad_el")
        real_reroot = mgr5.reroot_peer_branch

        async def reroot_bad_el(identity, branch_type=""):
            st, flag = await real_reroot(identity, branch_type=branch_type)
            st = dict(st)
            st["epoch_len"] = object()
            mgr5._peer_branches[identity] = st
            return st, flag

        mgr5.reroot_peer_branch = reroot_bad_el
        mgr5._peer_branches["bad_el"]["epoch_len"] = 1
        with self._patch_kel_depth(mgr5), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr5.advance_peer_auth_ratchet("bad_el")
        self.assertEqual(mgr5._peer_branches["bad_el"]["epoch_len"], 1)

        # resume with non-int branch_generation on bridge
        mgr6 = self._make_mgr(cfg)
        with self._patch_kel_depth(mgr6), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ):
            await mgr6.advance_peer_auth_ratchet("bad_gen_resume")
        br = await mgr6._active_peer_branch_bridge("bad_gen_resume")
        br["branch_generation"] = object()
        mgr6._peer_branches.pop("bad_gen_resume", None)
        st6, _ = await mgr6._ensure_peer_branch_ready("bad_gen_resume")
        self.assertEqual(st6.get("branch_generation"), 0)

    async def test_peer_branch_cache_snapshot_without_refresh(self):
        """In-memory count cache: empty keys, increments, and default snapshot."""
        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        mgr = self._make_mgr(cfg)
        mgr.PEER_BRANCH_MAX_DOCS_PER_PEER = 2

        mgr.remember_peer_branch_count("", "peer", 9)
        mgr.remember_peer_branch_count("   ", "peer", 9)
        mgr.note_peer_branch_added("", "peer", 1)
        mgr.note_peer_branch_added("branch-a", "peer", 0)
        mgr.note_peer_branch_added("branch-a", "", -1)
        self.assertEqual(mgr._peer_branch_doc_counts, {})

        mgr.note_peer_branch_added("branch-a", "", 1)
        self.assertEqual(mgr._peer_branch_doc_counts["branch-a"]["docs"], 1)
        self.assertNotIn("peer", mgr._peer_branch_doc_counts["branch-a"])

        mgr.note_peer_branch_added("branch-a", "p" * 60, 4)
        self.assertEqual(mgr._peer_branch_doc_counts["branch-a"]["docs"], 5)
        self.assertEqual(len(mgr._peer_branch_doc_counts["branch-a"]["peer"]), 48)

        mgr.remember_peer_branch_count("branch-b", "pb", 1)
        mgr.note_peer_branch_added("branch-b", "pb", 3)
        self.assertEqual(mgr._peer_branch_doc_counts["branch-b"]["docs"], 4)
        mgr._peer_branch_doc_counts["branch-empty"] = None

        for i in range(6):
            mgr.remember_peer_branch_count(f"over-{i}", f"peer-{i}", 10 + i)

        snap = mgr.peer_branch_cached_snapshot()
        self.assertTrue(snap["cached"])
        self.assertEqual(len(snap["oversize_peers"]), 5)
        docs = [item["docs"] for item in snap["oversize_peers"]]
        self.assertEqual(docs, sorted(docs, reverse=True))
        self.assertEqual(docs[0], 15)
        self.assertLessEqual(len(snap["oversize_peers"][0]["peer"]), 32)

        cold = await mgr.peer_branch_monitor_snapshot()
        self.assertTrue(cold["cached"])
        self.assertGreater(mgr._peer_branch_monitor_stats.get("last_check") or 0, 0)
        self.assertEqual(cold["oversize_peers"], snap["oversize_peers"])
        self.assertEqual(cold["max_docs_peer"], 15)

    async def test_branch_identity_cleared_before_fork(self):
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.transaction import Transaction

        cfg = _make_branch_config(self.PRIV_HEX, self.PUB_HEX, self._cc_hex())
        latest = MagicMock()
        latest.block.index = CHAIN.KEL_BRANCH_IDENTITY_FORK - 1
        cfg.LatestBlock = latest
        mgr = self._make_mgr(cfg)
        with self._patch_kel_depth(mgr), patch(
            "yadacoin.core.transaction.Config", return_value=cfg
        ), patch(
            "yadacoin.core.identityannouncement.IdentityAnnouncement.get_by_username_signature",
            new=AsyncMock(return_value={"txn": {"id": "identity-txn"}}),
        ):
            await mgr.advance_peer_auth_ratchet("peerA_username_signature")
        announce = next(
            t
            for t in cfg.mongo.async_db.miner_transactions.docs
            if isinstance(t.get("relationship"), dict)
            and "branch" in t.get("relationship", {})
        )
        announce_txn = Transaction.from_dict(announce)
        self.assertEqual(announce_txn.relationship.identity_announcement, "")


class TestBranchIdentityHelpers(AsyncTestCase):
    async def test_fork_active_and_lookup_edges(self):
        from yadacoin.core.chain import CHAIN
        from yadacoin.core.keyrotation import (
            _branch_identity_fork_active,
            _peer_identity_announcement_txn_id,
        )

        self.assertFalse(_branch_identity_fork_active(object()))
        latest = MagicMock()
        latest.block.index = CHAIN.KEL_BRANCH_IDENTITY_FORK
        cfg = MagicMock()
        cfg.LatestBlock = latest
        self.assertTrue(_branch_identity_fork_active(cfg))
        self.assertEqual(await _peer_identity_announcement_txn_id(cfg, ""), "")
        self.assertEqual(
            await _peer_identity_announcement_txn_id(cfg, "livestream:chan"), ""
        )
        with patch(
            "yadacoin.core.identityannouncement.IdentityAnnouncement.get_by_username_signature",
            new=AsyncMock(side_effect=RuntimeError("lookup failed")),
        ):
            self.assertEqual(await _peer_identity_announcement_txn_id(cfg, "sig"), "")


# ---------------------------------------------------------------------------
# _walk_forward
# ---------------------------------------------------------------------------


class TestWalkForwardFromLatest(AsyncTestCase):
    """Tests for the secondary walk performed by get_latest after the
    _latest_from_inception_tag fast-path, to catch any untagged successors."""

    @patch("yadacoin.core.keyeventlog.Config")
    async def test_no_untagged_returns_original_latest(self, mock_cfg_cls):
        from yadacoin.core.keyeventlog import KeyEventLog

        cfg = MagicMock()
        mock_cfg_cls.return_value = cfg
        cfg.mongo.async_db.blocks.aggregate.return_value.to_list = AsyncMock(
            return_value=[]
        )
        cfg.mongo.async_db.miner_transactions.find_one = AsyncMock(return_value=None)

        latest = MagicMock()
        latest.inception_public_key_hash = "0xabc"
        latest.counter = 2
        latest.prerotated_key_hash = "1addr"

        result = await KeyEventLog._walk_forward(latest, "02pub", onchain_only=True)
        self.assertIs(result, latest)

    @patch("yadacoin.core.keyeventlog.Config")
    async def test_finds_and_tags_onchain_untagged_successor(self, mock_cfg_cls):
        from yadacoin.core.keyeventlog import KeyEventLog

        cfg = MagicMock()
        mock_cfg_cls.return_value = cfg

        candidate = MagicMock()
        candidate.inception_public_key_hash = None
        candidate.counter = None
        candidate.prerotated_key_hash = "1succ_next"
        candidate.public_key_hash = "1succ_addr"
        candidate.transaction_signature = "succ_sig"
        candidate.mempool = False

        cfg.mongo.async_db.blocks.aggregate.return_value.to_list = AsyncMock(
            return_value=[
                {
                    "transactions": {
                        "public_key_hash": "1succ_addr",
                        "prerotated_key_hash": "1succ_next",
                        "transaction_signature": "succ_sig",
                    }
                }
            ]
        )
        cfg.mongo.async_db.miner_transactions.find_one = AsyncMock(return_value=None)
        tag_mock = AsyncMock()
        cfg.mongo.async_db.key_event_log = MagicMock()
        cfg.mongo.async_db.key_event_log.replace_one = tag_mock

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog._tag_kel_entry_in_mongo",
            new=AsyncMock(),
        ), patch(
            "yadacoin.core.transaction.Transaction.from_dict",
            return_value=candidate,
        ):
            latest = MagicMock()
            latest.inception_public_key_hash = "0xabc"
            latest.counter = 2
            latest.prerotated_key_hash = "1succ_addr"

            result = await KeyEventLog._walk_forward(latest, "02pub", onchain_only=True)

        self.assertEqual(result.counter, 3)
        self.assertEqual(result.inception_public_key_hash, "0xabc")
        self.assertIs(result, candidate)

    @patch("yadacoin.core.keyeventlog.Config")
    async def test_finds_and_tags_mempool_untagged_successor(self, mock_cfg_cls):
        from yadacoin.core.keyeventlog import KeyEventLog

        cfg = MagicMock()
        mock_cfg_cls.return_value = cfg
        cfg.mongo.async_db.blocks.aggregate.return_value.to_list = AsyncMock(
            return_value=[]
        )

        candidate = MagicMock()
        candidate.inception_public_key_hash = None
        candidate.counter = None
        candidate.prerotated_key_hash = "1mem_next"
        candidate.public_key_hash = "1mem_addr"
        candidate.transaction_signature = "mem_sig"
        candidate.mempool = False

        cfg.mongo.async_db.miner_transactions.find_one = AsyncMock(
            return_value={
                "public_key_hash": "1mem_addr",
                "prerotated_key_hash": "1mem_next",
                "transaction_signature": "mem_sig",
            }
        )
        tag_mock = AsyncMock()
        cfg.mongo.async_db.key_event_log = MagicMock()
        cfg.mongo.async_db.key_event_log.replace_one = tag_mock

        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog._tag_kel_entry_in_mongo",
            new=AsyncMock(),
        ), patch(
            "yadacoin.core.transaction.Transaction.from_dict",
            return_value=candidate,
        ):
            latest = MagicMock()
            latest.inception_public_key_hash = "0xabc"
            latest.counter = 2
            latest.prerotated_key_hash = "1mem_addr"

            result = await KeyEventLog._walk_forward(
                latest, "02pub", onchain_only=False
            )

        self.assertEqual(result.counter, 3)
        self.assertEqual(result.inception_public_key_hash, "0xabc")
        self.assertTrue(getattr(result, "mempool", False))

    @patch("yadacoin.core.keyeventlog.Config")
    async def test_onchain_only_skips_mempool(self, mock_cfg_cls):
        from yadacoin.core.keyeventlog import KeyEventLog

        cfg = MagicMock()
        mock_cfg_cls.return_value = cfg
        cfg.mongo.async_db.blocks.aggregate.return_value.to_list = AsyncMock(
            return_value=[]
        )
        cfg.mongo.async_db.miner_transactions.find_one = AsyncMock(
            return_value={"transaction_signature": "mem_sig"}
        )

        latest = MagicMock()
        latest.inception_public_key_hash = "0xabc"
        latest.counter = 2
        latest.prerotated_key_hash = "1addr"

        result = await KeyEventLog._walk_forward(latest, "02pub", onchain_only=True)
        self.assertIs(result, latest)
        cfg.mongo.async_db.miner_transactions.find_one.assert_not_awaited()

    @patch("yadacoin.core.keyeventlog.Config")
    async def test_walk_forward_follows_chain_of_tagged_successors(self, mock_cfg_cls):
        """Regression: already-tagged intermediates must not freeze get_latest
        on a stale tip (pool was parenting coinbase off a non-tip key)."""
        from yadacoin.core.keyeventlog import KeyEventLog

        cfg = MagicMock()
        mock_cfg_cls.return_value = cfg

        mid = MagicMock()
        mid.inception_public_key_hash = "0xabc"
        mid.counter = 3
        mid.prerotated_key_hash = "1tip_addr"
        mid.public_key_hash = "1mid_addr"
        mid.transaction_signature = "mid_sig"

        tip = MagicMock()
        tip.inception_public_key_hash = "0xabc"
        tip.counter = 4
        tip.prerotated_key_hash = "1after_tip"
        tip.public_key_hash = "1tip_addr"
        tip.transaction_signature = "tip_sig"

        # Walk: start -> mid -> tip -> none
        cfg.mongo.async_db.blocks.aggregate.return_value.to_list = AsyncMock(
            side_effect=[
                [{"transactions": {"public_key_hash": "1mid_addr"}}],
                [{"transactions": {"public_key_hash": "1tip_addr"}}],
                [],
            ]
        )
        cfg.mongo.async_db.miner_transactions.find_one = AsyncMock(return_value=None)

        latest = MagicMock()
        latest.inception_public_key_hash = "0xabc"
        latest.counter = 2
        latest.prerotated_key_hash = "1mid_addr"
        latest.public_key_hash = "1start"
        latest.transaction_signature = "start_sig"

        with patch(
            "yadacoin.core.transaction.Transaction.from_dict",
            side_effect=[mid, tip],
        ), patch(
            "yadacoin.core.keyeventlog.KeyEventLog.find_recovery_successor",
            new=AsyncMock(return_value=None),
        ):
            result = await KeyEventLog._walk_forward(latest, "02pub", onchain_only=True)

        self.assertIs(result, tip)
        self.assertEqual(result.counter, 4)


class TestCoinbaseKelContinuity(AsyncTestCase):
    """Coinbase must parent the on-chain tip's prerotated key (no skips)."""

    @patch("yadacoin.core.keyeventlog.Config")
    async def test_queue_reanchor_sets_contiguous_counters(self, mock_cfg_cls):
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        _k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        step1 = derive_secure_path(_k0["private_key"], _k0["chain_code"], "mysecret")
        step1_pub = CK(step1["private_key"]).public_key.format(compressed=True)
        step1_addr = str(P2PKHBitcoinAddress.from_pubkey(step1_pub))

        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1TipParent"
        mock_entry.prerotated_key_hash = step1_addr
        mock_entry.counter = 237
        mock_entry.inception_public_key_hash = "12k2tEZTKk63Z3gEqnscQDwg1uJoV4nu2y"

        block = MagicMock()
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=mock_entry),
        ):
            result = await mgr._queue_reanchor(block=block)

        self.assertEqual(result.coinbase_counter, 238)
        self.assertEqual(
            result.coinbase_inception_public_key_hash,
            "12k2tEZTKk63Z3gEqnscQDwg1uJoV4nu2y",
        )
        self.assertEqual(result.coinbase_confirming.counter, 239)
        self.assertEqual(result.coinbase_public_key_hash, step1_addr)
        self.assertEqual(result.coinbase_prev_public_key_hash, "1TipParent")

    async def test_queue_reanchor_does_not_use_max_counter_tip(self):
        """Regression 605100→605101: max(counter) tip can be ahead of the
        hash-linked tip (skipped keys).  Mining must parent the hash-link tip
        only — coinbase.public_key_hash == tip.prerotated, never a jump."""
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import NodeKeyRotationManager, derive_secure_path

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        cfg.mongo.async_db.miner_transactions.replace_one = AsyncMock()
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        _k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        # Hash-link tip is at step1 (counter 237).  A max-counter phantom at
        # step3 (counter 241) must NOT be used for mining.
        step1 = derive_secure_path(_k0["private_key"], _k0["chain_code"], "mysecret")
        step2 = derive_secure_path(
            step1["private_key"], step1["chain_code"], "mysecret"
        )
        step3 = derive_secure_path(
            step2["private_key"], step2["chain_code"], "mysecret"
        )
        step1_addr = str(
            P2PKHBitcoinAddress.from_pubkey(
                CK(step1["private_key"]).public_key.format(compressed=True)
            )
        )
        step3_addr = str(
            P2PKHBitcoinAddress.from_pubkey(
                CK(step3["private_key"]).public_key.format(compressed=True)
            )
        )

        hashlink_tip = MagicMock()
        hashlink_tip.public_key_hash = "1HA6SbdqsYfy8gGcXv6Pnz1iy7Zs8FoBnT"
        hashlink_tip.prerotated_key_hash = step1_addr
        hashlink_tip.counter = 237
        hashlink_tip.inception_public_key_hash = "12k2tEZTKk63Z3gEqnscQDwg1uJoV4nu2y"

        block = MagicMock()
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=hashlink_tip),
        ), patch(
            # If mining still called get_latest, it would get the phantom tip.
            "yadacoin.core.keyeventlog.KeyEventLog.get_latest",
            new=AsyncMock(
                return_value=MagicMock(
                    public_key_hash="1Phantom",
                    prerotated_key_hash=step3_addr,
                    counter=241,
                    inception_public_key_hash="12k2tEZTKk63Z3gEqnscQDwg1uJoV4nu2y",
                )
            ),
        ) as mock_get_latest:
            result = await mgr._queue_reanchor(block=block)

        mock_get_latest.assert_not_awaited()
        self.assertEqual(result.coinbase_public_key_hash, step1_addr)
        self.assertEqual(
            result.coinbase_prev_public_key_hash,
            "1HA6SbdqsYfy8gGcXv6Pnz1iy7Zs8FoBnT",
        )
        self.assertEqual(result.coinbase_counter, 238)
        self.assertNotEqual(result.coinbase_public_key_hash, step3_addr)


class TestQueueReanchorDerivationGuard(AsyncTestCase):
    async def test_queue_reanchor_max_derivation_steps_raises(self):
        """When tip.prerotated never matches derived addresses, refuse template."""
        from yadacoin.core.keyrotation import (
            KelMiningRatchetNotReady,
            NodeKeyRotationManager,
        )

        priv_hex = "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
        cfg = _make_config(kel_anchor_public_key="02pub")
        mgr = NodeKeyRotationManager(cfg)
        mgr._k0 = {
            "private_key": bytes.fromhex(priv_hex),
            "chain_code": bytes.fromhex(priv_hex),
        }
        mgr._second_factor = "mysecret"

        mock_entry = MagicMock()
        mock_entry.public_key_hash = "1Tip"
        mock_entry.prerotated_key_hash = "1NeverMatchesAnyDerivedAddressXX"
        mock_entry.counter = 1
        mock_entry.inception_public_key_hash = "1Inc"

        block = MagicMock()
        with patch(
            "yadacoin.core.keyeventlog.KeyEventLog.get_onchain_hashlink_tip",
            new=AsyncMock(return_value=mock_entry),
        ), patch(
            "yadacoin.core.keyrotation.DERIVE_TIP_SIGNER_MAX_STEPS",
            2,
        ):
            with self.assertRaises(KelMiningRatchetNotReady) as ctx:
                await mgr._queue_reanchor(block=block)
        self.assertIn("cannot derive coinbase signer", str(ctx.exception))


_BOX_PRIV = bytes.fromhex(
    "511d55726e3e3bf1c10b2a7202136eeaa1a17746c91a82305d6da89c8257f694"
)
_BOX_CC = bytes.fromhex(
    "aabbccdd11223344556677889900aabbccddeeff00112233445566778899aabb"
)


def _box_manager(
    username_signature="",
    username="",
    public_key="",
):
    from yadacoin.core.keyrotation import NodeKeyRotationManager

    cfg = _make_config(username=username, public_key=public_key)
    cfg.username_signature = username_signature
    return NodeKeyRotationManager(cfg)


class TestPeerPasswordBoxKeys(AsyncTestCase):
    async def test_empty_signature_returns_none(self):
        mgr = _box_manager()
        self.assertIsNone(await mgr.peer_password_box_keys(""))
        self.assertIsNone(await mgr.peer_password_box_keys(None))
        self.assertIsNone(await mgr.peer_password_box_keys("   "))

    async def test_cached_pair_returned_without_rederive(self):
        mgr = _box_manager()
        mgr._password_box_keys["peer-sig"] = ("aa", "bb")
        mgr._is_own_identity = MagicMock(side_effect=AssertionError("cache miss"))
        self.assertEqual(await mgr.peer_password_box_keys("peer-sig"), ("aa", "bb"))
        mgr._is_own_identity.assert_not_called()

    async def test_own_identity_caches_ratchet_pair(self):
        mgr = _box_manager(username_signature="me")
        mgr._auth_ratchet_key = {"private_key": _BOX_PRIV}
        mgr._auth_ratchet_pub = "02aa"
        pair = await mgr.peer_password_box_keys("me")
        self.assertEqual(pair, (_BOX_PRIV.hex(), "02aa"))
        self.assertEqual(mgr._password_box_keys["me"], pair)
        mgr._own_password_box_keys = MagicMock(side_effect=AssertionError("uncached"))
        self.assertEqual(await mgr.peer_password_box_keys("me"), pair)

    async def test_own_identity_without_keys_does_not_cache(self):
        mgr = _box_manager(username_signature="me")
        self.assertIsNone(await mgr.peer_password_box_keys("me"))
        self.assertNotIn("me", mgr._password_box_keys)

    async def test_missing_k0_returns_none(self):
        mgr = _box_manager()
        self.assertIsNone(mgr._k0)
        self.assertIsNone(await mgr.peer_password_box_keys("peer"))

    async def test_missing_second_factor_returns_none(self):
        mgr = _box_manager()
        mgr._k0 = {"private_key": _BOX_PRIV, "chain_code": _BOX_CC}
        mgr._second_factor = ""
        with patch("yadacoin.core.keyrotation._read_second_factor", return_value=""):
            self.assertIsNone(await mgr.peer_password_box_keys("peer"))

    async def test_derives_kp0_when_no_bridge(self):
        from yadacoin.core.keyrotation import derive_secure_path

        mgr = _box_manager()
        mgr._k0 = {"private_key": _BOX_PRIV, "chain_code": _BOX_CC}
        mgr._second_factor = "sf"
        mgr._active_peer_branch_bridge = AsyncMock(return_value=None)
        sign_key = derive_secure_path(_BOX_PRIV, _BOX_CC, "sfpeer")
        pair = await mgr.peer_password_box_keys("peer")
        self.assertEqual(pair[0], sign_key["private_key"].hex())
        self.assertEqual(len(pair[1]), 66)
        self.assertEqual(mgr._password_box_keys["peer"], pair)

    async def test_bridge_without_inception_skips_tip_walk(self):
        mgr = _box_manager()
        mgr._k0 = {"private_key": _BOX_PRIV, "chain_code": _BOX_CC}
        mgr._second_factor = "sf"
        mgr._active_peer_branch_bridge = AsyncMock(return_value={"root_depth": 0})
        mgr._peer_branch_tip_by_hash_link = AsyncMock(
            side_effect=AssertionError("no inception")
        )
        pair = await mgr.peer_password_box_keys("peer")
        self.assertEqual(len(pair), 2)
        mgr._peer_branch_tip_by_hash_link.assert_not_awaited()

    async def test_bad_tip_counter_does_not_walk(self):
        mgr = _box_manager()
        mgr._k0 = {"private_key": _BOX_PRIV, "chain_code": _BOX_CC}
        mgr._second_factor = "sf"
        mgr._active_peer_branch_bridge = AsyncMock(
            return_value={"public_key_hash": "1Bridge", "root_depth": "0"}
        )
        mgr._peer_branch_tip_by_hash_link = AsyncMock(
            return_value={"public_key_hash": "1Tip", "counter": "nope"}
        )
        pair = await mgr.peer_password_box_keys("peer")
        self.assertEqual(len(pair), 2)
        mgr._peer_branch_tip_by_hash_link.assert_awaited_once_with("1Bridge")

    async def test_walks_root_depth_and_matches_tip_after_one_step(self):
        from bitcoin.wallet import P2PKHBitcoinAddress
        from coincurve import PrivateKey as CK

        from yadacoin.core.keyrotation import derive_secure_path

        mgr = _box_manager()
        mgr._k0 = {"private_key": _BOX_PRIV, "chain_code": _BOX_CC}
        mgr._second_factor = "sf"
        rooted = derive_secure_path(_BOX_PRIV, _BOX_CC, "sf")
        sign_key = derive_secure_path(
            rooted["private_key"], rooted["chain_code"], "sfpeer"
        )
        one_ahead = derive_secure_path(
            sign_key["private_key"], sign_key["chain_code"], "sfpeer"
        )
        tip_addr = str(
            P2PKHBitcoinAddress.from_pubkey(
                CK(one_ahead["private_key"]).public_key.format(compressed=True)
            )
        )
        mgr._active_peer_branch_bridge = AsyncMock(
            return_value={
                "root_depth": 1,
                "branch_inception_public_key_hash": "inc1",
                "public_key_hash": "ignored",
            }
        )
        mgr._peer_branch_tip_by_hash_link = AsyncMock(
            return_value={"public_key_hash": tip_addr, "counter": 2}
        )
        pair = await mgr.peer_password_box_keys("peer")
        self.assertEqual(pair[0], one_ahead["private_key"].hex())
        mgr._peer_branch_tip_by_hash_link.assert_awaited_once_with("inc1")

    async def test_derive_failure_logs_and_returns_none(self):
        mgr = _box_manager()
        mgr._k0 = {"private_key": _BOX_PRIV, "chain_code": _BOX_CC}
        mgr._second_factor = "sf"
        mgr._active_peer_branch_bridge = AsyncMock(side_effect=RuntimeError("db down"))
        self.assertIsNone(await mgr.peer_password_box_keys("peer"))
        mgr.config.app_log.warning.assert_called()
        self.assertIn(
            "peer password box key failed",
            mgr.config.app_log.warning.call_args[0][0],
        )


class TestOwnIdentityPasswordBox(unittest.TestCase):
    def test_username_signature_match(self):
        mgr = _box_manager(username_signature="  me  ")
        self.assertTrue(mgr._is_own_identity("me"))
        self.assertFalse(mgr._is_own_identity("other"))

    def test_missing_identity_fields_returns_false(self):
        mgr = _box_manager()
        self.assertFalse(mgr._is_own_identity("sig"))
        self.assertFalse(mgr._is_own_identity("   "))

    def test_verifies_username_signature(self):
        import base64

        from coincurve import PrivateKey

        pk = PrivateKey()
        pub = pk.public_key.format(compressed=True).hex()
        username = "alice"
        sig = base64.b64encode(pk.sign(username.encode())).decode()
        mgr = _box_manager(
            username_signature="not-the-sig",
            username=username,
            public_key=pub,
        )
        self.assertTrue(mgr._is_own_identity(sig))
        self.assertFalse(mgr._is_own_identity(base64.b64encode(b"nope").decode()))

    def test_verify_exception_returns_false(self):
        mgr = _box_manager(
            username_signature="",
            username="alice",
            public_key="zz",
        )
        self.assertFalse(mgr._is_own_identity("c2ln"))

    def test_auth_ratchet_bytes_and_hex(self):
        mgr = _box_manager()
        mgr._auth_ratchet_key = {"private_key": _BOX_PRIV}
        mgr._auth_ratchet_pub = "02aa"
        self.assertEqual(mgr._own_password_box_keys(), (_BOX_PRIV.hex(), "02aa"))
        mgr._auth_ratchet_key = {"private_key": _BOX_PRIV.hex()}
        self.assertEqual(mgr._own_password_box_keys(), (_BOX_PRIV.hex(), "02aa"))

    def test_empty_ratchet_priv_falls_through(self):
        mgr = _box_manager()
        mgr._auth_ratchet_key = {"private_key": ""}
        mgr._auth_ratchet_pub = "02aa"
        mgr._k0 = None
        self.assertIsNone(mgr._own_password_box_keys())
        mgr._k0 = {}
        self.assertIsNone(mgr._own_password_box_keys())
        mgr._k0 = {"chain_code": _BOX_CC}
        self.assertIsNone(mgr._own_password_box_keys())

    def test_k0_bytes_and_hex(self):
        from coincurve import PrivateKey as CK

        mgr = _box_manager()
        mgr._k0 = {"private_key": _BOX_PRIV, "chain_code": _BOX_CC}
        priv_hex, pub = mgr._own_password_box_keys()
        self.assertEqual(priv_hex, _BOX_PRIV.hex())
        self.assertEqual(pub, CK(_BOX_PRIV).public_key.format(compressed=True).hex())
        mgr._k0 = {"private_key": _BOX_PRIV.hex(), "chain_code": _BOX_CC}
        priv_hex2, pub2 = mgr._own_password_box_keys()
        self.assertEqual((priv_hex2, pub2), (priv_hex, pub))


class TestDocKelFieldHelper(unittest.TestCase):
    def test_non_dict_doc_returns_empty(self):
        from yadacoin.core.keyrotation import _doc_kel_field

        self.assertEqual(_doc_kel_field(None, "public_key_hash"), "")
